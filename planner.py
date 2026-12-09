"""Work out what an import would change, without changing anything.

build_plan() reads a Workbook and returns a Plan: for each article, its
action (new, update, no change or can't import), the changes shown to the
user, the problems that stop the import, and the operations the apply step
runs. The apply step builds the plan again inside its transaction, so the
operations always act on the current state of each article.
"""

import hashlib
import json
from dataclasses import dataclass, field
from typing import Optional

from django.utils.html import strip_tags

from plugins.batch import layout, schema, values
from plugins.batch.spreadsheets import cell_text, problem
from plugins.batch.values import CLEAR, Invalid

ARTICLE_GROUP = "Article"
FILES_GROUP = "Galleys"
AUTHORS_GROUP = "Authors"

NONE_SHOWN = ""


@dataclass
class Change:
    group: str
    field: str
    old: str
    new: str

    def as_dict(self):
        return {"group": self.group, "field": self.field, "old": self.old, "new": self.new}


@dataclass
class ArticlePlan:
    key: object  # int, "new-…", or the raw text of a bad key
    sequence: int
    article: object = None
    row: object = None  # its first row
    other_rows: list = field(default_factory=list)  # the rows after it
    author_rows: list = field(default_factory=list)  # rows with author values
    changes: list = field(default_factory=list)
    # Existing articles with the same title as this new one (pks).
    same_title_as: list = field(default_factory=list)
    problems: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    ops: list = field(default_factory=list)
    create_values: dict = field(default_factory=dict)
    key_problem: bool = False
    # Problems and warnings already added, so each is added once without
    # searching the lists (an item can have thousands).
    seen_notes: set = field(default_factory=set, repr=False, compare=False)
    rows_by_number: object = field(default=None, repr=False, compare=False)

    def note_once(self, kind, entry):
        marker = (kind, tuple(sorted(entry.items())))
        if marker in self.seen_notes:
            return False
        self.seen_notes.add(marker)
        return True

    @property
    def is_new(self):
        return isinstance(self.key, str) and self.key.startswith("new-")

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
    def title(self):
        if self.article is not None:
            return strip_tags(self.article.title or "")
        if self.row is not None:
            return strip_tags(cell_text(self.row.get("Article title")))
        return ""

    @property
    def rows(self):
        """The item's rows as people should find them: numbers in its own
        spreadsheet, and that spreadsheet's name when there are several."""
        rows = ([self.row] if self.row is not None else []) + self.other_rows
        numbers = [row.source_row if row.source else row.number for row in rows]
        result = {schema.ARTICLES: numbers}
        if self.row is not None and self.row.source:
            result["file"] = self.row.source
        return result

    def row_at(self, number):
        # Indexed once the rows are known: an article can have thousands,
        # and every note looks its row up.
        rows = ([self.row] if self.row is not None else []) + self.other_rows
        if self.rows_by_number is None or self.rows_by_number[0] != len(rows):
            self.rows_by_number = (len(rows), {row.number: row for row in reversed(rows)})
        return self.rows_by_number[1].get(number)

    def add_change(self, field_name, old, new, op=None, group=ARTICLE_GROUP):
        self.changes.append(Change(group, field_name, shortened(display(old)), shortened(display(new))))
        if op:
            self.ops.append(op)

    def add_problem(self, message, row=None, column=""):
        if row is None and self.row is not None:
            row = self.row.number
        entry = problem(message, schema.ARTICLES, row, column, row=self.row_at(row))
        if self.note_once("problem", entry):
            self.problems.append(entry)

    def add_warning(self, message, row=None, column=""):
        if row is None and self.row is not None:
            row = self.row.number
        entry = problem(message, schema.ARTICLES, row, column, row=self.row_at(row))
        if self.note_once("warning", entry):
            self.warnings.append(entry)


@dataclass
class Plan:
    items: list = field(default_factory=list)
    file_problems: list = field(default_factory=list)
    file_warnings: list = field(default_factory=list)
    new_issues: dict = field(default_factory=dict)
    # Sections the import will create, by lower-cased name.
    new_sections: dict = field(default_factory=dict)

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
            "warnings": sum(len(item.warnings) for item in self.items)
            + len(self.file_warnings),
            "file_warnings": self.file_warnings,
            "articles": len(self.items),
        }

    @property
    def has_problems(self):
        return bool(self.file_problems) or any(item.problems for item in self.items)

    def fingerprint(self):
        content = [
            [
                str(item.key),
                item.action,
                [change.as_dict() for change in item.changes],
            ] + ([sorted(item.same_title_as)] if item.same_title_as else [])
            for item in self.items
        ]
        return hashlib.sha256(
            json.dumps(content, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()


def same_text(old, new):
    """Whether two texts match, ignoring the whitespace and line endings that
    spreadsheet programs change, and the control characters an XLSX file
    can't hold (the export drops them)."""
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE

    def clean(text):
        text = ILLEGAL_CHARACTERS_RE.sub("", str(text or ""))
        return "\n".join(line.rstrip() for line in text.replace("\r\n", "\n").replace("\r", "\n").strip().split("\n"))

    return clean(old) == clean(new)


def as_stored(model, attr, value):
    """What saving value in model.attr would store. Janeway's bleach fields
    clean HTML on save ("A & B" is stored as "A &amp; B"), so a change is
    worked out against the cleaned value, or the same file would show the
    same change for ever."""
    import types

    if not isinstance(value, str) or value == "":
        return value
    field = model._meta.get_field(attr)
    if not type(field).__name__.endswith("BleachField") and not hasattr(field, "bleach_kwargs"):
        return value
    holder = types.SimpleNamespace(**{field.attname: value})
    try:
        return field.pre_save(holder, False)
    except Exception:
        return value


def same_stored(model, attr, old, new):
    """Whether new is what's stored as old. Both are compared as they'd be
    stored: text saved before Janeway cleaned HTML on save (or cleaned by an
    older version) would otherwise never match its own export."""
    if same_text(old, as_stored(model, attr, new)):
        return True
    if isinstance(old, str) and len(old) > CLEANED_MAX_CHARS:
        return False
    return same_text(as_stored(model, attr, old), as_stored(model, attr, new))


# Janeway cleans HTML fields with bleach on save, which slows down faster than
# the text grows; past this, a value isn't cleaned to compare it.
CLEANED_MAX_CHARS = 100000


def is_cleaned_field(model, attr):
    try:
        field = model._meta.get_field(attr)
    except Exception:
        return False
    return type(field).__name__.endswith("BleachField") or hasattr(field, "bleach_kwargs")


def text_limit(model, attr):
    try:
        return model._meta.get_field(attr).max_length
    except Exception:
        return None


def too_long(item, header, value, limit, row=None, model=None, attr=None):
    """Add a problem if value won't fit; return whether it was too long.
    Given the model and attr, it's the stored value that has to fit: a
    bleach field stores "&" as "&amp;", which can push it over."""
    if not isinstance(value, str):
        return False
    if model is not None and len(value) > CLEANED_MAX_CHARS and is_cleaned_field(model, attr):
        item.add_problem(
            "{} is {:,} characters long, but can be at most {:,}.".format(header, len(value), CLEANED_MAX_CHARS),
            row=row, column=header,
        )
        return True
    if not limit:
        return False
    if len(value) > limit:
        item.add_problem(
            "{} is {} characters long, but can be at most {}.".format(header, len(value), limit),
            row=row, column=header,
        )
        return True
    if model is not None and len(as_stored(model, attr, value)) > limit:
        item.add_problem(
            "{} is {} characters long once its &, < and > are stored as HTML codes, but "
            "can be at most {}. Shorten it.".format(header, len(as_stored(model, attr, value)), limit),
            row=row, column=header,
        )
        return True
    return False


# Changes are stored on the job and shown on its page: a long value is cut
# short there. Its digest stays, so the fingerprint still notices a
# difference past the cut.
SHOWN_MAX_CHARS = 2000


def shortened(text):
    if len(text) <= SHOWN_MAX_CHARS:
        return text
    digest = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:12]
    return "{}… ({:,} characters in all; {})".format(text[:SHOWN_MAX_CHARS], len(text), digest)


def display(value):
    """A value as shown in the preview."""
    if value is None or value is CLEAR:
        return NONE_SHOWN
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, (list, tuple)):
        return ", ".join(str(part) for part in value)
    if hasattr(value, "isoformat"):
        return values.format_date(value)
    return str(value)


# Building the plan


def build_plan(journal, workbook, user=None, progress=None, lock=False):
    """Work out what an upload would do. With lock=True (inside the apply
    transaction) the existing articles are locked, so two applies touching
    the same articles take turns and the second sees the first's changes."""
    plan = Plan(file_problems=list(workbook.problems), file_warnings=list(workbook.warnings))
    if workbook.problems:
        return plan

    columns = schema.columns(journal)
    sheet = workbook.sheet(schema.ARTICLES)
    check_headers(plan, sheet, columns)
    if plan.file_problems:
        return plan

    context = PlanContext(journal, workbook, plan, columns, user, lock=lock)
    check_journal_code(context, sheet)
    if plan.file_problems:
        return plan
    items = context.collect_items(sheet)
    total = len(items)
    for index, item in enumerate(items, start=1):
        if not item.key_problem:
            plan_article(context, item)
        if progress:
            progress(index, total)
    check_across_items(context, items)
    plan.items = items
    return plan


def check_headers(plan, sheet, columns):
    if sheet is None:
        return
    known = {column.normalised for column in columns}
    known.add(schema.normalise_header("Problems"))
    # Added to the problems file of a zip with several spreadsheets.
    known.update(schema.normalise_header(h) for h in spreadsheets_columns())
    if not sheet.has_column("Janeway ID"):
        plan.file_problems.append(problem(
            "The sheet has no Janeway ID column. It's needed to match each row "
            "to an article.",
            sheet.name, 1, "Janeway ID",
        ))
    for header in sheet.headers:
        normalised = schema.normalise_header(header)
        if not header or normalised in known:
            continue
        plan.file_warnings.append(problem(
            "The column \"{}\" isn't one we recognise, so it will be "
            "ignored. Check the spelling against the template.".format(header),
            sheet.name, 1, header,
        ))


