"""Imports that aren't article metadata: editorial team, reviewers, editors,
contacts, peer reviews and article images.

Each reads the old imports plugin's CSV layout, so files made for it still
work. Like the article import, a file is checked first: every row becomes an
item with its changes, problems and warnings, and nothing is saved until the
user applies it. The apply step checks the file again inside a transaction
and stops if anything changed in between.
"""

import datetime
import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass, field

from django.db import transaction
from django.utils import timezone

from plugins.batch import planner, schema, values
from plugins.batch.locks import lock_journal
from plugins.batch.spreadsheets import cell_text, problem
from plugins.batch.values import Invalid

ARTICLES = "articles"
EDITORIAL_TEAM = "editorial_team"
REVIEWERS = "reviewers"
EDITORS = "editors"
CONTACTS = "contacts"
REVIEWS = "reviews"
IMAGES = "images"
JATS = "jats"


def header_key(header):
    """Headers are matched ignoring case, spaces and punctuation, so the old
    templates' "email_address" and "Email address" are the same column."""
    return re.sub(r"[^a-z0-9]", "", str(header or "").lower())


@dataclass
class Col:
    header: str
    help: str
    aliases: tuple = ()
    required: bool = False

    @property
    def keys(self):
        return {header_key(self.header)} | {header_key(alias) for alias in self.aliases}


PERSON_COLUMNS = [
    Col("Salutation", "Optional, e.g. Dr or Prof."),
    Col("First name", "The person's first name.", ("firstname", "given name")),
    Col("Middle name", "Optional.", ("middlename",)),
    Col("Last name", "The person's last name.", ("lastname", "surname")),
    Col("Email address", "Used to find their account, or to create one.", ("email",), required=True),
    Col("Department", "Optional."),
    Col("Institution", "Optional."),
    Col("Country", "Optional: a two-letter code, e.g. GB, or the country's name."),
]


@dataclass
class Kind:
    code: str
    title: str
    description: str
    icon: str
    columns: list
    noun: str
    nouns: str
    sample: list = field(default_factory=list)
    zip_allowed: bool = False
    reset_option: bool = False

    def help(self):
        return [(col.header, col.help) for col in self.columns]


KINDS = {}


def register(kind):
    KINDS[kind.code] = kind
    return kind


register(Kind(
    EDITORIAL_TEAM, "Editorial team",
    "Add people to the groups on your editorial team page. Accounts are "
    "created for anyone who doesn't have one. No roles are given.",
    "fa-users",
    PERSON_COLUMNS + [Col("Group name", "The editorial team group, e.g. Editors. "
                          "A new group is created if the journal doesn't have it.",
                          ("group",), required=True)],
    "member", "members",
    sample=[["Dr", "Ada", "", "Lovelace", "ada@example.org", "Mathematics",
             "Example University", "GB", "Editors"]],
))
register(Kind(
    REVIEWERS, "Reviewers",
    "Add people to your reviewer pool. Accounts are created for anyone who "
    "doesn't have one, and everyone gets the reviewer role.",
    "fa-user-circle-o",
    PERSON_COLUMNS + [Col("Interests", "Optional. Separate them with semicolons, "
                          "e.g. Ecology; Climate.", ("review interests",))],
    "reviewer", "reviewers",
    sample=[["", "Grace", "", "Hopper", "grace@example.org", "Computing",
             "Example University", "US", "Compilers; Software"]],
    reset_option=True,
))
register(Kind(
    EDITORS, "Editors",
    "Give people the editor role. Accounts are created for anyone who "
    "doesn't have one.",
    "fa-user-plus",
    list(PERSON_COLUMNS),
    "editor", "editors",
    sample=[["Prof", "Alan", "", "Turing", "alan@example.org", "Computing",
             "Example University", "GB"]],
    reset_option=True,
))
register(Kind(
    CONTACTS, "Contacts",
    "Add the people listed on your journal's contact page.",
    "fa-envelope-o",
    [
        Col("Name", "Their full name, used if they don't have an account yet.", required=True),
        Col("Email address", "Used to find their account, or to create one.", ("email",), required=True),
        Col("Role", "Shown on the contact page, e.g. Managing editor.", required=True),
    ],
    "contact", "contacts",
    sample=[["Ada Lovelace", "ada@example.org", "Managing editor"]],
))
register(Kind(
    REVIEWS, "Peer reviews",
    "Add past peer reviews to articles. Upload a zip with the spreadsheet "
    "and the review files, if you have them.",
    "fa-comments-o",
    [
        Col("Identifier type", "id, doi or pub-id.", required=True),
        Col("Identifier", "The article's Janeway ID, DOI or pub-id.", required=True),
        Col("Reviewer email", "The reviewer's account, created if they don't have one.", required=True),
        Col("Editor email", "The editor who handled the review, created if they don't have an account.", required=True),
        Col("Review round number", "1 for the first round.", ("round", "review round"), required=True),
        Col("Review recommendation", "accept, minor_revisions, major_revisions, reject, none or withdrawn.",
            ("recommendation", "decision"), required=True),
        Col("Review body", "The text of the review. Optional.", ("body", "review")),
        Col("Review filename", "Optional. The review file's path in the zip, e.g. reviews/kim.pdf.",
            ("filename", "review file")),
        Col("Date assigned", "YYYY-MM-DD.", ("date requested",)),
        Col("Date accepted/started", "YYYY-MM-DD.", ("date accepted", "date started")),
        Col("Date completed", "YYYY-MM-DD. Leave blank for a review that isn't finished.", ("date complete",)),
        Col("Visibility", "open, blind or double-blind.", required=True),
    ],
    "review", "reviews",
    sample=[["id", "1", "kim@example.org", "editor@example.org", "1", "accept",
             "A clear and careful study.", "", "2024-01-10", "2024-01-12", "2024-02-01", "double-blind"]],
    zip_allowed=True,
))
register(Kind(
    IMAGES, "Article images",
    "Set articles' large images from image links. Only use images you have "
    "permission to use.",
    "fa-picture-o",
    [
        Col("Identifier type", "id, doi or pub-id.", ("id_type", "id type"), required=True),
        Col("Identifier", "The article's Janeway ID, DOI or pub-id.", ("id",), required=True),
        Col("URL", "A link straight to the image file, not to a page showing it.", required=True),
    ],
    "image", "images",
    sample=[["id", "1", "https://images.example.org/photo.jpg"]],
))


def kind_for(code):
    return KINDS.get(code)


# Plans


@dataclass
class Change:
    group: str
    field: str
    old: str
    new: str

    def as_dict(self):
        return {"group": self.group, "field": self.field, "old": self.old, "new": self.new}


