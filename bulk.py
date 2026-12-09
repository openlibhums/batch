"""Batch changes: one change made to many articles at once.

An editor filters the journal's articles, ticks some or all of them and
picks a change: a new section, licence, issue, keywords and so on. That
becomes a job, which the runner carries out in the background in one
transaction: if anything fails, no article is changed. The job records what
it did to each article as a JobItem, old value and new, so its page shows
every change.

An article the change can't be made to (a publication date for one that
isn't published, say) is skipped and listed with the reason; the others are
still changed.

Each kind of change is an Action in ACTIONS. To add one, subclass Action,
give it a key, a label and the form fields it needs, and say how it changes
an article. Adapted from the Repository plugin's batch changes.
"""

import re

from django import forms
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from plugins.batch import planner, values

# Articles are read and locked in groups of this size, which keeps each
# query's list of IDs within every database's limits.
CHUNK = 500

# The most articles one batch change can touch. Their IDs are kept in the
# session and the job's options.
MAX_ARTICLES = 20000

SKIPPED_LABEL = "Skipped"
MISSING_PROBLEM = "This article is no longer in the journal, so it wasn't changed."


class ActionUnavailable(Exception):
    """The change can't be made any more, e.g. its section was deleted.
    The message is shown to the editor."""


class Skip(Exception):
    """This article can't have the change. The message says why."""


# Choosing articles


def journal_articles(journal):
    """The articles a batch change can touch: the journal's, apart from
    those never submitted, which are drafts in someone's account."""
    from submission import models as submission_models

    return submission_models.Article.objects.filter(journal=journal).exclude(
        stage=submission_models.STAGE_UNSUBMITTED,
    )


def select_articles(journal, filters):
    """The articles matching the filters chosen on the selection page (a
    BulkFilterForm's cleaned_data)."""
    articles = journal_articles(journal)
    text = (filters.get("q") or "").strip()
    if text:
        articles = articles.filter(title__icontains=text)
    author = (filters.get("author") or "").strip()
    if author:
        articles = articles.filter(
            Q(owner__in=matching_accounts(author))
            | Q(pk__in=matching_authors(author).values("article_id"))
        )
    keyword = (filters.get("keyword") or "").strip()
    if keyword:
        articles = articles.filter(keywords__word__iexact=keyword)
    if filters.get("id_list"):
        articles = articles.filter(pk__in=filters["id_list"])
    if filters.get("stage"):
        articles = articles.filter(stage=filters["stage"])
    if filters.get("section"):
        articles = articles.filter(section=filters["section"])
    if filters.get("issue"):
        articles = articles.filter(Q(issues=filters["issue"]) | Q(primary_issue=filters["issue"]))
    return articles.distinct().order_by("pk")


ORCID_IN_TEXT = re.compile(r"\d{4}-\d{4}-\d{4}-\d{3}[\dXx]")


def matching_authors(text):
    """Article authors matching an author search: an ORCID or email
    exactly, or else every word of it in their names or email."""
    from submission import models as submission_models

    authors = submission_models.FrozenAuthor.objects.filter(article__isnull=False)
    orcid = ORCID_IN_TEXT.search(text)
    if orcid:
        orcid = orcid.group(0).upper()
        return authors.filter(
            Q(frozen_orcid__iexact=orcid) | Q(frozen_orcid__iendswith="/" + orcid)
            | Q(author__in=matching_accounts(text))
        )
    if "@" in text and " " not in text:
        return authors.filter(Q(frozen_email__iexact=text) | Q(author__email__iexact=text))
    for word in text.split():
        authors = authors.filter(
            Q(first_name__icontains=word) | Q(middle_name__icontains=word)
            | Q(last_name__icontains=word) | Q(frozen_email__icontains=word)
            | Q(author__email__icontains=word)
        )
    return authors