def spreadsheets_columns():
    from plugins.batch.spreadsheets import SOURCE_HEADERS

    return SOURCE_HEADERS


def check_journal_code(context, sheet):
    """Stop a file meant for another journal, if it says which journal."""
    if not sheet.has_column("Journal code"):
        return
    code = context.journal.code
    for row in sheet.rows:
        given = cell_text(row.get("Journal code"))
        if given and given.lower() != code.lower():
            context.plan.file_problems.append(problem(
                "Journal code is {}, but this is {}. Check you're uploading "
                "the file to the right journal, or clear the Journal code "
                "column.".format(given, code),
                sheet.name, row.number, "Journal code", row=row,
            ))
            return


class PlanContext:
    def __init__(self, journal, workbook, plan, columns, user, lock=False):
        self.lock = lock
        self.countries = None  # Loaded on first use.
        self.ror_organizations = {}
        self.journal = journal
        self.workbook = workbook
        self.plan = plan
        self.user = user
        self.columns = {column.normalised: column for column in columns}
        self.sections = list(values.journal_sections(journal))
        self.licences = list(values.journal_licences(journal))
        self.issue_type = self._issue_type()
        self.issue_cache = {}
        self.accounts_by_email = None  # Loaded on first use, for the whole file.

    def account_for_email(self, email):
        """The account with this email (any case), looked up with every
        email in the file at once rather than one query per author."""
        from django.db.models.functions import Lower

        from core import models as core_models

        if not email:
            return None
        email = email.strip().lower()
        if self.accounts_by_email is None:
            self.accounts_by_email = {}
            sheet = self.workbook.sheet(schema.ARTICLES)
            emails = sorted({
                cell_text(row.get("Author email")).strip().lower()
                for row in (sheet.rows if sheet else [])
                if cell_text(row.get("Author email")).strip()
            })
            for start in range(0, len(emails), 500):
                for account in core_models.Account.objects.annotate(
                    lowered_email=Lower("email"),
                ).filter(lowered_email__in=emails[start:start + 500]).order_by("pk"):
                    self.accounts_by_email.setdefault(account.lowered_email, account)
        if email not in self.accounts_by_email:
            # One the file didn't name, such as an author's current email.
            self.accounts_by_email[email] = core_models.Account.objects.filter(
                email__iexact=email,
            ).order_by("pk").first()
        return self.accounts_by_email[email]

    def matching_issues(self, volume, number, title=None):
        key = (volume, str(number), (title or "").strip().casefold())
        if key not in self.issue_cache:
            self.issue_cache[key] = matching_issues(self.journal, volume, number, title)
        return self.issue_cache[key]

    def _issue_type(self):
        from journal import models as journal_models

        return journal_models.IssueType.objects.filter(
            journal=self.journal, code="issue",
        ).first()

    def column(self, header):
        return self.columns[schema.normalise_header(header)]

    def has_author_values(self, row):
        return any(
            cell_text(row.get(column.header))
            for column in self.columns.values() if column.is_author
        )

    def article_values(self, row):
        """The article columns filled in on a row, other than Janeway ID."""
        return {
            column.header: cell_text(row.get(column.header))
            for column in self.columns.values()
            if not column.is_author and not column.read_only
            and column.header != "Janeway ID" and cell_text(row.get(column.header))
        }

    def collect_items(self, sheet):
        """Group the rows into articles. An article starts at a row with a
        new Janeway ID (layout.convert has given new articles theirs). The
        rows below it with the same Janeway ID, or none, hold its further
        authors."""
        from submission import models as submission_models

        items = []
        by_key = {}
        current = None

        for row in sheet.rows if sheet else []:
            text = cell_text(row.get("Janeway ID"))
            if current is not None and current.row.source != row.source:
                # A new spreadsheet: its first rows can't continue an
                # article from the one before.
                current = None
            if text == "" and current is not None:
                self.add_continuation(current, row)
                continue
            try:
                key = values.parse_key(row.get("Janeway ID"))
            except Invalid as error:
                current = ArticlePlan(
                    key=text or row.where[:1].upper() + row.where[1:], sequence=len(items),
                    row=row, key_problem=True,
                )
                items.append(current)
                current.add_problem(
                    str(error) if text else (
                        "This row has no Janeway ID and there's no article above "
                        "it. Give the article's ID, or an Article title for a new "
                        "article."
                    ),
                    column="Janeway ID",
                )
                continue
            if current is not None and key == current.key and not current.key_problem:
                self.add_continuation(current, row)
                continue
            if key in by_key:
                current = ArticlePlan(key=key, sequence=len(items), row=row, key_problem=True)
                items.append(current)
                current.add_problem(
                    "Janeway ID {} is also on {}. Keep all of an article's "
                    "rows together, one after another.".format(key, by_key[key].row.where),
                    column="Janeway ID",
                )
                continue
            current = ArticlePlan(key=key, sequence=len(items), row=row)
            items.append(current)
            by_key[key] = current
            if self.has_author_values(row):
                current.author_rows.append(row)

        ids = [item.key for item in items if isinstance(item.key, int) and not item.key_problem]
        queryset = submission_models.Article.objects.filter(
            journal=self.journal, pk__in=ids,
        ).select_related(
            "section", "license", "primary_issue__issue_type", "correspondence_author",
        ).prefetch_related(
            keyword_prefetch(), "identifier_set", "fieldanswer_set", authors_prefetch(),
            galleys_prefetch(),
        ).order_by("pk")
        if self.lock and ids:
            # Lock in a fixed order so two applies can't deadlock. "of" keeps
            # the lock off the joined rows, which Postgres refuses for
            # nullable joins.
            from django.db import connection

            if connection.features.has_select_for_update_of:
                queryset = queryset.select_for_update(of=("self",))
            else:
                queryset = queryset.select_for_update()
        articles = {article.pk: article for article in queryset}
        for item in items:
            if isinstance(item.key, int) and not item.key_problem:
                item.article = articles.get(item.key)
                if item.article is None:
                    item.key_problem = True
                    item.add_problem(
                        "There's no article with Janeway ID {} in {}. To add a new "
                        "article, leave Janeway ID blank.".format(
                            item.key, self.journal.code,
                        ),
                        column="Janeway ID",
                    )
        return items

    def add_continuation(self, item, row):
        """A row after an article's first: one of its further authors."""
        item.other_rows.append(row)
        first = item.row
        for header, value in self.article_values(row).items():
            if not same_text(value, cell_text(first.get(header))):
                item.add_problem(
                    "This row continues article {} from {}, so it can only "
                    "hold an author. Put {} on {}.".format(
                        item.key, first.where, header, first.where,
                    ),
                    row=row.number, column=header,
                )
        if self.has_author_values(row):
            item.author_rows.append(row)
        elif not item.key_problem:
            item.add_warning(
                "This row has nothing in the author columns, so it's ignored.",
                row=row.number,
            )


def read_cell(context, item, header, row=None):
    """Read a cell, recording a problem and returning None if it's invalid."""
    row = row if row is not None else item.row
    if row is None:
        return None
    column = context.columns.get(schema.normalise_header(header))
    if column is None:
        return None
    try:
        return values.read(column, row.get(header))
    except Invalid as error:
        item.add_problem(str(error), row=row.number, column=column.header)
        return None


def model_value(model, attr, value):
    """The value to store for a cleared field."""
    if value is CLEAR:
        return None if model._meta.get_field(attr).null else ""
    return value


def set_attr(attr, value):
    def op(ctx, article):
        setattr(article, attr, model_value(type(article), attr, value))

    return op


# Articles


def plan_article(context, item):
    from submission import models as submission_models

    article = item.article
    if item.is_new:
        plan_new_article(context, item)
    if item.row is not None:
        plan_text_fields(context, item, article)
        plan_choices(context, item, article)
        plan_keywords(context, item, article)
        plan_dates(context, item, article)
        plan_numbers(context, item, article)
        plan_issue(context, item, article)
        plan_doi(context, item, article)
        plan_custom_fields(context, item, article)
        plan_galleys(context, item, article)

    if item.author_rows or item.is_new:
        plan_authors(context, item, article)

    if (
        item.is_new
        and item.create_values.get("stage") == submission_models.STAGE_PUBLISHED
        and not item.create_values.get("date_published")
        # Already told if the date given couldn't be read.
        and not any(p.get("column") == "Date published" for p in item.problems)
    ):
        item.add_problem(
            "A published article needs a Date published.",
            column="Date published",
        )


def plan_new_article(context, item):
    from submission import models as submission_models

    title = read_cell(context, item, "Article title")
    if not title:
        item.add_problem("A new article needs an Article title.", column="Article title")

    section_text = read_cell(context, item, "Article section")
    section = None
    if section_text:
        section = match_section(context, item, section_text)
    elif len(context.sections) == 1:
        section = context.sections[0]
    else:
        item.add_problem(
            "A new article needs an Article section. This journal's sections are: "
            "{}.".format(", ".join(s.name for s in context.sections) or "none yet"),
            column="Article section",
        )

    stage_text = read_cell(context, item, "Stage")
    stage = submission_models.STAGE_UNASSIGNED
    if stage_text:
        stage = match_stage(item, stage_text) or stage

    item.create_values.update({"title": title, "section": section, "stage": stage})
    item.changes.append(Change(ARTICLE_GROUP, "Article section", "", section_shown(context, section)))
    item.changes.append(Change(ARTICLE_GROUP, "Stage", "", values.stage_label(stage)))


