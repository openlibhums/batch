"""Turning cells into values, with a plain-language message when we can't.

Each parse function takes the raw cell value and returns the parsed value,
or raises Invalid with a message written for the person editing the sheet.
"""

import datetime
import io
import re

from django.conf import settings
from django.core.validators import validate_email
from django.core.exceptions import ValidationError
from django.utils import timezone

from plugins.batch import schema
from plugins.batch.spreadsheets import cell_text


class Invalid(Exception):
    pass


class Clear:
    """The value of a cell holding [clear]."""

    def __repr__(self):
        return "CLEAR"


CLEAR = Clear()

NEW_KEY = re.compile(r"^new-[\w.\-]+$", re.IGNORECASE)
DOI = re.compile(r"^10\.\d{4,9}/\S+$")
ORCID = re.compile(r"^\d{4}-\d{4}-\d{4}-\d{3}[\dX]$")
ISO_DATE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")
ISO_DATETIME = re.compile(
    r"^(\d{4})-(\d{1,2})-(\d{1,2})[ T](\d{1,2}):(\d{2})(?::(\d{2})(?:\.\d+)?)?"
    r"(Z|[+-]\d{2}:?\d{2})?$"
)
YEAR_FIRST_SLASH = re.compile(r"^(\d{4})[/.](\d{1,2})[/.](\d{1,2})$")
SLASH_DATE = re.compile(r"^\d{1,2}[/.]\d{1,2}[/.]\d{2,4}")


def is_clear(value):
    return isinstance(value, str) and value.strip().lower() == schema.CLEAR


def read(column, value):
    """Parse a cell for a column.

    Returns None for a blank cell (no change), CLEAR for [clear], or the
    parsed value.
    """
    if is_clear(value):
        if not column.clearable:
            raise Invalid(
                "{} can't be cleared. Leave it blank to keep the current "
                "value.".format(column.header)
            )
        return CLEAR
    if isinstance(value, (datetime.date, datetime.datetime)) and column.kind == schema.DATE:
        return parse_date(value)
    text = cell_text(value)
    if text == "":
        return None
    kind = column.kind
    if kind == schema.INTEGER:
        return parse_int(text, column.header)
    if kind == schema.DATE:
        return parse_date(text)
    if kind == schema.YES_NO:
        return parse_yes_no(text, column.header)
    if kind == schema.LIST and column.separator == schema.KEYWORD_SEPARATOR:
        return split_keywords(text)
    if kind in (schema.LIST, schema.FILES):
        return [part.strip() for part in text.split(column.separator) if part.strip()]
    return text


def parse_key(value):
    """A Janeway ID cell: an int for an existing article, or 'new-…'."""
    text = cell_text(value)
    if text == "":
        raise Invalid(
            "Janeway ID is empty. Use the article's ID to update it, or leave "
            "it blank and give an Article title to add a new article."
        )
    if NEW_KEY.match(text):
        if len(text) > 100:
            raise Invalid("A new- label can be at most 100 characters, e.g. new-1.")
        return text.lower()
    if text.lower() == "new":
        raise Invalid(
            "To add a new article, leave Janeway ID blank."
        )
    try:
        number = whole_number(text)
    except ValueError:
        raise Invalid(
            "Janeway ID must be an article's ID (a number), or blank for a new "
            "article, not \"{}\".".format(text)
        )
    if number < 1:
        raise Invalid("Janeway ID must be a positive number, not {}.".format(text))
    return number


THOUSANDS = re.compile(r"^\d{1,3}(,\d{3})+$")
WHOLE = re.compile(r"^-?\d+(\.0+)?$")
# Janeway stores these in PositiveIntegerFields.
MAX_INT = 2147483647


def whole_number(text):
    """An int from "12", "12.0" (how spreadsheets often write numbers) or
    "1,000". Raises ValueError for anything else, including "1e20"."""
    text = text.strip()
    if THOUSANDS.match(text):
        text = text.replace(",", "")
    if not WHOLE.match(text):
        raise ValueError(text)
    return int(text.split(".")[0])


def parse_int(text, header):
    try:
        number = whole_number(text)
    except ValueError:
        raise Invalid("{} must be a whole number, not \"{}\".".format(header, text))
    if number < 0:
        raise Invalid("{} can't be negative.".format(header))
    if number > MAX_INT:
        raise Invalid("{} is too large: the most it can be is {:,}.".format(header, MAX_INT))
    return number