@dataclass
class RecordPlan:
    """What applying the file would do for one row."""

    key: str
    sequence: int
    row: object
    title: str = ""
    article: object = None
    is_new: bool = False
    changes: list = field(default_factory=list)
    problems: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    ops: list = field(default_factory=list)
    same_title_as: list = field(default_factory=list)
    email: str = ""

    @property
    def action(self):
        from plugins.batch.models import JobItem

        if self.problems:
            return JobItem.ACTION_ERROR
        if self.is_new:
            return JobItem.ACTION_CREATE
        if self.changes:
            return JobItem.ACTION_UPDATE
        return JobItem.ACTION_UNCHANGED

    @property
    def rows(self):
        return {schema.ARTICLES: [self.row.number]}

    def add_change(self, field_name, old, new, op=None, group=""):
        self.changes.append(Change(group, field_name, shown(old), shown(new)))
        if op:
            self.ops.append(op)

    def add_problem(self, message, column=""):
        entry = problem(message, schema.ARTICLES, self.row.number, column)
        if entry not in self.problems:
            self.problems.append(entry)

    def add_warning(self, message, column=""):
        entry = problem(message, schema.ARTICLES, self.row.number, column)
        if entry not in self.warnings:
            self.warnings.append(entry)


def shown(value):
    if value is None or value == "":
        return ""
    return str(value)