def match_section(context, item, text, current=None):
    """The section named, or, for a name the journal doesn't have, the
    lower-cased name of a section the import will create (as the old
    imports plugin did), with a warning on the article."""
    from submission import models as submission_models

    lowered = " ".join(text.split()).lower()
    options = [(section, [section.name]) for section in context.sections]
    if not any(" ".join(str(section.name or "").split()).lower() == lowered for section in context.sections):
        name = " ".join(text.split())
        if too_long(item, "Article section", name, text_limit(submission_models.Section, "name"),
                    model=submission_models.Section, attr="name"):
            return None
        context.plan.new_sections.setdefault(lowered, {"name": name})
        item.add_warning(
            "The section \"{}\" isn't in the journal, so applying will create "
            "it.".format(name),
            column="Article section",
        )
        return lowered
    try:
        return values.match_one(text, options, "Article section", "journal's sections", current)
    except Invalid as error:
        item.add_problem(str(error), column="Article section")


def section_shown(context, section):
    """A section as shown in the preview: a new one is marked as new."""
    if isinstance(section, str):
        return "{} (new section)".format(context.plan.new_sections[section]["name"])
    return display(section)


def match_stage(item, text, any_stage=False):
    choices = values.all_stage_choices() if any_stage else values.import_stage_choices()
    options = [(code, [label, code]) for code, label in choices]
    try:
        return values.match_choice(
            text, options, "Stage",
            "stages an article can have" if any_stage else "stages a new article can have",
        )
    except Invalid as error:
        item.add_problem(str(error), column="Stage")


TEXT_FIELDS = (
    # header, attribute
    ("Article title", "title"),
    ("Article abstract", "abstract"),
    ("Page numbers (custom)", "page_numbers"),
    ("Competing interests", "competing_interests"),
    ("Rights", "rights"),
    ("Journal title override", "publication_title"),
    ("ISSN override", "ISSN_override"),
)


def plan_text_fields(context, item, article):
    from submission import models as submission_models

    for header, attr in TEXT_FIELDS:
        value = read_cell(context, item, header)
        if value is None:
            continue
        old = getattr(article, attr, "") if article else ""
        new = "" if value is CLEAR else value
        if too_long(item, header, new, text_limit(submission_models.Article, attr),
                    model=submission_models.Article, attr=attr):
            continue
        if not same_stored(submission_models.Article, attr, old, new):
            item.add_change(header, old or "", new, set_attr(attr, value))


def plan_choices(context, item, article):
    # Section
    section_text = read_cell(context, item, "Article section")
    if section_text and article is not None:
        section = match_section(context, item, section_text, article.section)
        if section and section != article.section:
            def move(ctx, article, section=section):
                article.section = ctx.section(section)

            item.add_change("Article section", article.section, section_shown(context, section), move)

    # Stage: only for new articles; an existing article's stage is the
    # workflow's business.
    stage_text = read_cell(context, item, "Stage")
    if stage_text and article is not None and same_text(stage_text, values.stage_label(article.stage)):
        # As exported, even for a stage that isn't one today (a removed
        # workflow plugin's): unchanged.
        stage_text = None
    if stage_text and article is not None:
        stage = match_stage(item, stage_text, any_stage=True)
        if stage and stage != article.stage:
            item.add_problem(
                "The stage of an existing article can't be changed by import "
                "(it is {}). Move it through the workflow, or leave Stage "
                "blank.".format(values.stage_label(article.stage)),
                column="Stage",
            )

    # Language
    language_text = read_cell(context, item, "Language")
    if (
        language_text not in (None, CLEAR) and article is not None and article.language
        and same_text(language_text, values.language_label(article.language))
    ):
        # As exported, even for a code that isn't one of today's choices.
        language_text = None
    if language_text is not None:
        old = article.language if article else None
        if language_text is CLEAR:
            if old:
                item.add_change("Language", values.language_label(old), "", set_attr("language", CLEAR))
        else:
            try:
                code = values.match_language(language_text)
            except Invalid as error:
                item.add_problem(str(error), column="Language")
            else:
                if code != old:
                    item.add_change(
                        "Language", values.language_label(old), values.language_label(code),
                        set_attr("language", code),
                    )

    # Licence
    licence_text = read_cell(context, item, "Licence")
    if licence_text is not None:
        old = article.license if article else None
        if licence_text is CLEAR:
            if old:
                item.add_change("Licence", old.short_name, "", set_attr("license", None))
        else:
            options = [
                (licence, [licence.short_name, licence.name, licence.url])
                for licence in context.licences
            ]
            try:
                licence = values.match_one(licence_text, options, "Licence", "journal's licences", old)
            except Invalid as error:
                item.add_problem(str(error), column="Licence")
            else:
                if licence != old:
                    item.add_change(
                        "Licence", old.short_name if old else "", licence.short_name,
                        set_attr("license", licence),
                    )

    # Peer reviewed
    reviewed = read_cell(context, item, "Peer reviewed (Y/N)")
    if reviewed is not None:
        old = article.peer_reviewed if article else None
        if reviewed != old:
            item.add_change(
                "Peer reviewed", "" if old is None else old, reviewed,
                set_attr("peer_reviewed", reviewed),
            )


def keyword_prefetch():
    """Keywords in Janeway's display order (KeywordArticle.order). A plain
    prefetch of article.keywords loses that order."""
    from django.db.models import Prefetch
    from submission import models as submission_models

    return Prefetch(
        "keywordarticle_set",
        queryset=submission_models.KeywordArticle.objects.select_related("keyword").order_by("order", "pk"),
        to_attr="batch_keywords",
    )


def title_key(title):
    """A title as compared for "the same title": as stored, without tags or
    HTML codes, spaces collapsed, ignoring case. The file's "A & B" and the
    stored "A &amp; B" are the same title."""
    import html

    return " ".join(html.unescape(strip_tags(title or "")).split()).casefold()


def few(things, shown=5):
    """"a, b and c", or "a, b, c, d, e and 7 more" past `shown`."""
    things = [str(thing) for thing in things]
    if len(things) > shown:
        return "{} and {} more".format(", ".join(things[:shown]), len(things) - shown)
    if len(things) == 1:
        return things[0]
    return "{} and {}".format(", ".join(things[:-1]), things[-1])


MAX_KEYWORDS = 100
KEYWORD_MAX_LENGTH = 200


def keyword_words(article):
    links = getattr(article, "batch_keywords", None)
    if links is None:
        from submission import models as submission_models

        links = submission_models.KeywordArticle.objects.filter(
            article=article,
        ).select_related("keyword").order_by("order", "pk")
    return [link.keyword.word for link in links]


def plan_keywords(context, item, article):
    keywords = read_cell(context, item, "Keywords")
    if keywords is None:
        return
    new = [] if keywords is CLEAR else list(dict.fromkeys(keywords))
    if len(new) > MAX_KEYWORDS:
        item.add_problem(
            "This article has {} keywords, but can have at most {}. Check they're "
            "separated by commas, not one long list in the wrong column.".format(len(new), MAX_KEYWORDS),
            column="Keywords",
        )
        return
    too_long = [word for word in new if len(word) > KEYWORD_MAX_LENGTH]
    if too_long:
        item.add_problem(
            "A keyword can be at most {} characters. Check that keywords are "
            "separated by commas.".format(KEYWORD_MAX_LENGTH),
            column="Keywords",
        )
        return
    old = keyword_words(article) if article else []
    if new != old:

        def op(ctx, article, words=new):
            set_keywords(article, words)

        item.add_change("Keywords", old, new, op)


def set_keywords(article, words):
    """Replace the article's keywords with these, in this order."""
    from submission import models as submission_models

    submission_models.KeywordArticle.objects.filter(article=article).delete()
    linked = set()
    order = 0
    for word in words:
        keyword = submission_models.Keyword.objects.filter(word=word).first()
        if keyword is None:
            keyword = values.create_or_get(submission_models.Keyword, word=word)
        if keyword.pk in linked:
            # "history" and "History" are one keyword where the database
            # ignores case (MySQL's usual collation).
            continue
        linked.add(keyword.pk)
        order += 1
        submission_models.KeywordArticle.objects.create(
            article=article, keyword=keyword, order=order,
        )


def valid_custom_answer(item, header, custom, value):
    """Check an answer against the custom field's kind, as the submission
    form would. Returns the answer as it should be stored (a choice spelled
    as the field spells it, a date as YYYY-MM-DD), or None if it's wrong."""
    kind = getattr(custom, "kind", "text")
    if kind == "select":
        choices = [c.strip() for c in (custom.choices or "").split("|") if c.strip()]
        if choices and value.strip() not in choices:
            lowered = {c.lower(): c for c in choices}
            if value.strip().lower() not in lowered:
                item.add_problem(
                    "{} must be one of: {}.".format(header, ", ".join(choices)), column=header,
                )
                return None
            return lowered[value.strip().lower()]
        return value.strip() if choices else value
    elif kind == "email":
        try:
            values.parse_email(value)
            # Checked, but kept as written: the answer is the submitter's.
            return value.strip()
        except Invalid:
            item.add_problem("{} must be an email address.".format(header), column=header)
            return None
    elif kind == "date":
        try:
            return values.parse_date(value).date().isoformat()
        except Invalid as error:
            item.add_problem(str(error), column=header)
            return None
    elif kind == "check":
        ticked = CHECK_VALUES.get(value.strip().lower())
        if ticked is None:
            item.add_problem("{} must be Y or N.".format(header), column=header)
            return None
        # As Janeway's submission form stores it: "on", or blank. Any other
        # text, "N" included, would show as ticked.
        return CHECKED if ticked else ""
    return value


CHECKED = "on"
CHECK_VALUES = {
    "y": True, "yes": True, "true": True, "on": True, "1": True,
    "n": False, "no": False, "false": False, "off": False, "0": False,
}


def custom_answer_shown(custom, answer):
    """An answer as the export writes it: a checkbox as Y or N."""
    if getattr(custom, "kind", "") == "check":
        return "Y" if answer else "N"
    return answer or ""


DATE_FIELDS = (
    ("Date accepted", "date_accepted"),
    ("Date published", "date_published"),
)