def parse_yes_no(text, header):
    lowered = text.lower()
    if lowered in ("y", "yes", "true", "1"):
        return True
    if lowered in ("n", "no", "false", "0"):
        return False
    raise Invalid("{} must be Y or N, not \"{}\".".format(header, text))


def journal_timezone():
    """Janeway 1.9 has no per-journal time zone: dates use the install's
    TIME_ZONE."""
    return timezone.get_default_timezone()


class DateOnly(datetime.datetime):
    """A date given without a time, stored as noon so it doesn't move to
    another day in other time zones. Compared by its day alone."""


def date_only(year, month, day, tz):
    return timezone.make_aware(DateOnly(year, month, day, 12), tz)


# Dates outside these years are mistakes, and the time-zone arithmetic
# overflows near years 1 and 9999.
FIRST_YEAR, LAST_YEAR = 1000, 9000


def parse_date(value):
    """A date or datetime, made aware in the install's time zone. A date
    without a time is a DateOnly at noon."""
    parsed = read_date(value)
    if not FIRST_YEAR <= parsed.year <= LAST_YEAR:
        raise Invalid("\"{}\" isn't a date we can use: the year must be between {} and {}.".format(
            value if isinstance(value, str) else parsed.date().isoformat(), FIRST_YEAR, LAST_YEAR,
        ))
    return parsed


def read_date(value):
    tz = journal_timezone()
    if isinstance(value, datetime.datetime):
        if timezone.is_aware(value):
            return value
        if value.time() == datetime.time(0, 0):
            # A spreadsheet date with no time.
            return date_only(value.year, value.month, value.day, tz)
        return timezone.make_aware(value, tz)
    if isinstance(value, datetime.date):
        return date_only(value.year, value.month, value.day, tz)

    text = value.strip()
    try:
        match = ISO_DATE.match(text)
        if match:
            year, month, day = (int(part) for part in match.groups())
            return date_only(year, month, day, tz)
        match = ISO_DATETIME.match(text)
        if match:
            year, month, day, hour, minute = (int(part) for part in match.groups()[:5])
            second = int(match.group(6) or 0)
            offset = match.group(7)
            parsed = datetime.datetime(year, month, day, hour, minute, second)
            if offset:
                if offset == "Z":
                    return parsed.replace(tzinfo=datetime.timezone.utc)
                sign = 1 if offset[0] == "+" else -1
                digits = offset[1:].replace(":", "")
                delta = datetime.timedelta(hours=int(digits[:2]), minutes=int(digits[2:]))
                return parsed.replace(tzinfo=datetime.timezone(sign * delta))
            return timezone.make_aware(parsed, tz)
    except ValueError:
        raise Invalid("\"{}\" isn't a real date.".format(text))

    match = YEAR_FIRST_SLASH.match(text)
    if match:
        # 2024/03/01 can only be year/month/day.
        try:
            year, month, day = (int(part) for part in match.groups())
            return date_only(year, month, day, tz)
        except ValueError:
            raise Invalid("\"{}\" isn't a real date.".format(text))

    if SLASH_DATE.match(text):
        raise Invalid(
            "\"{}\" could be read as day/month or month/day. Write dates as "
            "YYYY-MM-DD, e.g. 2024-03-01. (Excel changes dates when it saves a "
            "CSV; editing the .xlsx avoids this.)".format(text)
        )
    raise Invalid(
        "\"{}\" isn't a date we can read. Write it as YYYY-MM-DD, e.g. "
        "2024-03-01.".format(text)
    )


def same_moment(new, old):
    """Whether a parsed date matches a stored one, to the minute.

    A date given without a time (noon) matches any time on that day, so
    re-importing an export doesn't move times about.
    """
    if old is None:
        return False
    tz = journal_timezone()
    try:
        new_local = timezone.localtime(new, tz)
        old_local = timezone.localtime(old, tz)
    except (OverflowError, ValueError):
        return False
    if isinstance(new, DateOnly):
        return new_local.date() == old_local.date()
    return new_local.replace(second=0, microsecond=0) == old_local.replace(
        second=0, microsecond=0,
    )