@dataclass
class RecordsPlan:
    kind: object
    items: list = field(default_factory=list)
    file_problems: list = field(default_factory=list)
    file_warnings: list = field(default_factory=list)
    prepare: list = field(default_factory=list)

    def summary(self):
        from plugins.batch.models import JobItem

        counts = {action: 0 for action, _label in JobItem.ACTION_CHOICES}
        for item in self.items:
            counts[item.action] += 1
        return {
            "create": counts[JobItem.ACTION_CREATE],
            "update": counts[JobItem.ACTION_UPDATE],
            "unchanged": counts[JobItem.ACTION_UNCHANGED],
            "error": counts[JobItem.ACTION_ERROR],
            "problems": sum(len(item.problems) for item in self.items),
            "warnings": sum(len(item.warnings) for item in self.items) + len(self.file_warnings),
            "file_warnings": self.file_warnings,
            "articles": len(self.items),
        }

    @property
    def has_problems(self):
        return bool(self.file_problems) or any(item.problems for item in self.items)

    def fingerprint(self):
        content = [
            [item.key, item.action, [change.as_dict() for change in item.changes]]
            for item in self.items
        ]
        return hashlib.sha256(
            json.dumps(content, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()


class Context:
    def __init__(self, journal, workbook, plan, options, user):
        self.journal = journal
        self.workbook = workbook
        self.plan = plan
        self.options = options or {}
        self.user = user
        self.headers = {}
        self._countries = None
        self._accounts = {}
        self.seen = {}
        # Emails of accounts the import would create, to cap password emails.
        self.new_emails = set()

    def value(self, row, header):
        column = self.headers.get(header_key(header))
        if column is None:
            return ""
        return cell_text(row.get(column))

    @property
    def countries(self):
        if self._countries is None:
            self._countries = values.country_lookup()
        return self._countries

    def account(self, email):
        from core import models as core_models

        if email not in self._accounts:
            self._accounts[email] = core_models.Account.objects.filter(email__iexact=email).first()
        return self._accounts[email]


def build_plan(kind, journal, workbook, user=None, options=None, progress=None):
    plan = RecordsPlan(kind=kind, file_problems=list(workbook.problems), file_warnings=list(workbook.warnings))
    if workbook.problems:
        return plan
    sheet = workbook.sheet(schema.ARTICLES)
    if sheet is None:
        plan.file_problems.append(problem("The file has no rows."))
        return plan
    context = Context(journal, workbook, plan, options, user)
    by_key = {}
    for header in sheet.headers:
        for col in kind.columns:
            if header_key(header) in col.keys:
                by_key[header_key(col.header)] = header
    context.headers = by_key
    missing = [col.header for col in kind.columns if col.required and header_key(col.header) not in by_key]
    if missing:
        plan.file_problems.append(problem(
            "The file has no {} column{}. Download the template to see the "
            "columns we expect.".format(", ".join(missing), "s" if len(missing) > 1 else ""),
            sheet.name, 1,
        ))
        return plan
    known = set().union(*(col.keys for col in kind.columns))
    for header in sheet.headers:
        if header and header_key(header) not in known:
            plan.file_warnings.append(problem(
                "The column \"{}\" isn't one we recognise, so it will be "
                "ignored.".format(header),
                sheet.name, 1, header,
            ))

    rows = [row for row in sheet.rows if any(cell_text(value) for value in row.values.values())]
    total = len(rows)
    for index, row in enumerate(rows, start=1):
        item = RecordPlan(key="", sequence=index, row=row)
        PLANNERS[kind.code](context, item)
        if not item.key or item.problems:
            item.key = "Row {}".format(row.number)
        plan.items.append(item)
        if progress:
            progress(index, total)
    if kind.reset_option and (options or {}).get("send_reset") and len(context.new_emails) > MAX_RESET_EMAILS:
        plan.file_problems.append(problem(
            "This file would create {:,} accounts and send each a password email, more than the {:,} "
            "one import may send. Split the file into smaller ones, or untick the option to send "
            "password emails.".format(len(context.new_emails), MAX_RESET_EMAILS),
        ))
    return plan


MAX_RESET_EMAILS = 500


def required(context, item, header):
    text = context.value(item.row, header)
    if not text:
        item.add_problem("{} is empty.".format(header), column=context.headers.get(header_key(header), header))
    return text


def column_of(context, header):
    return context.headers.get(header_key(header), header)


def email_limit():
    from core import models as core_models

    return core_models.Account._meta.get_field("email").max_length or 254


def read_email(context, item, header="Email address"):
    text = required(context, item, header)
    if not text:
        return None
    try:
        email = values.parse_email(text)
    except Invalid as error:
        item.add_problem(str(error), column=column_of(context, header))
        return None
    if len(email) > email_limit():
        item.add_problem("{} can be at most {} characters.".format(header, email_limit()),
                         column=column_of(context, header))
        return None
    return email


def can_create_account(context, item, email, header="Email address"):
    """Accounts are made with the email as their username. Another account
    already using it as its username (its email since changed) would stop
    the apply, so it's a problem here."""
    from core import models as core_models

    if core_models.Account.objects.filter(username__iexact=email).exists():
        item.add_problem(
            "Another account already has {} as its username, so a new account can't be made "
            "with it. Ask an administrator to check the accounts for {}.".format(email, email),
            column=column_of(context, header),
        )
        return False
    context.new_emails.add(email)
    return True


def create_account(ctx, email, **names):
    """A new account, active as Janeway's own reviewer forms make them."""
    from core import models as core_models

    account = core_models.Account.objects.create(email=email, username=email, is_active=True, **names)
    ctx.created_accounts.append(account)
    return account


def fits(context, item, header, model, attr, text):
    """Whether text fits the database column it will be saved in, as
    stored (bleach fields escape "&" and "<", which makes text longer). A
    problem if not, so it's caught at the check rather than failing the
    apply."""
    if not text:
        return True
    limit = getattr(model._meta.get_field(attr), "max_length", None)
    if limit and len(planner.as_stored(model, attr, text)) > limit:
        item.add_problem("{} can be at most {} characters.".format(header, limit), column=column_of(context, header))
        return False
    return True


def read_whole_number(text):
    """An int, or None if text isn't a whole number the database can hold."""
    try:
        number = values.whole_number(text)
    except ValueError:
        return None
    return number if number <= values.MAX_INT else None


# Countries the old plugin's files write that aren't ISO codes or names.
COUNTRY_ALIASES = {"uk": "GB", "u.k.": "GB", "england": "GB", "scotland": "GB", "wales": "GB"}


def read_country(context, item, header="Country"):
    text = context.value(item.row, header)
    if not text:
        return None
    text = COUNTRY_ALIASES.get(text.strip().lower(), text)
    try:
        return values.match_country(text, context.countries)
    except Invalid as error:
        item.add_warning("{} It will be left blank.".format(error), column=column_of(context, header))
        return None


def normal(text):
    return " ".join(str(text or "").split()).casefold()


def organization_names(organization):
    """Every name an organisation goes by, normalised: its ROR display name,
    labels, aliases, acronyms and custom label."""
    if organization is None:
        return set()
    names = {normal(name.value) for name in organization.names}
    names.add(normal(str(organization)))
    names.discard("")
    return names


def ror_organization_named(name):
    """The organisation Janeway's get_or_create_without_ror would link a
    typed institution to: the one with exactly this ROR label, or else
    alias. None if there's no single match."""
    from core import models as core_models

    for lookup in ("labels__value", "aliases__value"):
        found = list(core_models.Organization.objects.filter(**{lookup: name.strip()}).distinct()[:2])
        if len(found) == 1:
            return found[0]
    return None


def once_per_file(context, item, key, what):
    """A problem for the second row with the same key."""
    earlier = context.seen.get(key)
    if earlier:
        item.add_problem("{} is also on row {}. Each can only be listed once.".format(what, earlier))
        return False
    context.seen[key] = item.row.number
    return True


# People


PERSON_FIELDS = (
    ("Salutation", "salutation"),
    ("First name", "first_name"),
    ("Middle name", "middle_name"),
    ("Last name", "last_name"),
)


def plan_person(context, item, group="Account"):
    """Find or plan the account for a person row. Blank cells leave an
    existing account's details as they are. Returns a callable giving the
    account at apply time, or None if the row has a problem."""
    email = read_email(context, item)
    if not email:
        return None
    item.key = email
    from core import models as core_models

    given = {attr: context.value(item.row, header) for header, attr in PERSON_FIELDS}
    for header, attr in PERSON_FIELDS:
        if not fits(context, item, header, core_models.Account, attr, given[attr]):
            given[attr] = ""
    institution = context.value(item.row, "Institution")
    department = context.value(item.row, "Department")
    if not fits(context, item, "Institution", core_models.OrganizationName, "value", institution):
        institution = ""
    if not fits(context, item, "Department", core_models.ControlledAffiliation, "department", department):
        department = ""
    country = read_country(context, item)

    account = context.account(email)
    name = " ".join(part for part in (given["first_name"], given["last_name"]) if part)
    item.title = name or (account.full_name() if account else "")

    if account is None:
        item.is_new = True
        can_create_account(context, item, email)
        for header, attr in PERSON_FIELDS:
            if given[attr]:
                item.add_change(header, "", given[attr], group=group)
        if not given["last_name"] and not given["first_name"]:
            item.add_warning("No name is given, so the new account won't have one.")
        item.add_change("Account", "", "New account for {}".format(email), group=group)
    else:
        for header, attr in PERSON_FIELDS:
            old = getattr(account, attr) or ""
            if given[attr] and given[attr] != old:
                item.add_change(header, old, given[attr], group=group)
    affiliation_change = plan_account_affiliation(context, item, account, institution, department, country, group)

    def get_account(ctx):
        existing = core_models.Account.objects.filter(email__iexact=email).first()
        if existing is None:
            existing = create_account(ctx, email, **{attr: given[attr] for _header, attr in PERSON_FIELDS})
        else:
            changed = False
            for _header, attr in PERSON_FIELDS:
                if given[attr] and getattr(existing, attr) != given[attr]:
                    setattr(existing, attr, given[attr])
                    changed = True
            if changed:
                existing.save()
        if affiliation_change:
            apply_account_affiliation(existing, affiliation_change)
        return existing

    return get_account


def plan_account_affiliation(context, item, account, institution, department, country, group):
    """What the row changes about the account's primary affiliation, shown
    as changes, or None. An institution matching any of the current
    organisation's names (a ROR organisation's aliases, say) is no change.
    A ROR organisation's country comes from ROR, so the file's is ignored."""
    current = account.primary_affiliation() if account is not None else None
    organization = current.organization if current is not None else None
    old_institution = str(organization) if organization is not None else ""
    old_department = (current.department or "") if current is not None else ""
    old_country = organization.country if organization is not None else None

    new_institution = None
    target = organization
    if institution and normal(institution) not in organization_names(organization):
        new_institution = institution
        target = ror_organization_named(institution)
    if country and target is not None and target.ror_id:
        if target.country != country:
            item.add_warning(
                "{} is in Janeway's ROR data, so its country ({}) is used, not {}.".format(
                    str(target), target.country.name if target.country else "none", country.name,
                ),
                column=column_of(context, "Country"),
            )
        country = None

    change = {"institution": None, "department": None, "country": None}
    if new_institution:
        shown = new_institution
        if target is not None and target.ror_id:
            shown = "{} (ROR {})".format(str(target), target.ror_id)
        item.add_change("Institution", old_institution, shown, group=group)
        change["institution"] = new_institution
        if target is None and country is None and old_country is not None:
            # A new organisation keeps the person's country.
            country = old_country
    if country is not None and (country != old_country or new_institution):
        if country != old_country:
            item.add_change("Country", old_country.name if old_country else "", country.name, group=group)
        change["country"] = country
    if department and department != old_department:
        item.add_change("Department", old_department, department, group=group)
        change["department"] = department
    if all(value is None for value in change.values()):
        return None
    return change


def apply_account_affiliation(account, change):
    """A department or country alone updates the primary affiliation in
    place, so a ROR link is never dropped; a new institution goes through
    Janeway's own get_or_create_without_ror, which links ROR names."""
    from core import models as core_models

    current = account.primary_affiliation()
    if change["institution"] or current is None:
        department = change["department"]
        if department is None:
            department = (current.department or "") if current is not None else ""
        core_models.ControlledAffiliation.get_or_create_without_ror(
            institution=change["institution"] or "", department=department,
            country=change["country"] or "", account=account,
        )
        return
    if change["department"] is not None:
        current.department = change["department"]
        current.save()
    if change["country"] is not None and not current.organization.ror_id:
        core_models.ControlledAffiliation.get_or_create_without_ror(country=change["country"], account=account)


def has_role(account, journal, slug):
    from core import models as core_models

    return core_models.AccountRole.objects.filter(user=account, journal=journal, role__slug=slug).exists()


def plan_with_role(slug, label):
    def plan(context, item):
        get_account = plan_person(context, item)
        if get_account is None:
            return
        once_per_file(context, item, item.key, item.key)
        account = context.account(item.key)
        if account is None or not has_role(account, context.journal, slug):
            item.add_change("Role", "", label, group="Role")
        interests = []
        if slug == "reviewer":
            from core import models as core_models

            interests = [part.strip() for part in context.value(item.row, "Interests").split(";") if part.strip()]
            for term in interests:
                fits(context, item, "Interests", core_models.Interest, "name", term)
            current = set(account.interest.values_list("name", flat=True)) if account else set()
            added = [term for term in interests if term not in current]
            if added:
                item.add_change("Interests", ", ".join(sorted(current)), ", ".join(sorted(current | set(added))), group="Role")

        def op(ctx):
            from core import models as core_models

            person = get_account(ctx)
            person.add_account_role(slug, ctx.journal)
            for term in interests:
                interest = core_models.Interest.objects.filter(name=term).first() or core_models.Interest.objects.create(name=term)
                person.interest.add(interest)

        item.ops.append(op)
        if not item.changes:
            item.ops = []

    return plan


def plan_editorial_team(context, item):
    from core import models as core_models

    get_account = plan_person(context, item)
    group_name = required(context, item, "Group name")
    if get_account is None or not group_name:
        return
    item.email = item.key
    item.key = "{} in {}".format(item.key, group_name)
    once_per_file(context, item, item.key.lower(), "{} in {}".format(item.email, group_name))
    fits(context, item, "Group name", core_models.EditorialGroup, "name", group_name)
    group = core_models.EditorialGroup.objects.filter(journal=context.journal, name__iexact=group_name).first()
    account = context.account(email_of(item))
    if group is None:
        item.add_change("Group", "", "{} (new group)".format(group_name), group="Editorial team")
        if group_name.lower() not in context.seen:
            item.add_warning("The group \"{}\" isn't on the editorial team yet, so applying will create it.".format(group_name),
                             column=column_of(context, "Group name"))
            context.seen[group_name.lower()] = item.row.number
    elif account is None or not core_models.EditorialGroupMember.objects.filter(group=group, user=account).exists():
        item.add_change("Group", "", group.name, group="Editorial team")
    if not item.changes:
        return

    def op(ctx):
        person = get_account(ctx)
        team = core_models.EditorialGroup.objects.filter(journal=ctx.journal, name__iexact=group_name).first()
        if team is None:
            team = core_models.EditorialGroup.objects.create(
                journal=ctx.journal, name=group_name, sequence=ctx.journal.next_group_order(),
            )
        if not core_models.EditorialGroupMember.objects.filter(group=team, user=person).exists():
            core_models.EditorialGroupMember.objects.create(
                group=team, user=person, sequence=team.next_member_sequence(),
            )

    item.ops.append(op)


def email_of(item):
    return item.email or item.key


def journal_contacts(journal):
    from django.contrib.contenttypes.models import ContentType
    from core import models as core_models

    return core_models.ContactPerson.objects.filter(
        content_type=ContentType.objects.get_for_model(journal), object_id=journal.pk,
    )


def plan_contact(context, item):
    from django.contrib.contenttypes.models import ContentType
    from core import models as core_models

    name = required(context, item, "Name")
    email = read_email(context, item)
    role = required(context, item, "Role")
    if not (name and email and role):
        return
    item.key = email
    item.title = "{} ({})".format(name, role)
    # A journal has one contact per account, so an email can only be listed
    # once, whatever the role.
    once_per_file(context, item, ("contact", email), email)
    fits(context, item, "Role", core_models.ContactPerson, "role", role)
    account = context.account(email)
    first, _, last = name.rpartition(" ") if " " in name else ("", "", name)
    if account is None:
        fits(context, item, "Name", core_models.Account, "first_name", first)
        fits(context, item, "Name", core_models.Account, "last_name", last)
    if item.problems:
        return
    existing = None
    if account is not None:
        existing = journal_contacts(context.journal).filter(account=account).first()
    if existing is None:
        item.is_new = True
        item.add_change("Contact", "", "{}, {}".format(name, role), group="Contact page")
        if account is None and can_create_account(context, item, email):
            item.add_change("Account", "", "New account for {}".format(email), group="Contact page")
    elif existing.role != role:
        item.add_change("Role", existing.role, role, group="Contact page")
    if not item.changes or item.problems:
        return

    def op(ctx):
        person = core_models.Account.objects.filter(email__iexact=email).first()
        if person is None:
            person = create_account(ctx, email, first_name=first, last_name=last)
        contacts = journal_contacts(ctx.journal)
        contact = contacts.filter(account=person).first()
        if contact is None:
            last_sequence = max([c.sequence for c in contacts] or [0])
            core_models.ContactPerson.objects.create(
                content_type=ContentType.objects.get_for_model(ctx.journal), object_id=ctx.journal.pk,
                account=person, role=role, sequence=last_sequence + 1,
            )
        else:
            contact.role = role
            contact.save()

    item.ops.append(op)


# Articles named in a row


ID_TYPES = {"id": "id", "doi": "doi", "pub-id": "pubid", "pubid": "pubid", "pub id": "pubid"}


def find_article(context, item):
    from identifiers import models as identifier_models
    from submission import models as submission_models

    id_type_text = required(context, item, "Identifier type")
    identifier = required(context, item, "Identifier")
    if not (id_type_text and identifier):
        return None
    id_type = ID_TYPES.get(id_type_text.strip().lower())
    if id_type is None:
        item.add_problem("Identifier type must be id, doi or pub-id, not \"{}\".".format(id_type_text),
                         column=column_of(context, "Identifier type"))
        return None
    article = None
    if id_type == "id":
        number = read_whole_number(identifier)
        if number is None:
            try:
                values.whole_number(identifier)
                is_number = True
            except ValueError:
                is_number = False
            if not is_number:
                item.add_problem("A Janeway ID must be a whole number, not \"{}\".".format(identifier),
                                 column=column_of(context, "Identifier"))
                return None
            # A whole number too large to be an ID: no such article.
        else:
            article = submission_models.Article.objects.filter(journal=context.journal, pk=number).first()
    else:
        if id_type == "doi":
            try:
                identifier = values.parse_doi(identifier)
            except Invalid as error:
                item.add_problem(str(error), column=column_of(context, "Identifier"))
                return None
        found = identifier_models.Identifier.objects.filter(
            id_type=id_type, identifier__iexact=identifier, article__journal=context.journal,
        ).select_related("article").first()
        article = found.article if found else None
    if article is None:
        item.add_problem("There's no article in {} with {} {}.".format(context.journal.code, id_type_text, identifier),
                         column=column_of(context, "Identifier"))
    return article


# Peer reviews


REVIEW_FORM_NAME = "Imported reviews"


def read_date(context, item, header):
    text = context.value(item.row, header)
    if not text:
        return None
    try:
        return values.parse_date(text)
    except Invalid as error:
        item.add_problem(str(error), column=column_of(context, header))
        return None


def plan_review(context, item):
    from review import models as review_models
    from review.const import ReviewerDecisions, VisibilityOptions

    article = find_article(context, item)
    reviewer_email = read_email(context, item, "Reviewer email")
    editor_email = read_email(context, item, "Editor email")
    round_text = required(context, item, "Review round number")
    round_number = None
    if round_text:
        number = read_whole_number(round_text)
        if number is None or int(number) < 1:
            item.add_problem("Review round number must be a whole number from 1 to {:,}, not \"{}\".".format(
                values.MAX_INT, round_text), column=column_of(context, "Review round number"))
        else:
            round_number = int(number)
    decision = required(context, item, "Review recommendation").strip().lower().replace(" ", "_")
    decisions = [d.value for d in ReviewerDecisions]
    if decision and decision not in decisions:
        item.add_problem("Review recommendation must be one of: {}.".format(", ".join(decisions)),
                         column=column_of(context, "Review recommendation"))
    visibility = required(context, item, "Visibility").strip().lower()
    visibilities = [v.value for v in VisibilityOptions]
    if visibility and visibility not in visibilities:
        item.add_problem("Visibility must be one of: {}.".format(", ".join(visibilities)),
                         column=column_of(context, "Visibility"))
    assigned = read_date(context, item, "Date assigned")
    started = read_date(context, item, "Date accepted/started")
    completed = read_date(context, item, "Date completed")
    body = context.value(item.row, "Review body")
    filename = context.value(item.row, "Review filename")
    member = None
    filename_column = column_of(context, "Review filename")
    if filename and is_absolute_path(filename) and not context.workbook.is_zip:
        # The old plugin's exports wrote the review file's path on its
        # server, which can't be read here. The rest of the row is used.
        item.add_warning("{} is a path on another computer, so the review file is left out. To add it, "
                         "upload a zip with the spreadsheet and the file.".format(filename), column=filename_column)
        filename = ""
    if filename:
        if not context.workbook.is_zip:
            item.add_problem("Review filename names a file, but the spreadsheet was uploaded on its own. "
                             "Upload a zip containing the spreadsheet and the review files.",
                             column=filename_column)
        else:
            member = context.workbook.find_member(filename, item.row)
            if member is None and is_absolute_path(filename):
                member = member_by_basename(context, item, filename, filename_column)
            if member is None:
                item.add_problem("{} isn't in the zip.".format(filename), column=filename_column)

    if article is not None:
        item.article = article
        item.title = "{} · review by {}".format(article.title, reviewer_email or "?")
    if item.problems:
        return
    item.key = "{}/{}/{}".format(article.pk, round_number, reviewer_email)
    once_per_file(context, item, item.key, "This reviewer's review of this article in this round")

    reviewer = context.account(reviewer_email)
    editor = context.account(editor_email)
    new_accounts = sorted({email for email, person in ((reviewer_email, reviewer), (editor_email, editor)) if person is None})
    stored_body = planner.as_stored(review_models.ReviewAssignmentAnswer, "answer", body) if body else ""
    existing = None
    if reviewer is not None:
        existing = review_models.ReviewAssignment.objects.filter(
            article=article, reviewer=reviewer, review_round__round_number=round_number,
        ).first()
    withdrawn = decision == "withdrawn"
    # Every value the apply writes is worked out here and shown, so the
    # fingerprint covers it.
    if existing is None:
        complete = completed or (withdrawn and (started or assigned)) or None
        accepted = started
        due = review_due(completed, assigned)
    else:
        complete = completed or existing.date_complete or (withdrawn and (started or assigned)) or None
        accepted = started or existing.date_accepted
        # An existing assignment's due date only moves when the file gives dates.
        due = review_due(completed, assigned) if (completed or assigned) else existing.date_due
    complete_when_applied = withdrawn and complete is None
    if (complete or complete_when_applied) and not accepted and not withdrawn:
        accepted = complete or assigned
    is_complete = bool(complete) or complete_when_applied or (existing is not None and existing.is_complete)

    def shown(value):
        return values.format_date(value) if value else ""

    shown_values = [
        ("Reviewer", reviewer_email),
        ("Editor", editor_email),
        ("Round", round_number),
        ("Recommendation", decision),
        ("Visibility", visibility),
        ("Date assigned", shown(assigned)),
        ("Date accepted", shown(accepted)),
        ("Date completed", "when applied" if complete_when_applied else shown(complete)),
        ("Date due", due.isoformat() if due else "28 days after it's applied"),
        ("Complete", "yes" if is_complete else "no"),
    ]
    if existing is None:
        item.is_new = True
        for label, value in shown_values:
            if value:
                item.add_change(label, "", value, group="Review")
        if body:
            item.add_change("Review", "", body[:300], group="Review")
        if filename:
            item.add_change("Review file", "", filename, group="Review")
    else:
        current = {
            "Editor": existing.editor.email.lower() if existing.editor else "",
            "Recommendation": existing.decision or "",
            "Visibility": existing.visibility or "",
            "Date assigned": shown(existing.date_requested),
            "Date accepted": shown(existing.date_accepted),
            "Date completed": shown(existing.date_complete),
            "Date due": existing.date_due.isoformat() if existing.date_due else "",
            "Complete": "yes" if existing.is_complete else "no",
        }
        for label, value in shown_values:
            if label in current and value and str(value) != current[label]:
                item.add_change(label, current[label], value, group="Review")
        if existing.form_id is None:
            item.add_change("Review form", "", "the journal's review form", group="Review")
        if filename and existing.review_file_id is None:
            item.add_change("Review file", "", filename, group="Review")
        if body:
            answers = list(review_answers(existing))
            if not any(answer.answer == stored_body for answer in answers):
                old = answers[0].answer if answers else ""
                item.add_change("Review", (old or "")[:300], body[:300], group="Review")
    if editor is None or not review_models.EditorAssignment.objects.filter(article=article, editor=editor).exists():
        item.add_change("Editor assignment", "", editor_email, group="Review")
    for email in new_accounts:
        header = "Reviewer email" if email == reviewer_email else "Editor email"
        if can_create_account(context, item, email, header):
            item.add_change("Account", "", "New account for {}, without a name".format(email), group="Review")
    if item.problems:
        return
    if not item.changes:
        return

    if not review_form_for_import(context.journal) and "review_form" not in context.seen:
        context.seen["review_form"] = True
        context.plan.file_warnings.append(problem(
            "The journal has no review form with a text area, so applying will create one "
            "called \"{}\" to hold the review text.".format(REVIEW_FORM_NAME),
        ))

    def op(ctx):
        from core import files, models as core_models

        def account_for(email):
            person = core_models.Account.objects.filter(email__iexact=email).first()
            if person is None:
                person = create_account(ctx, email)
            return person

        reviewer_account = account_for(reviewer_email)
        editor_account = account_for(editor_email)
        review_round = review_models.ReviewRound.objects.filter(article=article, round_number=round_number).first()
        if review_round is None:
            review_round = review_models.ReviewRound.objects.create(article=article, round_number=round_number)
        assignment = review_models.ReviewAssignment.objects.filter(
            article=article, reviewer=reviewer_account, review_round=review_round,
        ).first()
        if assignment is None:
            assignment = review_models.ReviewAssignment(
                article=article, reviewer=reviewer_account, review_round=review_round,
            )
        assignment.editor = editor_account
        assignment.decision = decision
        assignment.visibility = visibility
        assignment.date_due = due or (timezone.now() + datetime.timedelta(days=28)).date()
        assignment.date_accepted = accepted
        assignment.date_complete = timezone.now() if complete_when_applied else complete
        assignment.is_complete = is_complete
        form = ctx.review_form()
        assignment.form = assignment.form or form
        assignment.save()
        if assigned:
            review_models.ReviewAssignment.objects.filter(pk=assignment.pk).update(date_requested=assigned)
            assignment.date_requested = assigned
        if body:
            answers = list(review_answers(assignment))
            if not any(answer.answer == stored_body for answer in answers):
                if answers:
                    # Re-importing a changed review replaces its text rather
                    # than adding a second copy.
                    answers[0].answer = body
                    answers[0].save()
                else:
                    element = review_text_element(assignment.form) or review_text_element(form)
                    answer = review_models.ReviewAssignmentAnswer.objects.create(
                        assignment=assignment, original_element=element, answer=body,
                        author_can_see=element.default_visibility,
                    )
                    element.snapshot(answer)
        if member and assignment.review_file_id is None:
            ctx.watch(article)
            uploaded = ctx.member_file(member)
            try:
                saved = files.save_file_to_article(uploaded, article, reviewer_account, label="Review file")
            finally:
                uploaded.close()
            assignment.review_file = saved
            assignment.save()
        if not review_models.EditorAssignment.objects.filter(article=article, editor=editor_account).exists():
            review_models.EditorAssignment.objects.create(article=article, editor=editor_account, editor_type="editor")

    item.ops.append(op)


def is_absolute_path(path):
    return path.startswith(("/", "\\")) or bool(re.match(r"^[A-Za-z]:[\\/]", path))


def member_by_basename(context, item, path, column):
    """The zip file with the same name as an absolute path's last part. If
    several share it, the first by path is used, with a warning."""
    index = context.seen.get(("index", "basename"))
    if index is None:
        index = {}
        for name, member in sorted(context.workbook.root_members.items()):
            index.setdefault(re.split(r"[\\/]", name)[-1].lower(), []).append(member)
        context.seen[("index", "basename")] = index
    found = index.get(re.split(r"[\\/]", path)[-1].lower(), [])
    if len(found) > 1:
        item.add_warning("The zip has {} files named like {}, so {} is used.".format(
            len(found), path, found[0]), column=column)
    return found[0] if found else None


def review_due(completed, assigned):
    """The due date Janeway needs: the completed date, or four weeks after
    the assigned date. None when the file gives neither."""
    when = completed or (assigned + datetime.timedelta(days=28) if assigned else None)
    if when is None:
        return None
    return timezone.localtime(when, values.journal_timezone()).date()


def review_answers(assignment):
    """The assignment's text answers, which hold an imported review."""
    from django.db.models import Q
    from review import models as review_models

    return review_models.ReviewAssignmentAnswer.objects.filter(
        Q(original_element__kind="textarea") | Q(frozen_element__kind="textarea"), assignment=assignment,
    ).distinct().order_by("pk")


def review_text_element(form):
    if form is None:
        return None
    return form.elements.filter(kind="textarea").order_by("order").first()


def review_form_for_import(journal):
    from review import models as review_models

    for form in review_models.ReviewForm.objects.filter(journal=journal, deleted=False).order_by("pk"):
        if review_text_element(form):
            return form
    return None


# Article images


MAX_IMAGE_BYTES = 20 * 1024 * 1024


def plan_image(context, item):
    from core import models as core_models

    article = find_article(context, item)
    url = required(context, item, "URL")
    url_column = column_of(context, "URL")
    if url and not re.match(r"^https?://\S+$", url):
        item.add_problem("\"{}\" isn't a web link. It should start with https://.".format(url), column=url_column)
    elif url:
        try:
            parse_public_url(url)
        except DownloadRefused:
            item.add_problem("\"{}\" isn't a link we can download from: it has a backslash, a user name "
                             "or characters links can't contain.".format(url), column=url_column)
    if article is None or item.problems:
        return
    item.article = article
    item.title = article.title
    item.key = str(article.pk)
    once_per_file(context, item, article.pk, "Article {}".format(article.pk))
    current = article.large_image_file
    # The file's description keeps the link it was imported from and the
    # stored file it became. Importing the same link again changes nothing
    # unless the image was replaced in Janeway since.
    imported_from = imported_image_url(current)
    if imported_from is not None and imported_from == planner.as_stored(core_models.File, "description", url):
        return
    shown_current = (imported_from or current.description or current.original_filename) if current else ""
    item.is_new = current is None
    item.add_change("Large image", shown_current, url, group="Image")
    context.plan.prepare.append((item, url, url_column))

    def op(ctx):
        from django.core.files import File
        from core import files

        path, name = ctx.downloads[item.key]
        ctx.watch(article)
        existing = article.large_image_file
        with open(path, "rb") as f:
            if existing is None:
                saved = files.save_file_to_article(File(f, name=name), article, ctx.user, label="Large image file")
            else:
                # As Janeway's own upload does: the file record is kept, with
                # the old file in its history, rather than left orphaned.
                saved = files.overwrite_file(File(f, name=name), existing, ("articles", article.pk))
        saved.privacy = "public"
        saved.description = image_identity(url, saved)
        saved.save()
        article.large_image_file = saved
        article.save()
        resize_large_image(saved.self_article_path(), name)

    item.ops.append(op)


IMAGE_IDENTITY_SEPARATOR = "|"


def image_identity(url, saved):
    return "{}{}{}".format(url, IMAGE_IDENTITY_SEPARATOR, saved.uuid_filename)


def imported_image_url(current):
    """The link the article's image was imported from, if it's still the
    file that import stored, else None."""
    if current is None or not current.description:
        return None
    url, separator, uuid_filename = current.description.rpartition(IMAGE_IDENTITY_SEPARATOR)
    if not separator or not url or uuid_filename != current.uuid_filename:
        return None
    return url


def resize_large_image(path, name):
    """Resize and crop the image as Janeway does when an editor uploads
    one. Its function reports small images through the current request's
    messages, and a job has no request, so it gets one that keeps them."""
    from core import logic as core_logic
    from core import middleware

    class Messages:
        def add(self, level, message, extra_tags=""):
            pass

    class Quiet:
        _messages = Messages()

    previous = getattr(middleware._threadlocal, "request", None)
    middleware._threadlocal.request = Quiet()
    try:
        core_logic.resize_and_crop(path, field_name="Large image", original_filename=name)
    finally:
        middleware._threadlocal.request = previous


DOWNLOAD_SECONDS = 60
SOCKET_SECONDS = 10
MAX_REDIRECTS = 5
PIECE_BYTES = 64 * 1024
MAX_JOB_IMAGE_BYTES = 500 * 1024 * 1024


class DownloadRefused(Exception):
    pass


@dataclass
class UrlParts:
    scheme: str
    host: str
    port: int
    target: str

    @property
    def host_header(self):
        host = "[{}]".format(self.host) if ":" in self.host else self.host
        default = 443 if self.scheme == "https" else 80
        return host if self.port == default else "{}:{}".format(host, self.port)


def parse_public_url(url):
    """The parts of an http(s) link, read as urllib3 (which makes the
    request) reads them. Backslashes, whitespace, control characters and
    user names (an @ before the host) are refused: parsers disagree about
    them, and that's how a link names one host to a check and another to
    the request."""
    from urllib3.exceptions import LocationParseError
    from urllib3.util import parse_url

    if not isinstance(url, str) or any(c == "\\" or c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url):
        raise DownloadRefused()
    scheme, separator, rest = url.partition("://")
    if not separator or scheme.lower() not in ("http", "https"):
        raise DownloadRefused()
    if "@" in re.split(r"[/?#]", rest, maxsplit=1)[0]:
        raise DownloadRefused()
    try:
        parsed = parse_url(url)
    except (LocationParseError, ValueError, UnicodeError):
        raise DownloadRefused()
    if parsed.scheme not in ("http", "https") or not parsed.host or parsed.auth:
        raise DownloadRefused()
    host = parsed.host.strip("[]").lower()
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return UrlParts(parsed.scheme, host, port, parsed.request_uri or "/")


def is_public_address(ip):
    """False for private, loopback, link-local, reserved and multicast
    addresses, and for IPv6 forms that carry an IPv4 address (mapped,
    compatible, NAT64 and 6to4), which can reach an internal one."""
    import ipaddress

    if ip.version == 6:
        if ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        elif any(ip in ipaddress.ip_network(net) for net in ("::/96", "64:ff9b::/96", "64:ff9b:1::/48", "2002::/16")):
            return False
    return ip.is_global and not ip.is_multicast


def check_public_url(url):
    """The link's parts and the one checked address to connect to. Every
    address the host resolves to must be public. Raises DownloadRefused."""
    import ipaddress
    import socket

    parts = parse_public_url(url)
    try:
        addresses = socket.getaddrinfo(parts.host, parts.port, proto=socket.IPPROTO_TCP)
    except (OSError, ValueError, UnicodeError):
        raise DownloadRefused()
    ips = []
    for address in addresses:
        try:
            ip = ipaddress.ip_address(address[4][0].split("%")[0])
        except ValueError:
            raise DownloadRefused()
        if not is_public_address(ip):
            raise DownloadRefused()
        ips.append(ip)
    if not ips:
        raise DownloadRefused()
    return parts, str(ips[0])


def open_pool(parts, ip):
    """A connection pool to the checked address. For https the TLS name
    (SNI) and certificate check use the link's host, not the address, so
    the address can't be swapped by a second DNS lookup."""
    import requests.certs
    import urllib3

    timeout = urllib3.Timeout(connect=SOCKET_SECONDS, read=SOCKET_SECONDS)
    if parts.scheme == "https":
        return urllib3.HTTPSConnectionPool(
            ip, parts.port, timeout=timeout, retries=False, maxsize=1,
            cert_reqs="CERT_REQUIRED", ca_certs=requests.certs.where(),
            assert_hostname=parts.host, server_hostname=parts.host,
        )
    return urllib3.HTTPConnectionPool(ip, parts.port, timeout=timeout, retries=False, maxsize=1)


class Download:
    def __init__(self, response, pool):
        self.response = response
        self.pool = pool
        self.status_code = response.status
        self.headers = response.headers

    def pieces(self):
        while True:
            piece = self.response.read(PIECE_BYTES, decode_content=False)
            if not piece:
                return
            yield piece

    def close(self):
        try:
            self.response.release_conn()
        finally:
            self.pool.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def fetch(url, deadline=None):
    """The response for url, following redirects by hand so each hop's
    address is checked, and connecting to that checked address. Raises
    DownloadRefused."""
    import time
    from urllib.parse import urljoin

    import urllib3

    deadline = deadline or time.monotonic() + DOWNLOAD_SECONDS
    for _hop in range(MAX_REDIRECTS + 1):
        if time.monotonic() > deadline:
            raise DownloadRefused()
        parts, ip = check_public_url(url)
        pool = open_pool(parts, ip)
        try:
            response = pool.urlopen(
                "GET", parts.target, redirect=False, retries=False, preload_content=False,
                assert_same_host=False, decode_content=False,
                headers={"Host": parts.host_header, "User-Agent": "Janeway batch import",
                         "Accept-Encoding": "identity"},
            )
        except (urllib3.exceptions.HTTPError, OSError, ValueError):
            pool.close()
            raise DownloadRefused()
        download = Download(response, pool)
        location = response.headers.get("location")
        if response.status in (301, 302, 303, 307, 308) and isinstance(location, str) and location:
            download.close()
            url = urljoin(url, location)
            continue
        return download
    raise DownloadRefused()


def verified_image(path):
    """The image's format as Pillow reads it. Raises ValueError with the
    reason for anything Pillow can't verify, including decompression
    bombs."""
    import warnings

    from PIL import Image, UnidentifiedImageError

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(path) as image:
                image_format = image.format
                image.verify()
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise ValueError("is too many pixels to use safely")
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError):
        raise ValueError("isn't an image we can read")
    return image_format


IMAGE_FORMAT_EXTENSIONS = {"JPEG": ".jpg", "PNG": ".png", "GIF": ".gif", "WEBP": ".webp", "TIFF": ".tif", "BMP": ".bmp"}


def download_images(plan, folder):
    """Fetch every image before the transaction starts, so a broken link
    stops the import before anything is changed."""
    import time

    downloads = {}
    total = 0
    for item, url, column in plan.prepare:
        could_not = "Couldn't download {}. Check the link opens the image in a browser.".format(url)
        if total > MAX_JOB_IMAGE_BYTES:
            item.add_problem("The images in this file come to more than {} MB. Split it into smaller "
                             "files.".format(MAX_JOB_IMAGE_BYTES // (1024 * 1024)), column=column)
            continue
        deadline = time.monotonic() + DOWNLOAD_SECONDS
        try:
            response = fetch(url, deadline)
        except DownloadRefused:
            item.add_problem(could_not, column=column)
            continue
        with response:
            if response.status_code != 200:
                item.add_problem(could_not, column=column)
                continue
            content_type = (response.headers.get("content-type") or "").split(";")[0].strip().lower()
            if content_type == "image/svg+xml":
                item.add_problem("{} is an SVG. Link to a PNG, JPEG or GIF instead.".format(url), column=column)
                continue
            if not content_type.startswith("image/"):
                item.add_problem("{} isn't an image. Link straight to the image file.".format(url), column=column)
                continue
            path = os.path.join(folder, "{}-{}".format(item.key, len(downloads)))
            size = 0
            failed = None
            try:
                with open(path, "wb") as out:
                    for piece in response.pieces():
                        size += len(piece)
                        if size > MAX_IMAGE_BYTES:
                            failed = "{} is larger than {} MB.".format(url, MAX_IMAGE_BYTES // (1024 * 1024))
                            break
                        if time.monotonic() > deadline:
                            failed = "{} took more than {} seconds to download.".format(url, DOWNLOAD_SECONDS)
                            break
                        out.write(piece)
            except Exception:
                failed = could_not
            total += size
        if failed:
            item.add_problem(failed, column=column)
            continue
        try:
            image_format = verified_image(path)
        except ValueError as error:
            item.add_problem("{} {}.".format(url, error), column=column)
            continue
        name = os.path.basename(url.split("?")[0].split("#")[0]) or "image"
        extension = IMAGE_FORMAT_EXTENSIONS.get(image_format, "")
        if os.path.splitext(name)[1].lower() not in (extension, ".jpeg" if extension == ".jpg" else extension):
            name = os.path.splitext(name)[0] + extension
        downloads[item.key] = (path, name)
    return downloads


PLANNERS = {
    EDITORIAL_TEAM: plan_editorial_team,
    REVIEWERS: plan_with_role("reviewer", "Reviewer"),
    EDITORS: plan_with_role("editor", "Editor"),
    CONTACTS: plan_contact,
    REVIEWS: plan_review,
    IMAGES: plan_image,
}


# Apply


class ProblemsFound(Exception):
    def __init__(self, plan):
        self.plan = plan


class PlanChanged(Exception):
    def __init__(self, plan):
        self.plan = plan


def apply(kind, journal, workbook, user, expected_fingerprint, options=None, progress=None, before_commit=None):
    from plugins.batch.applier import ApplyContext

    def report(done, total, phase):
        if progress:
            progress(done, total, phase)

    with tempfile.TemporaryDirectory() as folder:
        downloads = {}
        if kind.code == IMAGES:
            plan = build_plan(kind, journal, workbook, user, options)
            report(0, len(plan.prepare), "Downloading images")
            downloads = download_images(plan, folder)
            if plan.has_problems:
                raise ProblemsFound(plan)

        ctx = None
        try:
            with transaction.atomic():
                lock_journal(journal.pk)
                plan = build_plan(
                    kind, journal, workbook, user, options,
                    progress=lambda done, total: report(done, total, "Checking the file again"),
                )
                if plan.has_problems:
                    raise ProblemsFound(plan)
                if plan.fingerprint() != expected_fingerprint:
                    raise PlanChanged(plan)
                ctx = ApplyContext(journal, workbook, user, plan)
                ctx.created_accounts = []
                ctx.downloads = downloads
                ctx.review_form = lambda: ensure_review_form(journal)
                items = [item for item in plan.items if item.ops]
                for index, item in enumerate(items, start=1):
                    for op in item.ops:
                        op(ctx)
                    report(index, len(items), "Applying changes")
                if before_commit:
                    before_commit()
                created = list(ctx.created_accounts)
                if kind.reset_option and (options or {}).get("send_reset"):
                    transaction.on_commit(lambda: send_resets(journal, user, created))
            return plan
        except Exception:
            if ctx is not None:
                ctx.forget_written_files()
            raise
        finally:
            if ctx is not None:
                ctx.close()


def ensure_review_form(journal):
    from review import models as review_models

    form = review_form_for_import(journal)
    if form is not None:
        return form
    form = review_models.ReviewForm.objects.create(
        journal=journal, name=REVIEW_FORM_NAME,
        intro="Reviews imported from a spreadsheet.", thanks="Thank you.",
    )
    element = review_models.ReviewFormElement.objects.create(
        name="Review", kind="textarea", required=True, order=1, default_visibility=True,
    )
    form.elements.add(element)
    return form


def send_resets(journal, user, accounts):
    """Password reset emails for the accounts the import created, so new
    reviewers and editors can log in."""
    import logging

    from core import logic as core_logic

    request = SystemRequest(journal, user)
    for account in accounts:
        try:
            core_logic.start_reset_process(request, account)
        except Exception:
            logging.getLogger(__name__).exception("Couldn't send a password reset to %s", account.email)


class SystemRequest:
    """Enough of a request for Janeway's email functions."""

    def __init__(self, journal, user):
        from django.http import QueryDict

        self.journal = journal
        self.press = journal.press
        self.repository = None
        self.site_type = journal
        self.user = user
        self.GET = QueryDict()
        self.POST = QueryDict()
        self.FILES = {}
        self.META = {"REMOTE_ADDR": "127.0.0.1"}
        self.model_content_type = None
        self.path = "/"

    def build_absolute_uri(self, location="/"):
        return self.journal.site_url(location)

    def get_host(self):
        return self.journal.domain or ""


# Templates


def template_csv(kind):
    from plugins.batch import spreadsheets

    import io

    out = io.StringIO()
    spreadsheets.write_csv(out, [col.header for col in kind.columns], kind.sample)
    return out.getvalue()