def plan_dates(context, item, article):
    for header, attr in DATE_FIELDS:
        value = read_cell(context, item, header)
        if value is None:
            continue
        old = getattr(article, attr) if article else None
        if value is CLEAR:
            if (
                attr == "date_published" and article is not None
                and article.stage == "Published"
            ):
                item.add_problem(
                    "A published article needs a Date published, so it can't be "
                    "cleared.",
                    column=header,
                )
                continue
            if old:
                item.add_change(header, old, "", set_attr(attr, CLEAR))
            continue
        if attr == "date_published":
            item.create_values["date_published"] = value
        if not values.same_moment(value, old):
            item.add_change(header, old, value, set_attr(attr, value))


NUMBER_FIELDS = (
    ("First page", "first_page"),
    ("Last page", "last_page"),
    ("Total pages", "total_pages"),
    ("Article number", "article_number"),
)


def plan_numbers(context, item, article):
    for header, attr in NUMBER_FIELDS:
        value = read_cell(context, item, header)
        if value is None:
            continue
        old = getattr(article, attr) if article else None
        if value is CLEAR:
            if old is not None:
                item.add_change(header, old, "", set_attr(attr, CLEAR))
        elif value != old:
            item.add_change(header, old, value, set_attr(attr, value))


def same_issue_number(a, b):
    """Issue numbers match ignoring leading zeros, case and spaces: "01" is
    issue 1, and "Spring" is "spring"."""

    def normal(value):
        text = str(value or "").strip().casefold()
        return text.lstrip("0") or ("0" if text else "")

    return normal(a) == normal(b)


def describe_issue(volume, number):
    return "Volume {}, Issue {}".format(volume, number)


def is_regular_issue(issue):
    # issue_type can be empty (it's SET_NULL): such an issue isn't regular.
    return bool(issue) and issue.issue_type_id is not None and issue.issue_type.code == "issue"


def current_issue(article):
    """The article's issue: its primary issue, or else the first regular
    issue it's in (as Janeway's Article.issue, without that property's
    cache). Collections don't count."""
    primary = article.primary_issue if article.primary_issue_id else None
    if primary is not None and is_regular_issue(primary):
        return primary
    return article.issues.filter(issue_type__code="issue").order_by("date", "pk").first()


def matching_issues(journal, volume, number, title=None):
    """Regular issues (not collections) with this volume and number. Several
    can share a number; a title picks one of them."""
    from journal import models as journal_models

    issues = [
        issue for issue in journal_models.Issue.objects.filter(
            journal=journal, volume=volume, issue_type__code="issue",
        ).order_by("pk")
        if same_issue_number(issue.issue, number)
    ]
    if len(issues) > 1 and title:
        titled = [
            issue for issue in issues
            if (issue.issue_title or "").strip().casefold() == title.strip().casefold()
        ]
        if len(titled) == 1:
            issues = titled
    return issues


def plan_issue(context, item, article):
    from journal import models as journal_models

    volume = read_cell(context, item, "Volume number")
    number = read_cell(context, item, "Issue number")
    title = read_cell(context, item, "Issue title")
    date = read_cell(context, item, "Issue pub date")
    if volume is None and number is None and title is None and date is None:
        return  # Nothing about the issue: don't look it up.
    current = current_issue(article) if article else None
    current_shown = describe_issue(current.volume, current.issue) if current else ""

    if volume is CLEAR or number is CLEAR:
        if current:

            def remove(ctx, article, current=current):
                current.articles.remove(article)
                if is_regular_issue(article.primary_issue):
                    article.primary_issue.articles.remove(article)
                    article.primary_issue = None
                # A collection set as the primary issue stays, as do any
                # collections the article is in.

            item.add_change("Issue number", current_shown, "", remove)
        return

    if volume is None and number is None:
        if title or date:
            item.add_warning(
                "Issue title and Issue pub date are only used with a Volume number and "
                "Issue number, so they will be ignored.",
                column="Issue title" if title else "Issue pub date",
            )
        return
    if number is None and current is not None and current.volume == volume and not str(current.issue or "").strip():
        # An issue with no number exports its volume alone: that's no change.
        return
    if volume is None or number is None:
        if item.problems and any(
            p.get("column") in ("Volume number", "Issue number") for p in item.problems
        ):
            return  # Already told: the one given isn't a valid number.
        item.add_problem(
            "Give both a Volume number and an Issue number to put the article in an issue.",
            column="Volume number" if volume is None else "Issue number",
        )
        return

    number = str(number)
    for header, value, attr in (("Issue number", number, "issue"), ("Issue title", title, "issue_title")):
        if too_long(item, header, value if isinstance(value, str) else "",
                    text_limit(journal_models.Issue, attr)):
            return
    if current and current.volume == volume and same_issue_number(current.issue, number):
        # Already in an issue with this number. Some journals have several
        # issues with the same number, so this is checked before looking.
        title_differs = title and title is not CLEAR and not same_text(
            title.casefold(), (current.issue_title or "").casefold(),
        )
        date_differs = date and date is not CLEAR and not values.same_moment(date, current.date)
        other = None
        if title_differs:
            # The title may name another issue with this number: then the
            # article moves there.
            other = [
                issue for issue in context.matching_issues(volume, number, title)
                if issue != current
                and (issue.issue_title or "").strip().casefold() == title.strip().casefold()
            ]
            other = other[0] if len(other) == 1 else None
        if other is not None:
            pass
        elif title_differs or date_differs:
            item.add_warning(
                "{} already exists, so its {} isn't changed. Edit the issue in "
                "Janeway to change it.".format(
                    describe_issue(volume, number),
                    "Issue title and Issue pub date" if title_differs and date_differs
                    else "Issue title" if title_differs else "Issue pub date",
                ),
                column="Issue title" if title_differs else "Issue pub date",
            )
            return
        else:
            return

    issues = context.matching_issues(volume, number, None if title is CLEAR else title)
    if len(issues) > 1:
        item.add_problem(
            "This journal has {} issues numbered {}. Give the Issue title of the "
            "one you mean ({}), or put the article in the right issue in Janeway "
            "and leave Volume number and Issue number blank here.".format(
                len(issues), describe_issue(volume, number),
                "; ".join(issue.issue_title or "untitled" for issue in issues[:5]),
            ),
            column="Volume number",
        )
        return

    if issues:
        issue = issues[0]
        if (title and title is not CLEAR and title != issue.issue_title) or (
            date and date is not CLEAR and not values.same_moment(date, issue.date)
        ):
            item.add_warning(
                "{} already exists, so Issue title and Issue pub date are not "
                "changed. Edit the issue in Janeway to change them.".format(
                    describe_issue(volume, number),
                ),
                column="Issue title" if title else "Issue pub date",
            )
        if issue == current:
            return
        target = issue
        shown = describe_issue(volume, number)
    else:
        if context.issue_type is None:
            item.add_problem(
                "{} doesn't exist and can't be created, because this journal "
                "has no issue type with the code \"issue\".".format(
                    describe_issue(volume, number),
                ),
                column="Volume number",
            )
            return
        # "1" and "01", or "Spring" and "spring", are one new issue.
        key = (volume, (number.lstrip("0") or "0").casefold())
        spec = context.plan.new_issues.get(key)
        new_title = "" if title in (None, CLEAR) else title
        new_date = None if date in (None, CLEAR) else date
        if spec is None:
            spec = {"volume": volume, "number": number, "title": new_title, "date": new_date,
                    "row": item.row.number, "where": item.row.where}
            context.plan.new_issues[key] = spec
        elif (new_title and new_title != spec["title"]) or (
            new_date and spec["date"] and not values.same_moment(new_date, spec["date"])
        ):
            item.add_problem(
                "{} gives {} a different Issue title or Issue pub date. Use the "
                "same values, or leave them blank on all but one row.".format(
                    spec["where"][:1].upper() + spec["where"][1:], describe_issue(volume, number),
                ),
                column="Issue title",
            )
            return
        else:
            spec["title"] = spec["title"] or new_title
            spec["date"] = spec["date"] or new_date
        target = key
        shown = "{} (new issue)".format(describe_issue(volume, number))

    def move(ctx, article, target=target, current=current):
        issue = ctx.issue(target)
        for old in (current, article.primary_issue):
            # Collections the article is in are left alone.
            if old and old != issue and is_regular_issue(old):
                old.articles.remove(article)
        article.primary_issue = issue
        issue.articles.add(article)

    item.add_change("Issue number", current_shown, shown, move)


def current_doi(article):
    if article is None:
        return None
    from identifiers import models as id_models

    prefetched = getattr(article, "_prefetched_objects_cache", {}).get("identifier_set")
    if prefetched is not None:
        dois = sorted((i for i in prefetched if i.id_type == "doi"), key=lambda i: i.pk)
        return dois[0].identifier if dois else None
    identifier = (
        id_models.Identifier.objects.filter(article=article, id_type="doi").order_by("pk").first()
    )
    return identifier.identifier if identifier else None


def plan_doi(context, item, article):
    from identifiers import models as id_models

    value = read_cell(context, item, "DOI")
    if value is None:
        return
    old = current_doi(article)
    if value is CLEAR:
        if old:

            def remove(ctx, article):
                id_models.Identifier.objects.filter(article=article, id_type="doi").delete()

            every = [
                identifier.identifier for identifier in article.identifier_set.all()
                if identifier.id_type == "doi"
            ]
            # All of them go: say so when there's more than one.
            item.add_change("DOI", "; ".join(every) if len(every) > 1 else old, "", remove)
            item.doi_cleared = True
        return
    if old and value.strip() == old:
        # Unchanged, even if what's stored isn't a valid DOI.
        return
    try:
        doi = values.parse_doi(value)
    except Invalid as error:
        item.add_problem(str(error), column="DOI")
        return
    if too_long(item, "DOI", doi, text_limit(id_models.Identifier, "identifier")):
        return
    item.doi = doi
    if old and old.lower() == doi.lower():
        return

    other = (
        id_models.Identifier.objects.filter(id_type="doi", identifier__iexact=doi)
        .exclude(article=article)
        .select_related("article")
        .first()
    )
    if other and other.article_id:
        if other.article.journal_id == context.journal.pk:
            message = (
                "DOI {} already belongs to article {} (\"{}\"). If this row is "
                "that article, use Janeway ID {} instead.".format(
                    doi, other.article_id, strip_tags(other.article.title), other.article_id,
                )
                if item.is_new
                else "DOI {} already belongs to article {} (\"{}\").".format(
                    doi, other.article_id, strip_tags(other.article.title),
                )
            )
        else:
            message = "DOI {} already belongs to an article in another journal.".format(doi)
        # Not a problem yet: if that article is in this file and gets a
        # different DOI, the two are swapping. check_across_items decides.
        item.doi_conflict = (other.article_id, message)

    def op(ctx, article, doi=doi):
        identifier = id_models.Identifier.objects.filter(article=article, id_type="doi").first()
        if identifier:
            identifier.identifier = doi
            identifier.save()
        else:
            id_models.Identifier.objects.create(article=article, id_type="doi", identifier=doi)

    item.add_change("DOI", old or "", doi, op)