def format_date(value):
    if not value:
        return ""
    try:
        local = timezone.localtime(value, journal_timezone())
    except (OverflowError, ValueError):
        return value.isoformat()
    if local.time().replace(second=0, microsecond=0) == datetime.time(12, 0):
        return local.date().isoformat()
    return local.strftime("%Y-%m-%d %H:%M")


DOI_PREFIX = re.compile(r"^(?:(?:https?://)?(?:dx\.)?doi\.org/|doi:\s*)", re.IGNORECASE)


def parse_doi(text):
    doi = DOI_PREFIX.sub("", text.strip()).strip()
    if not DOI.match(doi):
        raise Invalid(
            "\"{}\" isn't a DOI. A DOI starts with 10. and has a slash, e.g. "
            "10.1234/abcd.123.".format(text)
        )
    return doi


def parse_orcid(text):
    orcid = text.strip()
    if "orcid.org/" in orcid.lower():
        orcid = orcid[orcid.lower().rindex("orcid.org/") + len("orcid.org/"):].strip("/")
    orcid = orcid.upper()
    if not ORCID.match(orcid):
        raise Invalid(
            "\"{}\" isn't an ORCID iD. It should look like "
            "0000-0002-1825-0097.".format(text)
        )
    if not orcid_checksum_ok(orcid):
        raise Invalid(
            "\"{}\" isn't a valid ORCID iD: its last character doesn't match "
            "the rest. Check it was copied correctly.".format(text)
        )
    return orcid


def orcid_checksum_ok(orcid):
    """ISO 7064 11,2, as ORCID uses for its final character."""
    digits = orcid.replace("-", "")
    total = 0
    for char in digits[:-1]:
        total = (total + int(char)) * 2
    result = (12 - total % 11) % 11
    check = "X" if result == 10 else str(result)
    return digits[-1] == check


def parse_email(text):
    email = text.strip()
    try:
        validate_email(email)
    except ValidationError:
        raise Invalid("\"{}\" isn't an email address.".format(text))
    return email.lower()


# Journal lookups


def journal_sections(journal):
    from submission import models as submission_models

    return submission_models.Section.objects.filter(journal=journal).order_by(
        "sequence", "pk",
    )


def journal_licences(journal):
    from submission import models as submission_models

    return submission_models.Licence.objects.filter(journal=journal).order_by(
        "order", "pk",
    )


def import_stage_choices():
    from submission import models as submission_models

    excluded = {
        submission_models.STAGE_UNSUBMITTED,
        submission_models.STAGE_PREPRINT_REVIEW,
        submission_models.STAGE_PREPRINT_PUBLISHED,
        submission_models.STAGE_TYPESETTING_PLUGIN,
    }
    choices = [
        (code, label) for code, label in submission_models.STAGE_CHOICES
        if code not in excluded
    ]
    for stage in submission_models.PLUGIN_WORKFLOW_STAGES:
        if stage[0] not in excluded:
            choices.append((stage[0], stage[1]))
    return choices


def all_stage_choices():
    from submission import models as submission_models

    return list(submission_models.STAGE_CHOICES) + [
        (stage[0], stage[1]) for stage in submission_models.PLUGIN_WORKFLOW_STAGES
    ]


def stage_label(code):
    from submission import models as submission_models

    for stage, label in list(submission_models.STAGE_CHOICES) + list(
        submission_models.PLUGIN_WORKFLOW_STAGES
    ):
        if stage == code:
            return label
    return code


def match_choice(text, options, header, describe):
    """Find text among options, ignoring case.

    :param options: list of (object, [names it can be written as]).
    :param describe: how to list the allowed values in the message.
    """
    lowered = text.strip().lower()
    for obj, names in options:
        if any(lowered == str(name).strip().lower() for name in names if name):
            return obj
    raise Invalid(
        "\"{}\" isn't one of the {}. Use one of: {}.".format(
            text, describe, ", ".join(
                str(names[0]) for _obj, names in options[:30] if names and names[0]
            ) + (" …" if len(options) > 30 else ""),
        )
    )