def matching_accounts(text):
    from core import models as core_models

    accounts = core_models.Account.objects.all()
    orcid = ORCID_IN_TEXT.search(text)
    if orcid:
        orcid = orcid.group(0).upper()
        return accounts.filter(Q(orcid__iexact=orcid) | Q(orcid__iendswith="/" + orcid))
    if "@" in text and " " not in text:
        return accounts.filter(email__iexact=text)
    for word in text.split():
        accounts = accounts.filter(
            Q(first_name__icontains=word) | Q(middle_name__icontains=word)
            | Q(last_name__icontains=word) | Q(email__icontains=word)
        )
    return accounts


def chosen_ids(journal, ids):
    """The IDs, in order, of those of `ids` that a batch change can touch.
    Anything else (another journal's article, a draft) is dropped."""
    ids = list(ids)
    found = set()
    for start in range(0, len(ids), CHUNK):
        found.update(
            journal_articles(journal).filter(pk__in=ids[start:start + CHUNK]).values_list("pk", flat=True)
        )
    return sorted(found)


def in_chunks(journal, ids):
    for start in range(0, len(ids), CHUNK):
        yield journal_articles(journal).filter(pk__in=ids[start:start + CHUNK])


def count_in(journal, ids, narrow):
    """How many of the chosen articles `narrow(queryset)` keeps."""
    return sum(narrow(chunk).count() for chunk in in_chunks(journal, ids))


def plural(count, singular, plural_form=None):
    return "{} {}".format(count, singular if count == 1 else (plural_form or singular + "s"))


def already_note(count, what):
    if not count:
        return []
    return ["{} already {} {} and will be left as {}.".format(
        plural(count, "article"), "has" if count == 1 else "have", what,
        "it is" if count == 1 else "they are",
    )]


def journal_issues(journal):
    from django.db.models.functions import Length
    from journal import models as journal_models

    return journal_models.Issue.objects.filter(journal=journal, issue_type__code="issue").order_by(
        "-volume", Length("issue").desc(), "-issue", "-date",
    )


# Actions


class Action:
    key = ""
    label = ""
    log_type = "Batch change"

    def fields(self, journal):
        """Form fields the change needs, by name. Names must be unique
        across actions: they share one form."""
        return {}

    def options(self, journal, cleaned):
        """The job options (JSON) for the change chosen in the form. Raise
        forms.ValidationError({field: message}) if it's incomplete."""
        return {}

    def prepare(self, journal, options):
        """Whatever change() needs, worked out once when the job runs.
        Raise ActionUnavailable if the change can't be made any more."""
        return None

    def describe(self, journal, options):
        """The change in a few words, e.g. "Move to the section Reviews"."""
        return self.label

    def notes(self, journal, ids, prepared):
        """Sentences for the confirmation page about what will happen."""
        return []

    def change(self, article, prepared):
        """Change the article. Returns ([(field, old, new)], [model fields
        to save]): both empty if it already matches. Changes to other rows
        are saved here. Raise Skip if the article can't have the change."""
        raise NotImplementedError


class SectionAction(Action):
    key = "section"
    label = "Move to another section"

    def fields(self, journal):
        return {"section_choice": forms.ModelChoiceField(
            label="Section", queryset=values.journal_sections(journal), required=False,
            empty_label="Choose a section",
        )}

    def options(self, journal, cleaned):
        section = cleaned.get("section_choice")
        if section is None:
            raise forms.ValidationError({"section_choice": "Choose the section."})
        return {"section": section.pk, "section_name": section.name}

    def prepare(self, journal, options):
        section = values.journal_sections(journal).filter(pk=options.get("section")).first()
        if section is None:
            raise ActionUnavailable(
                "The section {} has been deleted, so no article was changed.".format(options.get("section_name") or "")
            )
        return section

    def describe(self, journal, options):
        return "Move to the section {}".format(options.get("section_name") or "")

    def notes(self, journal, ids, section):
        return already_note(count_in(journal, ids, lambda qs: qs.filter(section=section)), "this section")

    def change(self, article, section):
        if article.section_id == section.pk:
            return [], []
        old = article.section.name if article.section else ""
        article.section = section
        return [("Section", old, section.name)], ["section"]