def plan_custom_fields(context, item, article):
    from submission import models as submission_models

    for column in context.columns.values():
        if column.custom_field is None:
            continue
        value = read_cell(context, item, column.header)
        if value is None:
            continue
        custom = column.custom_field
        answer = (
            next((a for a in article.fieldanswer_set.all() if a.field_id == custom.pk), None)
            if article else None
        )
        old = answer.answer if answer else ""
        new = "" if value is CLEAR else value
        if too_long(item, column.header, new, None, model=submission_models.FieldAnswer, attr="answer"):
            continue
        if getattr(custom, "kind", "") != "check" and new and same_stored(
            submission_models.FieldAnswer, "answer", old, new,
        ):
            # What's there already: not checked again, so an old answer that
            # the field's rules have since changed around isn't a problem.
            continue
        if new:
            new = valid_custom_answer(item, column.header, custom, new)
            if new is None:
                continue
        if getattr(custom, "kind", "") == "check":
            if bool(old) == bool(new):
                continue
            old_shown, new_shown = custom_answer_shown(custom, old), custom_answer_shown(custom, new)
        else:
            if same_stored(submission_models.FieldAnswer, "answer", old, new):
                continue
            old_shown, new_shown = old, new

        def op(ctx, article, custom=custom, new=new):
            if new == "":
                submission_models.FieldAnswer.objects.filter(field=custom, article=article).delete()
                return
            existing = list(submission_models.FieldAnswer.objects.filter(field=custom, article=article).order_by("pk"))
            if existing:
                # Two answers to one field can exist: keep the first.
                first, extra = existing[0], existing[1:]
                first.answer = new
                first.save()
                submission_models.FieldAnswer.objects.filter(pk__in=[a.pk for a in extra]).delete()
            else:
                submission_models.FieldAnswer.objects.create(field=custom, article=article, answer=new)

        item.add_change(column.header, old_shown, new_shown, op)


# Galleys


def is_utf8(workbook, member):
    """Whether a zip member is valid UTF-8, read in pieces."""
    import codecs

    decoder = codecs.getincrementaldecoder("utf-8")()
    try:
        for piece in workbook.member_chunks(member):
            decoder.decode(piece)
        decoder.decode(b"", final=True)
    except UnicodeDecodeError:
        return False
    return True


def member_digest(workbook, member):
    digest = hashlib.sha256()
    for piece in workbook.member_chunks(member):
        digest.update(piece)
    return digest.hexdigest()


def file_digest(file_obj):
    path = file_obj.self_article_path()
    if not path:
        return None
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for piece in iter(lambda: f.read(1024 * 1024), b""):
                digest.update(piece)
    except OSError:
        return None
    return digest.hexdigest()


def same_content(workbook, member, file_obj):
    """Whether a zip member and a stored file have the same bytes."""
    import os

    path = file_obj.self_article_path()
    if not path:
        return False
    try:
        size = os.path.getsize(path)
    except OSError:
        return False
    if size != workbook.member_size(member):
        return False
    return member_digest(workbook, member) == file_digest(file_obj)


# HTML galleys bigger than this are compared byte for byte only.
HTML_COMPARE_LIMIT = 20 * 1024 * 1024


def same_html_galley(workbook, member, file_obj):
    """Whether an HTML galley in the zip matches the stored one. Janeway
    strips each HTML galley's own CSS when saving it (as this import does),
    which rewrites the markup, so the stored file is compared with the
    member as it would be saved."""
    from production import logic as production_logic

    if same_content(workbook, member, file_obj):
        return True
    path = file_obj.self_article_path()
    if not path or workbook.member_size(member) > HTML_COMPARE_LIMIT:
        return False
    try:
        with open(path, encoding="utf-8") as f:
            stored = f.read()
        cleaned = production_logic.remove_css_from_html(workbook.open_member(member).decode("utf-8"))
    except (OSError, UnicodeDecodeError):
        return False
    return cleaned == stored


def find_member_or_problem(context, item, path, header):
    workbook = context.workbook
    if not workbook.is_zip:
        item.add_problem(
            "{} names a file, but the spreadsheet was uploaded on its own. "
            "Upload a zip containing the spreadsheet and its files.".format(header),
            column=header,
        )
        return None
    member = workbook.find_member(path, row=item.row)
    if member is None:
        item.add_problem("{} isn't in the zip.".format(path), column=header)
    return member


def galley_queryset():
    from core import models as core_models

    # The same order as the export, so "the PDF galley" is the same one in
    # both when an article has two.
    return core_models.Galley.objects.select_related("file").order_by("sequence", "pk")


def galleys_prefetch():
    from django.db.models import Prefetch

    return Prefetch("galley_set", queryset=galley_queryset(), to_attr="batch_galleys")


def plan_galleys(context, item, article):

    galleys = []
    if article is not None:
        galleys = getattr(article, "batch_galleys", None)
        if galleys is None:
            galleys = list(galley_queryset().filter(article=article))
    item.galley_types = {galley.type for galley in galleys}

    for header, (galley_type, label, extensions) in schema.GALLEY_TYPES.items():
        path = read_cell(context, item, header)
        if not path:
            continue
        if not path.lower().endswith(extensions):
            item.add_problem(
                "{} must be a {} file ({}), not {}.".format(
                    header, label, " or ".join(extensions), path,
                ),
                column=header,
            )
            continue
        member = find_member_or_problem(context, item, path, header)
        if member is None:
            continue
        if galley_type == "html" and not is_utf8(context.workbook, member):
            item.add_problem(
                "{} isn't saved as UTF-8. Save the HTML file as UTF-8 and zip it "
                "again.".format(path),
                column=header,
            )
            continue
        existing = [galley for galley in galleys if galley.type == galley_type]
        item.galley_types.add(galley_type)
        name = member.rsplit("/", 1)[-1]
        if existing:
            galley = existing[0]
            same = same_html_galley if galley_type == "html" else same_content
            if same(context.workbook, member, galley.file):
                continue
            if len(existing) > 1:
                # Only when something will be replaced.
                item.add_warning(
                    "The article has {} {} galleys. The first one ({}) will be "
                    "replaced.".format(len(existing), label, galley.label),
                    column=header,
                )

            def replace(ctx, article, galley_pk=galley.pk, member=member):
                ctx.replace_galley_file(article, galley_pk, member)

            item.add_change(
                "{} galley".format(label), galley.file.original_filename,
                "{} (replaces the file)".format(name), replace, group=FILES_GROUP,
            )
        else:

            def add(ctx, article, member=member, galley_type=galley_type, label=label):
                ctx.add_galley(article, member, galley_type, label)

            item.add_change(
                "{} galley".format(label), "", name, add, group=FILES_GROUP,
            )

    plan_galley_images(context, item, galleys)


def plan_galley_images(context, item, galleys):
    paths = read_cell(context, item, "Galley images")
    if not paths:
        return
    header = schema.GALLEY_IMAGES_COLUMN.header
    if not item.galley_types & {"xml", "html"}:
        item.add_problem(
            "Galley images are for XML and HTML galleys, and this article has "
            "neither. Add an XML galley or HTML galley in the same row.",
            column=header,
        )
        return
    if not context.workbook.is_zip:
        find_member_or_problem(context, item, paths[0], header)
        return

    members = []
    for path in paths:
        if path.endswith("/"):
            # Only the images in the folder: not the galley itself or other
            # files kept alongside.
            found = context.workbook.members_in_folder(path, schema.IMAGE_EXTENSIONS, row=item.row)
            if not found:
                item.add_problem(
                    "The folder {} isn't in the zip, or has no images in it.".format(path),
                    column=header,
                )
            members.extend(found)
        else:
            member = find_member_or_problem(context, item, path, header)
            if member and not member.lower().endswith(schema.IMAGE_EXTENSIONS):
                item.add_problem(
                    "{} isn't an image. Galley images must be {} files.".format(
                        path, ", ".join(ext.lstrip(".") for ext in schema.IMAGE_EXTENSIONS),
                    ),
                    column=header,
                )
            elif member:
                members.append(member)
    if not members:
        return
    by_name = {}
    for member in members:
        name = member.rsplit("/", 1)[-1].lower()
        if name in by_name and by_name[name] != member:
            item.add_problem(
                "Two images are called {}: {} and {}. Galley images are matched by "
                "name, so give them different names.".format(
                    member.rsplit("/", 1)[-1], by_name[name], member,
                ),
                column=header,
            )
            return
        by_name[name] = member
    members = list(dict.fromkeys(members))

    existing = {}
    for galley in galleys:
        if galley.type in ("xml", "html"):
            for image in galley.images.all():
                existing.setdefault(image.original_filename, image)

    added, replaced = [], []
    for member in members:
        name = member.rsplit("/", 1)[-1]
        image = existing.get(name)
        if image is None:
            added.append(name)
        elif not same_content(context.workbook, member, image):
            replaced.append(name)
    if not added and not replaced:
        return

    def op(ctx, article, members=members):
        ctx.set_galley_images(article, members)

    parts = []
    if added:
        parts.append("add {}".format(", ".join(added)))
    if replaced:
        parts.append("replace {}".format(", ".join(replaced)))
    item.add_change("Galley images", "", "; ".join(parts), op, group=FILES_GROUP)


# Authors

