"""Make the changes an import's plan describes.

Everything happens in one transaction. Files written to disk on the way are
tracked and deleted if the transaction rolls back, so a failed import leaves
no trace.
"""

import os
import tempfile

from django.core.files import File
from django.db import transaction
from django.utils import timezone

from utils.logger import get_logger

from plugins.batch import planner
from plugins.batch.locks import lock_journal

logger = get_logger(__name__)


class PlanChanged(Exception):
    """The articles changed between the check and the apply."""

    def __init__(self, plan):
        self.plan = plan


class ProblemsFound(Exception):
    def __init__(self, plan):
        self.plan = plan


class SystemRequest:
    """Stands in for a request where core functions need one."""

    def __init__(self, user, journal):
        self.user = user
        self.journal = journal


def strip_css(file_obj):
    """As production.logic.save_galley does: HTML galleys use the journal's
    CSS, not their own. The planner has already checked the file is UTF-8."""
    from production import logic as production_logic

    with open(file_obj.self_article_path(), "r+", encoding="utf-8") as f:
        cleaned = production_logic.remove_css_from_html(f.read())
        f.seek(0)
        f.write(cleaned)
        f.truncate()


class ApplyContext:
    def __init__(self, journal, workbook, user, plan):
        self.journal = journal
        self.workbook = workbook
        self.user = user
        self.plan = plan
        self.request = SystemRequest(user, journal)
        self.watched = {}
        # Names of the files this import wrote, once it starts saying. Then
        # only those are removed on rollback, not a file an editor uploads
        # to the same article meanwhile, whose row may not be committed yet.
        self.written = None
        self.issues = {}
        self.sections = {}
        self.indexed = set()
        self._temp = tempfile.TemporaryDirectory()

    def close(self):
        try:
            self._temp.cleanup()
        except OSError:
            logger.exception("Couldn't remove the batch import's temporary files")

    def watch(self, article):
        """Note the files already in an article's folder, so that anything
        written there can be removed if the transaction rolls back."""
        from django.conf import settings

        folder = os.path.join(settings.BASE_DIR, "files", "articles", str(article.pk))
        if folder not in self.watched:
            self.watched[folder] = set(os.listdir(folder)) if os.path.isdir(folder) else set()

    def note_written(self, file_obj):
        if file_obj is not None and getattr(file_obj, "uuid_filename", None):
            if self.written is None:
                self.written = set()
            self.written.add(file_obj.uuid_filename)

    def forget_written_files(self):
        """After a rollback, remove the files this import wrote. A file that
        a committed File row still points to was written by someone else
        (an editor uploading at the same time), so it stays."""
        from core import models as core_models

        for folder, before in self.watched.items():
            if not os.path.isdir(folder):
                continue
            new = set(os.listdir(folder)) - before
            if self.written is not None:
                new &= self.written
            if not new:
                continue
            kept = set(
                core_models.File.objects.filter(uuid_filename__in=new).values_list(
                    "uuid_filename", flat=True,
                )
            )
            for name in new - kept:
                try:
                    os.remove(os.path.join(folder, name))
                except OSError:
                    pass
            if not before and not os.listdir(folder):
                try:
                    os.rmdir(folder)
                except OSError:
                    pass

    def member_file(self, member):
        """A Django File for a zip member, extracted to a temp folder."""
        name = member.rsplit("/", 1)[-1]
        folder = tempfile.mkdtemp(dir=self._temp.name)
        path = os.path.join(folder, name)
        self.workbook.copy_member(member, path)
        return File(open(path, "rb"), name=name)

    # Sections

    def section(self, target):
        """A section, creating it the first time a new one (planned by its
        lower-cased name) is needed. Every article naming it shares it."""
        from submission import models as submission_models

        if not isinstance(target, str):
            return target
        if target not in self.sections:
            spec = self.plan.new_sections[target]
            # Another import may be creating the same section: the journal
            # batch lock makes them take turns, and the second finds it.
            lock_journal(self.journal.pk)
            existing = [
                section for section in submission_models.Section.objects.filter(journal=self.journal)
                if " ".join(str(section.name or "").split()).lower() == target
            ]
            self.sections[target] = existing[0] if existing else submission_models.Section.objects.create(
                journal=self.journal, name=spec["name"],
            )
        return self.sections[target]

    # Issues

    def issue(self, target):
        from journal import models as journal_models

        if isinstance(target, journal_models.Issue):
            return target
        if target not in self.issues:
            spec = self.plan.new_issues[target]
            # Another import may be creating the same issue. The batch
            # lock makes them take turns; the second then finds the
            # issue the first made instead of making another.
            lock_journal(self.journal.pk)
            existing = planner.matching_issues(
                self.journal, spec["volume"], spec["number"], spec["title"] or None,
            )
            if len(existing) == 1:
                self.issues[target] = existing[0]
                return existing[0]
            issue_type = journal_models.IssueType.objects.get(journal=self.journal, code="issue")
            self.issues[target] = journal_models.Issue.objects.create(
                journal=self.journal,
                volume=spec["volume"],
                issue=spec["number"],
                issue_title=spec["title"] or "",
                date=spec["date"] or timezone.now(),
                issue_type=issue_type,
            )
        return self.issues[target]

    # Galleys

    def add_galley(self, article, member, galley_type, label):
        from core import files, models as core_models

        uploaded = self.member_file(member)
        try:
            new_file = files.save_file_to_article(
                uploaded, article, self.user, label=label, is_galley=True,
            )
        finally:
            uploaded.close()
        self.note_written(new_file)
        if galley_type == "html":
            strip_css(new_file)
        self.indexed.add(article.pk)
        return core_models.Galley.objects.create(
            article=article,
            file=new_file,
            label=label,
            type=galley_type,
            sequence=article.get_next_galley_sequence(),
            public=True,
        )

    def replace_galley_file(self, article, galley_pk, member):
        from core import files, models as core_models

        galley = core_models.Galley.objects.select_related("file").get(pk=galley_pk)
        uploaded = self.member_file(member)
        try:
            new_file = files.overwrite_file(uploaded, galley.file, ("articles", article.pk))
        finally:
            uploaded.close()
        self.note_written(new_file or galley.file)
        if galley.type == "html":
            strip_css(new_file or galley.file)
        self.indexed.add(article.pk)

    def set_galley_images(self, article, members):
        from core import files, models as core_models

        galleys = list(
            core_models.Galley.objects.filter(article=article, type__in=("xml", "html"))
        )
        for member in members:
            name = member.rsplit("/", 1)[-1]
            existing = None
            for galley in galleys:
                existing = galley.images.filter(original_filename=name).first()
                if existing:
                    break
            if existing is not None:
                if planner.same_content(self.workbook, member, existing):
                    continue
                uploaded = self.member_file(member)
                try:
                    replaced = files.overwrite_file(uploaded, existing, ("articles", article.pk))
                finally:
                    uploaded.close()
                self.note_written(replaced or existing)
                continue
            uploaded = self.member_file(member)
            try:
                image = files.save_file_to_article(
                    uploaded, article, self.user, label="Galley Image",
                )
            finally:
                uploaded.close()
            self.note_written(image)
            image.is_galley = False
            image.save()
            for galley in galleys:
                galley.images.add(image)

    # Authors

    def apply_authors(self, article, plans, removed, corresponding, change_corresponding):
        from core import models as core_models
        from submission import models as submission_models

        submission_models.FrozenAuthor.objects.filter(article=article, pk__in=removed).delete()

        for order, author_plan in enumerate(plans, start=1):
            frozen = author_plan.author
            if frozen is None:
                frozen = submission_models.FrozenAuthor(article=article)
                if author_plan.account is not None:
                    frozen.author = author_plan.account
            else:
                frozen = submission_models.FrozenAuthor.objects.get(pk=frozen.pk)
            for attr, value in author_plan.fields.items():
                setattr(frozen, attr, value)
            if author_plan.corresponding and author_plan.account and frozen.author is None:
                frozen.author = author_plan.account
            frozen.order = order
            frozen.save()

            if author_plan.clear_affiliation:
                # All of them: primary_affiliation() falls back to the next
                # one, so deleting only the one it shows would leave the
                # author with another institution.
                core_models.ControlledAffiliation.objects.filter(frozen_author=frozen).delete()
            elif author_plan.affiliation and author_plan.affiliation.get("organization"):
                # A ROR organisation from Janeway's ROR data: link it as is.
                affiliation = author_plan.affiliation
                set_affiliation(frozen, affiliation["organization"], affiliation["department"])
            elif author_plan.affiliation:
                affiliation = author_plan.affiliation
                primary = frozen.primary_affiliation()
                keep = affiliation.get("keep_organization")
                if primary is not None and keep and primary.organization_id == keep:
                    # The same institution: keep its organisation (and any ROR
                    # link), and set the department and country directly.
                    # Janeway's get_or_create_without_ror ignores blank ones,
                    # so [clear] wouldn't work through it.
                    organization = primary.organization
                    if not organization.ror_id and affiliation.get("country_changed"):
                        # The organisation can be shared (Janeway copies an
                        # account's affiliations onto its authors, in every
                        # journal): give this author their own copy rather
                        # than moving everyone's.
                        organization = own_organization(frozen, organization)
                        set_country(organization, affiliation["country"])
                    set_affiliation(frozen, organization, affiliation["department"])
                else:
                    # A different institution: set_affiliation replaces the
                    # primary affiliation (rather than renaming a shared
                    # organisation) and leaves the author's others alone.
                    # A new organisation for this author alone. Janeway's
                    # get_or_create_without_ror can pick up an organisation
                    # another author or account shares and reset its country.
                    # (A name matching ROR data was linked by the planner.)
                    organization = core_models.Organization.objects.create()
                    core_models.OrganizationName.objects.create(
                        value=affiliation["institution"], custom_label_for=organization,
                    )
                    if affiliation["country"]:
                        set_country(organization, affiliation["country"])
                    set_affiliation(frozen, organization, affiliation["department"])

        if change_corresponding:
            article.correspondence_author = corresponding