class LicenceAction(Action):
    key = "licence"
    label = "Change the licence"

    def fields(self, journal):
        return {"licence": forms.ModelChoiceField(
            label="Licence", queryset=values.journal_licences(journal), required=False,
            empty_label="Choose a licence",
        )}

    def options(self, journal, cleaned):
        licence = cleaned.get("licence")
        if licence is None:
            raise forms.ValidationError({"licence": "Choose the licence."})
        return {"licence": licence.pk, "licence_name": licence.short_name}

    def prepare(self, journal, options):
        licence = values.journal_licences(journal).filter(pk=options.get("licence")).first()
        if licence is None:
            raise ActionUnavailable(
                "The licence {} is no longer one of the journal's, so no article was "
                "changed.".format(options.get("licence_name") or "")
            )
        return licence

    def describe(self, journal, options):
        return "Change the licence to {}".format(options.get("licence_name") or "")

    def notes(self, journal, ids, licence):
        return already_note(count_in(journal, ids, lambda qs: qs.filter(license=licence)), "this licence")

    def change(self, article, licence):
        if article.license_id == licence.pk:
            return [], []
        old = article.license.short_name if article.license else ""
        article.license = licence
        return [("Licence", old, licence.short_name)], ["license"]


MOVE = "move"
LEAVE = "leave"


class IssueAction(Action):
    key = "issue"
    label = "Move to an issue, or take out of one"

    def fields(self, journal):
        return {
            "issue_change": forms.ChoiceField(
                label="Change", required=False, initial=MOVE, widget=forms.RadioSelect,
                choices=((MOVE, "Move to this issue"), (LEAVE, "Take out of this issue")),
            ),
            "issue_choice": forms.ModelChoiceField(
                label="Issue", queryset=journal_issues(journal), required=False, empty_label="Choose an issue",
                help_text="Moving an article takes it out of its other issues. Collections it's in are left alone.",
            ),
        }

    def options(self, journal, cleaned):
        issue = cleaned.get("issue_choice")
        if issue is None:
            raise forms.ValidationError({"issue_choice": "Choose the issue."})
        return {
            "change": cleaned.get("issue_change") or MOVE,
            "issue": issue.pk,
            "issue_name": planner.describe_issue(issue.volume, issue.issue),
        }

    def prepare(self, journal, options):
        issue = journal_issues(journal).filter(pk=options.get("issue")).first()
        if issue is None:
            raise ActionUnavailable(
                "The issue {} has been deleted, so no article was changed.".format(options.get("issue_name") or "")
            )
        return {"issue": issue, "move": options.get("change") != LEAVE}

    def describe(self, journal, options):
        if options.get("change") == LEAVE:
            return "Take out of {}".format(options.get("issue_name"))
        return "Move to {}".format(options.get("issue_name"))

    def notes(self, journal, ids, prepared):
        issue = prepared["issue"]
        inside = count_in(journal, ids, lambda qs: qs.filter(Q(issues=issue) | Q(primary_issue=issue)).distinct())
        if prepared["move"]:
            return already_note(inside, "this issue")
        outside = len(ids) - inside
        if not outside:
            return []
        return ["{} {} in this issue and will be left as {}.".format(
            plural(outside, "article"), "isn't" if outside == 1 else "aren't", "it is" if outside == 1 else "they are",
        )]

    def change(self, article, prepared):
        issue = prepared["issue"]
        current = planner.current_issue(article)
        old = planner.describe_issue(current.volume, current.issue) if current else ""
        if prepared["move"]:
            if current == issue and article.primary_issue_id == issue.pk:
                return [], []
            for other in article.issues.filter(issue_type__code="issue").exclude(pk=issue.pk):
                other.articles.remove(article)
            issue.articles.add(article)
            article.primary_issue = issue
            return [("Issue", old, planner.describe_issue(issue.volume, issue.issue))], ["primary_issue"]
        in_issue = article.issues.filter(pk=issue.pk).exists() or article.primary_issue_id == issue.pk
        if not in_issue:
            return [], []
        issue.articles.remove(article)
        fields = []
        if article.primary_issue_id == issue.pk:
            article.primary_issue = None
            fields = ["primary_issue"]
        now = planner.current_issue(article)
        return [("Issue", old, planner.describe_issue(now.volume, now.issue) if now else "")], fields