AUTHOR_TEXT_FIELDS = (
    # header, FrozenAuthor attribute
    ("Author salutation", "name_prefix"),
    ("Author given name", "first_name"),
    ("Author middle name", "middle_name"),
    ("Author surname", "last_name"),
    ("Author suffix", "name_suffix"),
    ("Author biography", "frozen_biography"),
)


@dataclass
class AuthorPlan:
    row: object
    author: object = None  # existing FrozenAuthor
    fields: dict = field(default_factory=dict)  # attribute -> new value
    affiliation: dict = field(default_factory=dict)  # institution/department/country
    clear_affiliation: bool = False
    corresponding: Optional[bool] = None
    account: object = None
    changes: list = field(default_factory=list)

    def name(self):
        given = self.fields.get("first_name", getattr(self.author, "first_name", ""))
        surname = self.fields.get("last_name", getattr(self.author, "last_name", ""))
        if self.fields.get("is_corporate", getattr(self.author, "is_corporate", False)):
            return self.affiliation.get("institution") or (
                self.author.institution if self.author else ""
            )
        return " ".join(part for part in (given, surname) if part) or "(no name)"


def authors_prefetch():
    """Authors in order, with their affiliations and organisations, so
    planning and exporting don't query once per author."""
    from django.db.models import Prefetch
    from core import models as core_models
    from submission import models as submission_models

    affiliations = core_models.ControlledAffiliation.objects.select_related(
        "organization__ror_display", "organization__custom_label",
    ).prefetch_related("organization__locations__country")
    return Prefetch(
        "frozenauthor_set",
        queryset=submission_models.FrozenAuthor.objects.select_related("author").order_by(
            "order", "pk",
        ).prefetch_related(Prefetch("controlledaffiliation_set", queryset=affiliations)),
        to_attr="batch_authors",
    )


def article_authors(article):
    authors = getattr(article, "batch_authors", None)
    if authors is None:
        authors = list(article.frozen_authors().order_by("order", "pk"))
    return authors


def primary_affiliation(author):
    """As FrozenAuthor.primary_affiliation(): the one flagged primary, or
    else the newest. Uses the prefetched affiliations when there are some."""
    cache = getattr(author, "_prefetched_objects_cache", {})
    if "controlledaffiliation_set" in cache:
        affiliations = list(cache["controlledaffiliation_set"])  # Meta: -is_primary, -pk
        return affiliations[0] if affiliations else None
    return author.primary_affiliation()


def organization_country(organization):
    """Organization.country, from prefetched locations when there are some."""
    if organization is None:
        return None
    cache = getattr(organization, "_prefetched_objects_cache", {})
    if "locations" in cache:
        locations = sorted(cache["locations"], key=lambda location: location.pk)
        return locations[0].country if locations else None
    return organization.country


def organization_name(organization):
    return str(organization.name or "") if organization else ""


# FrozenAuthor fields that fall back to the linked account when blank.
# Exports show the value Janeway shows, so checks compare against that too.
ACCOUNT_FALLBACK = {
    "frozen_email": "email",
    "frozen_orcid": "orcid",
    "frozen_biography": "biography",
}


def effective(author, attr):
    """What Janeway shows for an author field: the author's own value, or
    for email, ORCID and biography the linked account's when that's blank."""
    if author is None:
        return ""
    if attr in ACCOUNT_FALLBACK:
        return getattr(author, ACCOUNT_FALLBACK[attr]) or ""
    return getattr(author, attr, "") or ""


def from_account(author, attr):
    """True when the value shown comes from the linked account, so clearing
    the author's own copy wouldn't clear it."""
    return bool(
        author is not None and attr in ACCOUNT_FALLBACK
        and not getattr(author, attr) and effective(author, attr)
    )


def author_name(frozen_author):
    if frozen_author.is_corporate:
        return frozen_author.corporate_name or "(corporate author)"
    return frozen_author.full_name() or "(no name)"


def check_repeated_authors(item, plans):
    """A new author row for someone already listed on the article (by
    account or email) would add them twice. Only new rows are checked: two
    existing authors that share an email are left as they are, so exporting
    and importing unchanged still changes nothing."""
    seen = {}
    for author_plan in plans:
        account = author_plan.author.author if author_plan.author else author_plan.account
        email = author_plan.fields.get("frozen_email")
        if email is None and author_plan.author:
            email = effective(author_plan.author, "frozen_email")
        keys = [("account", account.pk)] if account else []
        if email:
            keys.append(("email", email.strip().lower()))
        earlier = next((seen[key] for key in keys if key in seen), None)
        if earlier is not None and (author_plan.author is None or earlier.author is None):
            later = author_plan if author_plan.author is None else earlier
            other = earlier if later is author_plan else author_plan
            item.add_problem(
                "{} is also on {}, so they'd be listed twice. Each author can "
                "only be listed once: give their details on one row.".format(
                    later.name(), other.row.where,
                ),
                later.row.number, "Author email",
            )
            continue
        for key in keys:
            seen.setdefault(key, author_plan)


def plan_authors(context, item, article):

    existing = article_authors(article) if article else []
    by_pk = {author.pk: author for author in existing}
    plans = []
    seen_ids = {}
    # Without Author IDs (a file from the old imports plugin, say), match the
    # rows to existing authors by email and then name, so they're updated
    # rather than removed and added again, which would lose their account
    # links, affiliations and CRediT roles.
    by_row = {}
    if existing and item.author_rows and not any(
        cell_text(row.get("Author ID")) for row in item.author_rows
    ):
        by_row = match_authors_without_ids(context, item, existing)

    for row in item.author_rows:
        author_plan = AuthorPlan(row=row)
        author_id = read_cell(context, item, "Author ID", row)
        if author_id is None and row.number in by_row:
            author_plan.author = by_row[row.number]
        elif author_id is not None:
            if author_id in seen_ids:
                item.add_problem(
                    "Author ID {} is also on {}. Each author can only be "
                    "listed once.".format(author_id, seen_ids[author_id]),
                    row.number, "Author ID",
                )
                continue
            seen_ids[author_id] = row.where
            author_plan.author = by_pk.get(author_id)
            if author_plan.author is None:
                item.add_problem(
                    "Author ID {} isn't an author of article {}. Leave Author ID "
                    "blank to add a new author.".format(author_id, item.key),
                    row.number, "Author ID",
                )
                continue
        plan_author_fields(context, item, author_plan)
        plans.append(author_plan)

    check_repeated_authors(item, plans)

    if not item.author_rows:
        if item.is_new:
            item.add_warning(
                "This new article has no authors. Fill in the author columns "
                "on its row, and add a row below for each further author.",
            )
        return

    corresponding = [plan for plan in plans if plan.corresponding]
    if len(corresponding) > 1:
        item.add_problem(
            "Only one author can be the corresponding author.",
            corresponding[1].row.number, "Author is primary (Y/N)",
        )
    current_corresponding = article.correspondence_author if article else None
    new_corresponding = current_corresponding
    cleared = False
    accounts_listed = None  # account pk: the author plans with it, built on first use
    for author_plan in plans:
        if author_plan.corresponding is True:
            account = author_plan.author.author if author_plan.author else None
            account = account or author_plan.account
            email = author_plan.fields.get(
                "frozen_email", author_plan.author.frozen_email if author_plan.author else "",
            )
            if account is None and email:
                account = context.account_for_email(email)
            if account is None:
                layout.corresponding_without_account(item, author_plan)
                continue
            if author_plan.author is not None and author_plan.author.author is None:
                # Linking the author entry to an account changes what it
                # shows (the account's email, ORCID and biography fill in
                # its blanks) and who can see the article: say so.
                author_plan.changes.append(("Account", "", account.email))
            if accounts_listed is None:
                accounts_listed = {}
                for other in plans:
                    for pk in {other.author.author_id if other.author else None,
                               other.account.pk if other.account else None} - {None}:
                        accounts_listed.setdefault(pk, []).append(other)
            linked = [other for other in accounts_listed.get(account.pk, []) if other is not author_plan]
            if linked:
                item.add_problem(
                    "The corresponding author's account ({}) is already linked to {} on {}. "
                    "List each person once.".format(
                        account.email, linked[0].name(), linked[0].row.where,
                    ),
                    author_plan.row.number, "Author is primary (Y/N)",
                )
                continue
            author_plan.account = account
            new_corresponding = account
        elif (
            author_plan.corresponding is False
            and author_plan.author
            and current_corresponding
            and author_plan.author.author == current_corresponding
        ):
            cleared = True
    if cleared and new_corresponding == current_corresponding:
        # N on the corresponding author clears it, unless another row (above
        # or below) makes someone else the corresponding author.
        new_corresponding = None

    listed_accounts = {
        plan.author.author for plan in plans if plan.author and plan.author.author
    } | {plan.account for plan in plans if plan.account}
    kept_ids = {plan.author.pk for plan in plans if plan.author}
    removed_accounts = {
        author.author for author in existing
        if author.pk not in kept_ids and author.author
    }
    if (
        new_corresponding is not None
        and new_corresponding == current_corresponding
        and new_corresponding in removed_accounts
        and new_corresponding not in listed_accounts
    ):
        # The corresponding author's author entry is being removed. (One who
        # was never linked to an author entry is left alone, or exporting
        # and importing unchanged would clear them.)
        new_corresponding = None

    for author_plan in plans:
        if author_plan.author is None:
            label = "New author: {}".format(author_plan.name())
            item.changes.append(Change(AUTHORS_GROUP, label, "", describe_new_author(author_plan)))
        for field_name, old, new in author_plan.changes:
            item.changes.append(
                Change(AUTHORS_GROUP, "{}: {}".format(author_name(author_plan.author), field_name),
                       display(old), display(new))
            )

    kept = {plan.author.pk for plan in plans if plan.author}
    removed = [author for author in existing if author.pk not in kept]
    for author in removed:
        item.changes.append(Change(AUTHORS_GROUP, "Remove author", author_name(author), ""))
    if removed and not seen_ids:
        item.add_warning(
            "{} existing author{} ({}) {} not in this file, so {} will be removed. "
            "The file has no Author IDs, so authors were matched by email or "
            "name. Export the article to get its Author IDs if that's not what "
            "you meant.".format(
                len(removed), "" if len(removed) == 1 else "s",
                ", ".join(author_name(author) for author in removed[:5]),
                "is" if len(removed) == 1 else "are",
                "it" if len(removed) == 1 else "they",
            ),
        )

    old_order = [author.pk for author in existing if author.pk in kept]
    new_order = [plan.author.pk for plan in plans if plan.author]
    # A new author placed ahead of an existing one also changes the order.
    last_kept = max(
        (index for index, plan in enumerate(plans) if plan.author), default=-1,
    )
    inserted = last_kept > 0 and any(plan.author is None for plan in plans[:last_kept])
    order_changed = old_order != new_order or inserted
    if order_changed:
        item.changes.append(Change(
            AUTHORS_GROUP, "Author order",
            ", ".join(author_name(author) for author in existing),
            ", ".join(
                author_name(plan.author) if plan.author else plan.name()
                for plan in plans
            ),
        ))
    if new_corresponding != current_corresponding:
        item.changes.append(Change(
            AUTHORS_GROUP, "Corresponding author",
            current_corresponding.full_name() if current_corresponding else "",
            new_corresponding.full_name() if new_corresponding else "",
        ))

    needs_op = (
        removed or order_changed or new_corresponding != current_corresponding
        or any(plan.author is None or plan.changes for plan in plans)
    )
    if needs_op and not item.problems:

        removed_pks = tuple(a.pk for a in removed)

        def op(ctx, article, plans=plans, removed=removed_pks,
               corresponding=new_corresponding,
               change_corresponding=new_corresponding != current_corresponding):
            ctx.apply_authors(article, plans, removed, corresponding, change_corresponding)

        item.ops.append(op)