def set_affiliation(frozen, organization, department):
    """Make this the author's primary affiliation. The affiliation Janeway
    shows (primary_affiliation()) is updated in place if it's for the same
    organisation, so no second one is made; otherwise it's replaced."""
    from core import models as core_models

    primary = frozen.primary_affiliation()
    if primary is not None and primary.organization_id == organization.pk:
        primary.department = department or ""
        primary.is_primary = True
        primary.save()
        return
    if primary is not None:
        # Only this one: deleting it and asking again would fall back to the
        # author's next affiliation and delete that too.
        core_models.ControlledAffiliation.objects.filter(pk=primary.pk).delete()
    core_models.ControlledAffiliation.objects.update_or_create(
        frozen_author=frozen, account=None, is_primary=True,
        defaults={"organization": organization, "department": department or ""},
    )


def own_organization(frozen, organization):
    """The organisation, if only this author's affiliations use it; else a
    new one with the same name, for this author alone."""
    from core import models as core_models

    shared = core_models.ControlledAffiliation.objects.filter(
        organization=organization,
    ).exclude(frozen_author=frozen).exists()
    if not shared:
        return organization
    copy = core_models.Organization.objects.create()
    label = core_models.OrganizationName.objects.filter(custom_label_for=organization).first()
    if label is not None:
        core_models.OrganizationName.objects.create(value=label.value, custom_label_for=copy)
    return copy