ADD = "add"
PREPEND = "prepend"
REMOVE = "remove"
CLEAR = "clear"
KEYWORD_CHANGES = (
    (ADD, "Add after the article's own"),
    (PREPEND, "Add before the article's own"),
    (REMOVE, "Remove these"),
    (CLEAR, "Remove all keywords"),
)


class KeywordAction(Action):
    key = "keywords"
    label = "Add or remove keywords"

    def fields(self, journal):
        return {
            "keyword_change": forms.ChoiceField(
                label="Change", choices=KEYWORD_CHANGES, initial=ADD, required=False, widget=forms.RadioSelect,
            ),
            "keyword_words": forms.CharField(
                label="Keywords", required=False, max_length=2000,
                help_text="Separated by commas. Matching ignores capitals. Not needed to remove all keywords.",
            ),
        }

    def options(self, journal, cleaned):
        change = cleaned.get("keyword_change") or ADD
        if change == CLEAR:
            return {"change": CLEAR, "words": []}
        words = list(dict.fromkeys(values.split_keywords(cleaned.get("keyword_words") or "")))
        if not words:
            raise forms.ValidationError({"keyword_words": "Give at least one keyword."})
        if any(len(word) > planner.KEYWORD_MAX_LENGTH for word in words):
            raise forms.ValidationError({
                "keyword_words": "A keyword can be at most {} characters. Separate keywords with "
                "commas.".format(planner.KEYWORD_MAX_LENGTH),
            })
        return {"change": change, "words": words}

    def prepare(self, journal, options):
        change = options.get("change") or ADD
        if change not in dict(KEYWORD_CHANGES):
            raise ActionUnavailable("This kind of keyword change is no longer available.")
        return {"words": list(options.get("words") or []), "change": change}

    def describe(self, journal, options):
        words = values.join_keywords(options.get("words") or [])
        return {
            ADD: "Add the keywords {}",
            PREPEND: "Add the keywords {} first",
            REMOVE: "Remove the keywords {}",
            CLEAR: "Remove all keywords",
        }.get(options.get("change") or ADD, "{}").format(words)

    def notes(self, journal, ids, prepared):
        if prepared["change"] == CLEAR:
            return ["Every keyword is removed from each article. The job's page keeps what they were."]
        if prepared["change"] == REMOVE:
            return ["Articles that have none of these keywords are left as they are."]
        return ["Keywords an article already has stay where they are, and aren't added twice."]

    def change(self, article, prepared):
        old = planner.keyword_words(article)
        change = prepared["change"]
        if change == CLEAR:
            new = []
        elif change == REMOVE:
            drop = {word.casefold() for word in prepared["words"]}
            new = [word for word in old if word.casefold() not in drop]
        else:
            have = {word.casefold() for word in old}
            added = [word for word in prepared["words"] if word.casefold() not in have]
            new = added + old if change == PREPEND else old + added
        if new == old:
            return [], []
        planner.set_keywords(article, new)
        return [("Keywords", values.join_keywords(old), values.join_keywords(new))], []