def match_one(text, options, header, describe, current=None):
    """Like match_choice, for things that can share a name, such as two
    licences called CC BY 4.0. The current value wins; otherwise the name
    must be unambiguous."""
    # Spaces inside the name are compared collapsed: "Book  Reviews" is the
    # section "Book Reviews".
    lowered = " ".join(text.split()).lower()
    matches = [
        obj for obj, names in options
        if any(lowered == " ".join(str(name).split()).lower() for name in names if name)
    ]
    if current is not None and current in matches:
        return current
    if len(matches) > 1:
        raise Invalid(
            "More than one of the {} is called \"{}\". Use one that's "
            "unique, such as its URL.".format(describe, text)
        )
    if matches:
        return matches[0]
    return match_choice(text, options, header, describe)


def match_language(text):
    from submission import models as submission_models

    options = [
        (code, [label, code]) for code, label in submission_models.LANGUAGE_CHOICES
    ]
    try:
        return match_choice(text, options, "Language", "languages we know")
    except Invalid:
        raise Invalid(
            "\"{}\" isn't a language we know. Use its English name, e.g. "
            "English, or its three-letter code, e.g. eng.".format(text)
        )


def language_label(code):
    from submission import models as submission_models

    return dict(submission_models.LANGUAGE_CHOICES).get(code, code or "")


def country_lookup():
    """{code or name, lowercased: Country}, loaded once per plan."""
    from core import models as core_models

    lookup = {}
    for country in core_models.Country.objects.all():
        lookup.setdefault(country.code.lower(), country)
        lookup.setdefault(country.name.lower(), country)
    return lookup


def match_country(text, lookup=None):
    lookup = lookup if lookup is not None else country_lookup()
    country = lookup.get(text.strip().lower())
    if country is not None:
        return country
    raise Invalid(
        "\"{}\" isn't a country we know. Use its two-letter code, e.g. GB, or "
        "its name.".format(text)
    )


def default_language():
    return getattr(settings, "LANGUAGE_CODE", "en")


def split_keywords(text):
    """Comma-separated keywords. A keyword that itself contains a comma is
    written in double quotes, as in a CSV: history, "Smith, John"."""
    import csv

    # A line break outside quotes also separates keywords (one per line,
    # typed with Alt-Enter in Excel).
    try:
        parts = [
            part
            for line in csv.reader(io.StringIO(text, newline=""), skipinitialspace=True)
            for part in line
        ]
    except csv.Error:
        parts = re.split(r"[,\r\n]", text)
    return [part.strip() for part in parts if part.strip()]


def join_keywords(words):
    """The reverse of split_keywords."""
    out = []
    for word in words:
        if any(character in word for character in ',"\r\n'):
            word = '"{}"'.format(word.replace('"', '""'))
        out.append(word)
    return ", ".join(out)


ROR_PREFIX = re.compile(r"^(?:https?://)?(?:www\.)?ror\.org/", re.IGNORECASE)
ROR_ID = re.compile(r"^0[a-hj-km-np-tv-z0-9]{6}[0-9]{2}$")


def parse_ror(text):
    """A ROR ID from "013meh722" or "https://ror.org/013meh722"."""
    ror = ROR_PREFIX.sub("", text.strip()).strip("/").lower()
    if not ROR_ID.match(ror):
        raise Invalid(
            "\"{}\" isn't a ROR ID. It should look like 013meh722 or "
            "https://ror.org/013meh722.".format(text)
        )
    if not ror_checksum_ok(ror):
        raise Invalid(
            "\"{}\" isn't a valid ROR ID: its last two digits (a check on the "
            "rest) don't match. Check it for typing mistakes.".format(text)
        )
    return ror


CROCKFORD = "0123456789abcdefghjkmnpqrstvwxyz"


def ror_checksum_ok(ror):
    """ROR IDs end in two check digits: ISO 7064 Mod 97-10 of the first
    seven characters read as a Crockford base32 number."""
    number = 0
    for character in ror[:7]:
        number = number * 32 + CROCKFORD.index(character)
    return int(ror[7:]) == 98 - (number * 100) % 97


def create_or_get(model, **fields):
    """Create a row, or fetch it if another import created it a moment ago
    (a unique field, concurrent applies)."""
    from django.db import IntegrityError, transaction

    try:
        with transaction.atomic():
            return model.objects.create(**fields)
    except IntegrityError:
        return model.objects.get(**fields)