def match_authors_without_ids(context, item, existing):
    """{row number: existing author} for author rows with no Author ID, by
    email and then by name. Only a match to exactly one author counts."""

    def name_key(given, surname):
        return (" ".join((given or "").split()).casefold(), " ".join((surname or "").split()).casefold())

    unmatched = list(existing)
    matches = {}
    for pass_ in ("email", "name"):
        for row in item.author_rows:
            if row.number in matches:
                continue
            if pass_ == "email":
                email = cell_text(row.get("Author email"))
                if not email.strip() or values.is_clear(email):
                    continue
                wanted = email.strip().casefold()
                found = [a for a in unmatched if effective(a, "frozen_email").casefold() == wanted]
            else:
                given = cell_text(row.get("Author given name"))
                surname = cell_text(row.get("Author surname"))
                if not (given.strip() or surname.strip()):
                    continue
                wanted = name_key(given, surname)
                found = [a for a in unmatched if name_key(a.first_name, a.last_name) == wanted]
            if len(found) == 1:
                matches[row.number] = found[0]
                unmatched.remove(found[0])
    return matches


def ror_organization(context, ror):
    """The Organization with this ROR ID in Janeway's ROR data, or None."""
    from core import models as core_models

    if ror not in context.ror_organizations:
        context.ror_organizations[ror] = core_models.Organization.objects.filter(
            ror_id=ror,
        ).first()
    return context.ror_organizations[ror]


def plan_ror_affiliation(context, item, author_plan, row, ror_text, primary,
                         institution, department, country_text, note):
    """An affiliation given by ROR ID: the organisation (and its country)
    come from Janeway's ROR data; Author institution and Author country are
    only checked against it."""
    try:
        ror = values.parse_ror(ror_text)
    except Invalid as error:
        item.add_problem(str(error), row.number, "Author ROR")
        return
    organization = ror_organization(context, ror)
    if organization is None:
        item.add_problem(
            "ROR {} isn't in Janeway's ROR data. Check the ID at "
            "https://ror.org/{}, or ask your Janeway administrator to update "
            "the ROR data (manage.py import_ror_data). To use the institution's "
            "name instead, leave Author ROR blank.".format(ror, ror),
            row.number, "Author ROR",
        )
        return
    name = organization_name(organization) or "ROR {}".format(ror)
    if organization.ror_status in ("inactive", "withdrawn"):
        item.add_warning(
            "ROR {} ({}) is marked {} in the ROR registry. Check it's the "
            "organisation you mean.".format(ror, name, organization.ror_status),
            row=row.number, column="Author ROR",
        )
    if isinstance(institution, str) and institution.strip() and not same_text(
        institution.casefold(), name.casefold(),
    ):
        item.add_warning(
            "Author institution says \"{}\", but ROR {} is \"{}\". The ROR "
            "is used.".format(institution, ror, name),
            row=row.number, column="Author institution",
        )
    country = organization_country(organization)
    if country_text is CLEAR:
        item.add_warning(
            "The country of ROR {} comes from its ROR record, so Author country "
            "[clear] is ignored.".format(ror),
            row=row.number, column="Author country",
        )
    elif country_text and country is not None:
        given = country_text.strip().casefold()
        if given not in (country.code.casefold(), country.name.casefold()):
            item.add_warning(
                "Author country is {}, but ROR {} is in {}. The ROR's country is "
                "used.".format(country_text, ror, country.name),
                row=row.number, column="Author country",
            )

    old_organization = primary.organization if primary else None
    old_department = primary.department if primary else ""
    changed = False
    if old_organization != organization:
        changed = True
        old_ror = getattr(old_organization, "ror_id", "") if old_organization else ""
        note(
            "Author ROR",
            "{} ({})".format(old_organization, old_ror) if old_ror else str(old_organization or ""),
            "{} ({})".format(name, ror),
        )
    new_department = old_department
    if department is not None:
        new_department = "" if department is CLEAR else department
        if not same_text(new_department, old_department):
            changed = True
            note("Author department", old_department, new_department)
    if changed or author_plan.author is None:
        author_plan.affiliation = {
            "organization": organization,
            "institution": name,
            "department": new_department,
            "country": country,
            "ror": ror,
        }


def cant_clear_account_value(item, row, header):
    item.add_warning(
        "{} comes from this author's Janeway account, so [clear] can't remove "
        "it here. Change it on the account instead.".format(header),
        row=row.number, column=header,
    )


def same_orcid(a, b):
    try:
        return values.parse_orcid(a) == values.parse_orcid(b)
    except Invalid:
        return False


def describe_new_author(author_plan):
    """Everything a new author will have, for the preview."""
    fields = author_plan.fields
    affiliation = author_plan.affiliation
    parts = []
    # The full name as it will be stored: the label shows given name and
    # surname only.
    full = " ".join(
        fields.get(attr) for attr in ("name_prefix", "first_name", "middle_name", "last_name", "name_suffix")
        if fields.get(attr)
    )
    if full and full != author_plan.name():
        parts.append(full)
    institution = affiliation.get("institution")
    if institution:
        place = [institution + (" (ROR {})".format(affiliation["ror"]) if affiliation.get("ror") else "")]
        if affiliation.get("department"):
            place.insert(0, affiliation["department"])
        if affiliation.get("country"):
            place.append(affiliation["country"].code)
        parts.append(", ".join(place))
    for attr, label in (("frozen_email", None), ("frozen_orcid", "ORCID")):
        if fields.get(attr):
            parts.append("{} {}".format(label, fields[attr]) if label else fields[attr])
    if fields.get("frozen_biography"):
        parts.append("with a biography")
    if fields.get("is_corporate"):
        parts.append("corporate author")
    if author_plan.account:
        parts.append("linked to their Janeway account")
    return "; ".join(parts)


def ror_organization_named(name):
    """The one ROR organisation with exactly this name or alias, as Janeway
    links an institution given without a ROR ID, or None."""
    from core import models as core_models

    for lookup in ("labels__value", "aliases__value"):
        found = list(
            core_models.Organization.objects.filter(**{lookup: name}).exclude(ror_id="").distinct()[:2]
        )
        if len(found) == 1:
            return found[0]
        if found:
            return None
    return None


def link_ror_by_name(item, author_plan, row, note):
    """A new institution named exactly as a ROR organisation is linked to
    it, with ROR's country. Show that, rather than a country that won't be
    used."""
    affiliation = author_plan.affiliation
    organization = ror_organization_named(affiliation["institution"])
    if organization is None:
        return
    ror_country = organization_country(organization)
    if affiliation.get("country") and affiliation["country"] != ror_country:
        item.add_warning(
            "{} is in Janeway's ROR data, so the author is linked to it and its country "
            "({}) is used, not {}.".format(
                affiliation["institution"],
                ror_country.name if ror_country else "none", affiliation["country"].code,
            ),
            row=row.number, column="Author country",
        )
    affiliation.update(organization=organization, ror=organization.ror_id, country=ror_country)
    note("Author ROR", "", organization.ror_id)