class LanguageAction(Action):
    key = "language"
    label = "Change the language"

    def fields(self, journal):
        from submission import models as submission_models

        return {"language_choice": forms.ChoiceField(
            label="Language", required=False,
            choices=[("", "Choose a language")] + list(submission_models.LANGUAGE_CHOICES),
        )}

    def options(self, journal, cleaned):
        code = cleaned.get("language_choice")
        if not code:
            raise forms.ValidationError({"language_choice": "Choose the language."})
        return {"language": code}

    def prepare(self, journal, options):
        return options.get("language")

    def describe(self, journal, options):
        return "Change the language to {}".format(values.language_label(options.get("language")))

    def notes(self, journal, ids, code):
        return already_note(count_in(journal, ids, lambda qs: qs.filter(language=code)), "this language")

    def change(self, article, code):
        if article.language == code:
            return [], []
        old = values.language_label(article.language)
        article.language = code
        return [("Language", old, values.language_label(code))], ["language"]


PEER_REVIEWED = (("yes", "Peer reviewed"), ("no", "Not peer reviewed"))


class PeerReviewedAction(Action):
    key = "peer_reviewed"
    label = "Mark as peer reviewed or not"

    def fields(self, journal):
        return {"peer_reviewed_choice": forms.ChoiceField(
            label="Peer reviewed", required=False, initial="yes", widget=forms.RadioSelect, choices=PEER_REVIEWED,
        )}

    def options(self, journal, cleaned):
        return {"peer_reviewed": (cleaned.get("peer_reviewed_choice") or "yes") == "yes"}

    def prepare(self, journal, options):
        return bool(options.get("peer_reviewed"))

    def describe(self, journal, options):
        return "Mark as peer reviewed" if options.get("peer_reviewed") else "Mark as not peer reviewed"

    def notes(self, journal, ids, reviewed):
        return already_note(
            count_in(journal, ids, lambda qs: qs.filter(peer_reviewed=reviewed)),
            "this setting",
        )

    def change(self, article, reviewed):
        if bool(article.peer_reviewed) == reviewed:
            return [], []
        old = "Yes" if article.peer_reviewed else "No"
        article.peer_reviewed = reviewed
        return [("Peer reviewed", old, "Yes" if reviewed else "No")], ["peer_reviewed"]


class PublicationDateAction(Action):
    key = "date_published"
    label = "Change the publication date"

    def fields(self, journal):
        return {"date_published_value": forms.DateField(
            label="Date published", required=False, widget=forms.DateInput(attrs={"type": "date"}),
            help_text="Only published articles are changed. Others are skipped.",
        )}

    def options(self, journal, cleaned):
        day = cleaned.get("date_published_value")
        if day is None:
            raise forms.ValidationError({"date_published_value": "Give the date."})
        return {"date": day.isoformat()}

    def prepare(self, journal, options):
        return values.parse_date(options.get("date") or "")

    def describe(self, journal, options):
        return "Set the publication date to {}".format(options.get("date"))

    def notes(self, journal, ids, when):
        from submission import models as submission_models

        unpublished = count_in(journal, ids, lambda qs: qs.exclude(stage=submission_models.STAGE_PUBLISHED))
        if not unpublished:
            return []
        return ["{} {} published, so {} skipped.".format(
            plural(unpublished, "article"), "isn't" if unpublished == 1 else "aren't",
            "it will be" if unpublished == 1 else "they will be",
        )]

    def change(self, article, when):
        from submission import models as submission_models

        if article.stage != submission_models.STAGE_PUBLISHED:
            raise Skip("This article isn't published, so its publication date wasn't set.")
        if article.date_published and values.format_date(article.date_published) == values.format_date(when):
            return [], []
        old = values.format_date(article.date_published) if article.date_published else ""
        article.date_published = when
        return [("Date published", old, values.format_date(when))], ["date_published"]


TEXT_FIELDS = (("rights", "Rights"), ("competing_interests", "Competing interests"))
SET = "set"