def set_country(organization, country):
    """Set (or with None, remove) the country of an organisation that isn't
    from ROR, as Organization.get_or_create_without_ror does."""
    from core import models as core_models

    if country is None:
        organization.locations.clear()
        return
    location, _created = core_models.Location.objects.get_or_create(name="", country=country)
    organization.locations.clear()
    organization.locations.add(location)


def index_full_text(article_ids, progress=None):
    """Index new galley text for search, after the import has committed.

    A galley whose text can't be extracted shouldn't undo the import, so
    failures are logged and skipped.
    """
    from django.conf import settings
    from submission import models as submission_models

    if not getattr(settings, "ENABLE_FULL_TEXT_SEARCH", False):
        return
    articles = list(submission_models.Article.objects.filter(pk__in=article_ids))
    for index, article in enumerate(articles, start=1):
        if progress:
            progress(index - 1, len(articles))
        try:
            article.index_full_text()
        except Exception:
            logger.exception("Couldn't index the full text of article %s", article.pk)
    if progress and articles:
        progress(len(articles), len(articles))


def create_article(ctx, item):
    from submission import models as submission_models

    values = item.create_values
    return submission_models.Article.objects.create(
        journal=ctx.journal,
        title=values["title"],
        section=ctx.section(values["section"]),
        stage=values["stage"],
        owner=ctx.user,
        is_import=True,
        article_agreement="Imported article",
        # Left empty, as the old imports plugin did: "now" would give back
        # content a submission date years after it was published.
        date_submitted=None,
    )


def apply(journal, workbook, user, expected_fingerprint, progress=None, before_commit=None):
    """Apply an import. Returns the plan, {key: article} for the articles it
    created or updated, and the ids of articles whose galley text needs
    indexing.

    Raises PlanChanged if the plan is no longer the one the user reviewed,
    and ProblemsFound if it now has problems. Nothing is changed in either
    case. before_commit runs as the last statement of the transaction, so
    whatever it records commits with the changes or not at all.
    """
    def report(done, total, phase):
        if progress:
            progress(done, total, phase)

    ctx = None
    try:
        with transaction.atomic():
            # Applies to one journal take turns. New articles have no row to
            # lock, so without this two jobs with the same new- rows could
            # both re-check before either commits, and both add them. The
            # second now re-checks after the first, sees the article it
            # added (a same-title warning, which is in the fingerprint), and
            # stops for the user to look.
            lock_journal(journal.pk)
            plan = planner.build_plan(
                journal, workbook, user, lock=True,
                progress=lambda done, total: report(done, total, "Checking the file again"),
            )
            if plan.has_problems:
                raise ProblemsFound(plan)
            if plan.fingerprint() != expected_fingerprint:
                raise PlanChanged(plan)

            ctx = ApplyContext(journal, workbook, user, plan)
            touched = {}
            items = [item for item in plan.items if item.changes]
            total = len(items)
            for index, item in enumerate(items, start=1):
                article = item.article
                if item.is_new:
                    article = create_article(ctx, item)
                ctx.watch(article)
                for op in item.ops:
                    op(ctx, article)
                article.save()
                touched[item.key] = article
                report(index, total, "Applying changes")
            if before_commit:
                before_commit()
        # Full-text indexing happens after the job is marked as applied (see
        # jobs.apply): it can be slow, and it isn't part of the change.
        return plan, touched, list(ctx.indexed)
    except Exception:
        if ctx is not None:
            ctx.forget_written_files()
        raise
    finally:
        if ctx is not None:
            ctx.close()