def plan_author_fields(context, item, author_plan):
    from core import models as core_models

    row = author_plan.row
    current = author_plan.author

    def note(field_name, old, new):
        if current is not None:
            label = field_name[len("Author "):] if field_name.startswith("Author ") else field_name
            author_plan.changes.append((label[:1].upper() + label[1:], old, new))

    from submission import models as submission_models

    for header, attr in AUTHOR_TEXT_FIELDS:
        value = read_cell(context, item, header, row)
        if value is None:
            continue
        new = "" if value is CLEAR else value
        if too_long(item, header, new, text_limit(submission_models.FrozenAuthor, attr), row=row.number,
                    model=submission_models.FrozenAuthor, attr=attr):
            continue
        old = effective(current, attr)
        if value is CLEAR and from_account(current, attr):
            cant_clear_account_value(item, row, header)
            continue
        if not same_stored(submission_models.FrozenAuthor, attr, old, new):
            author_plan.fields[attr] = new
            note(header, old or "", new)

    email = read_cell(context, item, "Author email", row)
    if current is not None and email is not None and email is not CLEAR and (
        email.strip().lower() == effective(current, "frozen_email").lower()
    ):
        email = None  # Unchanged, even if what's stored isn't valid.
    if email is CLEAR and from_account(current, "frozen_email"):
        cant_clear_account_value(item, row, "Author email")
        email = None
    if email is not None:
        if email is CLEAR:
            new = ""
        else:
            try:
                new = values.parse_email(email)
            except Invalid as error:
                layout.invalid_email(item, row, error)
                new = None
            if new and too_long(
                item, "Author email", new,
                text_limit(submission_models.FrozenAuthor, "frozen_email"), row=row.number,
            ):
                new = None
        if new is not None:
            old = effective(current, "frozen_email")
            if old.lower() != new:
                author_plan.fields["frozen_email"] = new
                note("Author email", old, new)

    orcid = read_cell(context, item, "Author ORCID", row)
    if current is not None and orcid is not None and orcid is not CLEAR and (
        orcid.strip() == effective(current, "frozen_orcid")
    ):
        orcid = None  # Unchanged, even if what's stored isn't valid.
    if orcid is CLEAR and from_account(current, "frozen_orcid"):
        cant_clear_account_value(item, row, "Author ORCID")
        orcid = None
    if orcid is not None:
        if orcid is CLEAR:
            new = ""
        else:
            try:
                new = values.parse_orcid(orcid)
            except Invalid as error:
                item.add_problem(str(error), row.number, "Author ORCID")
                new = None
        if new is not None:
            old = effective(current, "frozen_orcid")
            if old != new and not same_orcid(old, new):
                author_plan.fields["frozen_orcid"] = new
                note("Author ORCID", old, new)

    corporate = read_cell(context, item, "Author is corporate (Y/N)", row)
    if corporate is not None:
        old = current.is_corporate if current else False
        if corporate != old:
            author_plan.fields["is_corporate"] = corporate
            note("Corporate", old, corporate)

    author_plan.corresponding = read_cell(context, item, "Author is primary (Y/N)", row)

    # Affiliation
    primary = primary_affiliation(current) if current else None
    old_organization = primary.organization if primary else None
    old_institution = organization_name(old_organization)
    old_department = primary.department if primary else ""
    old_country = organization_country(old_organization)
    institution = read_cell(context, item, "Author institution", row)
    department = read_cell(context, item, "Author department", row)
    country_text = read_cell(context, item, "Author country", row)
    if isinstance(institution, str) and too_long(item, "Author institution", institution, 1000, row=row.number):
        institution = None
    if isinstance(department, str) and too_long(
        item, "Author department", department,
        text_limit(core_models.ControlledAffiliation, "department"), row=row.number,
    ):
        department = None

    ror_text = read_cell(context, item, "Author ROR", row)
    if ror_text:
        if institution is CLEAR:
            item.add_problem(
                "Author institution is [clear] but an Author ROR is given. Leave "
                "out the ROR to remove the affiliation.",
                row.number, "Author ROR",
            )
            return
        plan_ror_affiliation(
            context, item, author_plan, row, ror_text, primary,
            institution, department, country_text, note,
        )
    elif institution is CLEAR:
        if primary:
            author_plan.clear_affiliation = True
            others = [
                organization_name(affiliation.organization)
                for affiliation in current.controlledaffiliation_set.all() if affiliation.pk != primary.pk
            ] if current is not None else []
            shown = "; ".join([old_institution] + [name for name in others if name])
            note("Author institution", shown, "")
    else:
        country = None
        if country_text is CLEAR:
            country = CLEAR
        elif country_text:
            try:
                if context.countries is None:
                    context.countries = values.country_lookup()
                country = values.match_country(country_text, context.countries)
            except Invalid as error:
                item.add_problem(str(error), row.number, "Author country")
        changed = False
        new_institution = old_institution
        if institution and not same_text(institution, old_institution):
            new_institution = institution
            changed = True
            note("Author institution", old_institution, institution)
        # The same organisation is kept when the institution doesn't change,
        # so a ROR-linked author stays linked. Its country comes from ROR.
        keeps_ror = (
            new_institution == old_institution and old_organization is not None
            and bool(old_organization.ror_id)
        )
        if keeps_ror and country is not None and (
            country is CLEAR or country != old_country
        ):
            item.add_warning(
                "{}'s country comes from its ROR record ({}), so Author country "
                "isn't changed.".format(
                    old_institution, old_country.name if old_country else "none",
                ),
                row=row.number, column="Author country",
            )
            country = None
        new_department = old_department
        if department is not None:
            new_department = "" if department is CLEAR else department
            if not same_text(new_department, old_department):
                changed = True
                note("Author department", old_department, new_department)
        new_country = old_country
        if country is CLEAR:
            new_country = None
        elif country is not None:
            new_country = country
        if new_country != old_country:
            changed = True
            note("Author country", old_country.code if old_country else "",
                 new_country.code if new_country else "")
        if changed:
            if not new_institution:
                item.add_problem(
                    "Give an Author institution for this author's department or country.",
                    row.number, "Author institution",
                )
            author_plan.affiliation = {
                "institution": new_institution,
                "department": new_department,
                "country": new_country,
                "country_changed": new_country != old_country,
                "keep_organization": (
                    old_organization.pk
                    if old_organization is not None and new_institution == old_institution
                    else None
                ),
            }
            if new_institution and author_plan.affiliation["keep_organization"] is None:
                link_ror_by_name(item, author_plan, row, note)

    touches_name = (
        any(attr in author_plan.fields for attr in ("first_name", "last_name", "is_corporate"))
        or author_plan.affiliation or author_plan.clear_affiliation
    )
    if current is not None and touches_name:
        # An existing author must still have a name once the changes are
        # made. Only checked when this file changes it: an author already
        # without one (older data) doesn't stop an unchanged file.
        is_corporate = author_plan.fields.get("is_corporate", current.is_corporate)
        names = [
            author_plan.fields.get(attr, getattr(current, attr, "") or "")
            for attr in ("first_name", "last_name")
        ]
        has_institution = (
            bool(author_plan.affiliation.get("institution"))
            if (author_plan.affiliation or author_plan.clear_affiliation)
            else bool(old_institution)
        )
        if is_corporate and not has_institution:
            item.add_problem(
                "A corporate author needs an Author institution, which is its name.",
                row.number, "Author institution",
            )
        elif not is_corporate and not any(names):
            item.add_problem(
                "This author would have no name. Keep an Author surname or Author "
                "given name.",
                row.number, "Author surname",
            )

    if current is None:
        is_corporate = author_plan.fields.get("is_corporate", False)
        if is_corporate and not author_plan.affiliation.get("institution"):
            item.add_problem(
                "A corporate author needs an Author institution, which is its name.",
                row.number, "Author institution",
            )
        elif not is_corporate and not (
            author_plan.fields.get("last_name") or author_plan.fields.get("first_name")
        ):
            item.add_problem(
                "A new author needs an Author surname or Author given name (or "
                "Author is corporate Y and an Author institution).",
                row.number, "Author surname",
            )
        email = author_plan.fields.get("frozen_email")
        if email:
            author_plan.account = context.account_for_email(email)


# Checks across the whole file


def check_across_items(context, items):
    from submission import models as submission_models

    by_article = {item.article.pk: item for item in items if item.article is not None}
    for item in items:
        conflict = getattr(item, "doi_conflict", None)
        if not conflict:
            continue
        other_id, message = conflict
        other = by_article.get(other_id)
        # The other article is in this file and is giving the DOI up: it
        # gets a different one, or [clear].
        moving_away = other is not None and not other.problems and (
            getattr(other, "doi_cleared", False)
            or (getattr(other, "doi", None) and other.doi.lower() != item.doi.lower())
        )
        if not moving_away:
            item.add_problem(message, column="DOI")

    dois = {}
    for item in items:
        doi = getattr(item, "doi", None)
        if not doi:
            continue
        other = dois.get(doi.lower())
        if other:
            item.add_problem(
                "DOI {} is also given on {}. Each article needs its own "
                "DOI.".format(doi, other.row.where),
                column="DOI",
            )
        else:
            dois[doi.lower()] = item

    new_titles = {}
    for item in items:
        if item.is_new and item.create_values.get("title"):
            title = title_key(as_stored(submission_models.Article, "title", item.create_values["title"]))
            new_titles.setdefault(title, []).append(item)
    # One warning per article, naming a few of the others, so a file with
    # hundreds of "Book Review"s doesn't give each hundreds of warnings.
    for same in new_titles.values():
        if len(same) < 2:
            continue
        # The first six are enough to name five others for each, so the
        # message costs the same however many there are.
        named = ["{} on {}".format(other.key, other.row.where) for other in same[:6]]
        count = len(same) - 1
        for index, item in enumerate(same):
            others = [name for position, name in enumerate(named) if position != index][:5]
            if count > len(others):
                listed = "{} and {} more".format(", ".join(others), count - len(others))
            else:
                listed = few(others)
            item.add_warning(
                "{} {} new {} with the same title. Check they're not the same "
                "article.".format(
                    listed,
                    "is a" if count == 1 else "are",
                    "article" if count == 1 else "articles",
                ),
                column="Article title",
            )
    if new_titles:
        matches = (
            submission_models.Article.objects.filter(journal=context.journal)
            .exclude(stage=submission_models.STAGE_UNSUBMITTED)
            .values_list("pk", "title")
        )
        existing_by_title = {}
        for pk, title in matches:
            key = title_key(title)
            if key in new_titles:
                existing_by_title.setdefault(key, []).append(pk)
        for key, pks in existing_by_title.items():
            for item in new_titles[key]:
                if len(pks) == 1:
                    message = (
                        "Article {0} already has this title. If this row is meant to "
                        "update it, write {0} in its Janeway ID.".format(pks[0])
                    )
                else:
                    message = (
                        "Articles {} already have this title. If this row is meant to "
                        "update one of them, write its ID in the Janeway ID.".format(few(pks))
                    )
                item.add_warning(message, column="Article title")
                # In the fingerprint: if this appears only when applying (the
                # same file was applied by another job meanwhile), the
                # import stops and shows it, rather than adding a copy.
                item.same_title_as.extend(pks)