class TextAction(Action):
    key = "text"
    label = "Set or clear rights or competing interests"

    def fields(self, journal):
        return {
            "text_field": forms.ChoiceField(label="Field", required=False, choices=TEXT_FIELDS, initial="rights"),
            "text_change": forms.ChoiceField(
                label="Change", required=False, initial=SET, widget=forms.RadioSelect,
                choices=((SET, "Set it to this text"), (CLEAR, "Clear it")),
            ),
            "text_value": forms.CharField(label="Text", required=False, widget=forms.Textarea(attrs={"rows": 3})),
        }

    def options(self, journal, cleaned):
        name = cleaned.get("text_field") or "rights"
        if name not in dict(TEXT_FIELDS):
            raise forms.ValidationError({"text_field": "Choose the field."})
        change = cleaned.get("text_change") or SET
        text = (cleaned.get("text_value") or "").strip()
        if change == SET and not text:
            raise forms.ValidationError({"text_value": "Give the text, or choose to clear it."})
        return {"field": name, "text": text if change == SET else ""}

    def prepare(self, journal, options):
        if options.get("field") not in dict(TEXT_FIELDS):
            raise ActionUnavailable("This field can no longer be changed.")
        return options

    def describe(self, journal, options):
        label = dict(TEXT_FIELDS).get(options.get("field"), "")
        if not options.get("text"):
            return "Clear {}".format(label.lower())
        return "Set {}".format(label.lower())

    def notes(self, journal, ids, options):
        if options.get("text"):
            return ["The new text: “{}”".format(options["text"][:300])]
        return []

    def change(self, article, options):
        name, text = options["field"], options["text"]
        old = getattr(article, name) or ""
        # Compared as saving would store it: Janeway cleans this text's HTML
        # on save, so it mustn't count as a change every time.
        if planner.same_stored(type(article), name, old, text):
            return [], []
        setattr(article, name, text)
        return [(dict(TEXT_FIELDS)[name], old, planner.as_stored(type(article), name, text))], [name]


class CustomFieldAction(Action):
    key = "custom_field"
    label = "Set or clear a custom submission field"

    def custom_fields(self, journal):
        from submission import models as submission_models

        return submission_models.Field.objects.filter(journal=journal).order_by("order", "pk")

    def fields(self, journal):
        return {
            "custom_field_choice": forms.ModelChoiceField(
                label="Field", queryset=self.custom_fields(journal), required=False, empty_label="Choose a field",
            ),
            "custom_field_value": forms.CharField(
                label="Answer", required=False, max_length=2000,
                help_text="Leave blank to clear the field.",
            ),
        }

    def options(self, journal, cleaned):
        custom = cleaned.get("custom_field_choice")
        if custom is None:
            raise forms.ValidationError({"custom_field_choice": "Choose the field."})
        answer = (cleaned.get("custom_field_value") or "").strip()
        if answer:
            problems = ProblemList()
            checked = planner.valid_custom_answer(problems, custom.name, custom, answer)
            if checked is None:
                raise forms.ValidationError({"custom_field_value": problems.messages[0]})
            answer = checked
        return {"custom_field": custom.pk, "custom_field_name": custom.name, "answer": answer}

    def prepare(self, journal, options):
        custom = self.custom_fields(journal).filter(pk=options.get("custom_field")).first()
        if custom is None:
            raise ActionUnavailable(
                "The field {} has been deleted, so no article was changed.".format(options.get("custom_field_name") or "")
            )
        return {"field": custom, "answer": options.get("answer") or ""}

    def describe(self, journal, options):
        if not options.get("answer"):
            return "Clear {}".format(options.get("custom_field_name"))
        return "Set {} to {}".format(options.get("custom_field_name"), options.get("answer"))

    def change(self, article, prepared):
        from submission import models as submission_models

        custom, answer = prepared["field"], prepared["answer"]
        current = submission_models.FieldAnswer.objects.filter(field=custom, article=article).first()
        old = current.answer if current else ""
        if planner.same_text(old, answer):
            return [], []
        if answer:
            submission_models.FieldAnswer.objects.update_or_create(
                field=custom, article=article, defaults={"answer": answer},
            )
        elif current is not None:
            current.delete()
        return [(
            custom.name, planner.custom_answer_shown(custom, old), planner.custom_answer_shown(custom, answer),
        )], []


class ProblemList:
    """Stands in for a plan item, to collect what planner checks report."""

    def __init__(self):
        self.messages = []

    def add_problem(self, message, **kwargs):
        self.messages.append(message)


ACTIONS = {
    action.key: action
    for action in (
        SectionAction(), LicenceAction(), IssueAction(), KeywordAction(), LanguageAction(),
        PeerReviewedAction(), PublicationDateAction(), TextAction(), CustomFieldAction(),
    )
}


def action_choices():
    return [(key, action.label) for key, action in ACTIONS.items()]


def get_action(key):
    try:
        return ACTIONS[key]
    except KeyError:
        raise ActionUnavailable("This kind of change is no longer available.")


def job_options(action, journal, action_options, ids):
    return dict(
        action_options,
        action=action.key,
        description=action.describe(journal, action_options),
        ids=list(ids),
    )


def confirmation_notes(journal, options, ids):
    action = get_action(options.get("action"))
    return action.notes(journal, ids, action.prepare(journal, options))


# Running


def run(job, progress=None, before_start=None, before_commit=None):
    """Make the job's change to its articles, in one transaction. Returns
    the JobItems' fields as dicts and the summary counts.

    before_start runs first inside the transaction (to take a lock).
    before_commit(items, summary) runs last, so what it records commits
    with the changes or not at all.
    """
    from utils import models as utils_models

    options = job.options or {}
    action = get_action(options.get("action"))
    ids = [int(pk) for pk in options.get("ids") or []]
    total = len(ids)
    description = options.get("description") or action.label

    with transaction.atomic():
        if before_start:
            before_start()
        prepared = action.prepare(job.journal, options)
        items = []
        done = 0
        for start in range(0, total, CHUNK):
            chunk = ids[start:start + CHUNK]
            # Locked so an import applying at the same moment waits, then
            # sees these changes (and asks for its file to be checked again).
            found = {
                article.pk: article
                for article in journal_articles(job.journal).select_for_update(of=("self",))
                .select_related("section", "license", "primary_issue").filter(pk__in=chunk)
            }
            for pk in chunk:
                done += 1
                article = found.get(pk)
                item = {
                    "key": str(pk), "article": article,
                    "title": article.title if article else "",
                    "action": "unchanged", "changes": [], "problems": [],
                }
                if article is None:
                    item.update(action="error", problems=[{"column": SKIPPED_LABEL, "message": MISSING_PROBLEM}])
                else:
                    try:
                        changes, fields = action.change(article, prepared)
                    except Skip as skip:
                        item.update(action="error", problems=[{"column": SKIPPED_LABEL, "message": str(skip)}])
                        changes, fields = [], []
                    if changes:
                        if fields:
                            article.save(update_fields=list(fields))
                        item["action"] = "update"
                        item["changes"] = [
                            {"group": "Article", "field": field, "old": values_shown(old), "new": values_shown(new)}
                            for field, old, new in changes
                        ]
                        utils_models.LogEntry.add_entry(
                            action.log_type,
                            "{} for {}: batch change #{} ({}).".format(
                                action.log_type, article.title, job.pk, description,
                            ),
                            "Info", actor=job.created_by, target=article,
                        )
                items.append(item)
                if progress:
                    progress(done, total)
        summary = {
            "articles": total,
            "update": sum(1 for item in items if item["action"] == "update"),
            "unchanged": sum(1 for item in items if item["action"] == "unchanged"),
            "skipped": sum(1 for item in items if item["action"] == "error"),
            "applied_at": timezone.now().isoformat(),
        }
        if before_commit:
            before_commit(items, summary)
    return items, summary


def values_shown(value):
    return "" if value is None else str(value)
