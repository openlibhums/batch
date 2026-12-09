"""How the rows of a sheet become articles: the old imports plugin's layout,
which is the only one this plugin reads.

Every upload is turned into the planner's form here before the usual check,
so everything after it is the same: a preview of every change and problem,
then one transaction.

- A row with a Janeway ID updates that article.
- A row with no Janeway ID but an Article title is a new article. It's given
  a label (new-1, new-2, ...) in reading order, which is shown on the job
  page; the result file has the article's real ID. The Janeway ID column can
  be left out altogether.
- A row with no Janeway ID or Article title but an author name (a surname,
  or Author is corporate and an institution) or an Author ID is another
  author of the article above. A row repeating the article's Janeway ID with only author
  columns is read the same way. Its other cells are checked: ones filled
  down from the article's row are fine, others are a problem.
- A row with none of those is skipped, with one warning per file listing
  them. (Spreadsheets built with formulas often have thousands of such
  rows, from formulas or values filled down.)
- Author is primary (Y/N) on an author with no Janeway account is a warning,
  not a problem: the old tool made accounts for authors, and this plugin
  doesn't.
- A cell showing an Excel error (#VALUE!, #REF!, #SPILL! ...) is read as
  blank, with a warning listing the rows, rather than stopping the import.
  Sheets built with formulas often have ones that broke where their source
  was empty; the old tool imported the error text as data. Not in Janeway
  ID, Article title or Author surname, which decide what a row is: there
  it's still a problem, unless the row has nothing else in it.
- An article row with author details but no author name has no author read
  from it, with a warning. An invalid Author email is left out, with a
  warning. Both are usually formulas that broke, and this plugin makes no
  accounts, so nothing is lost.
- PDF URI names the article's PDF: a file in the zip, read from that
  spreadsheet's folder, with or without ".pdf". It's used when PDF galley is
  empty. Web addresses aren't fetched: put the file in the zip instead. A
  spreadsheet uploaded on its own has nothing to find them in, so PDF URI is
  ignored, with a warning.

Blank cells mean "no change", and [clear] empties a field. The problems file
is a copy of the sheet as uploaded, not as converted.
"""
import posixpath
from dataclasses import replace
from urllib.parse import unquote, urlparse

from plugins.batch import schema
from plugins.batch.spreadsheets import EXCEL_ERRORS, Sheet, cell_text, problem
from plugins.batch.values import NEW_KEY, Invalid, parse_yes_no

KEY = schema.normalise_header("Janeway ID")
TITLE = schema.normalise_header("Article title")
SURNAME = schema.normalise_header("Author surname")
PDF_URI = schema.normalise_header("PDF URI")
PDF_GALLEY = schema.normalise_header("PDF galley")
CORPORATE = schema.normalise_header("Author is corporate (Y/N)")
INSTITUTION = schema.normalise_header("Author institution")
AUTHOR_ROR = schema.normalise_header("Author ROR")
AUTHOR_ID = schema.normalise_header("Author ID")
# The columns that decide whether a row is an article, another author or
# neither.
DECIDING = {KEY, TITLE, SURNAME}

def convert(workbook):
    """Rewrite the workbook's Articles sheet into the planner's form.
    Returns how many rows were skipped.

    The sheet as read is kept in workbook.original_sheets, so the problems
    file is a copy of the user's own sheet, not of the converted one. Rows
    are replaced, never changed in place, so keeping it costs little."""
    sheet = workbook.sheet(schema.ARTICLES)
    if sheet is None:
        return 0
    workbook.original_sheets = {
        name: Sheet(name=each.name, headers=list(each.headers), rows=list(each.rows))
        for name, each in workbook.sheets.items()
    }
    blank_excel_errors(workbook, sheet)
    author_headers = {
        column.normalised
        for column in schema.AUTHOR_COLUMNS + schema.EXTRA_AUTHOR_COLUMNS
    }
    if not sheet.has_column("Janeway ID"):
        # Blank IDs mean new articles here, so the column can be left out.
        sheet.headers.insert(0, "Janeway ID")
    pdfs = workbook.is_zip and sheet.has_column("PDF URI")
    if pdfs and not sheet.has_column("PDF galley"):
        sheet.headers.append("PDF galley")
    if sheet.has_column("PDF URI") and not workbook.is_zip:
        unread = [row for row in sheet.rows if cell_text(row.values.get(PDF_URI))]
        if unread:
            workbook.warnings.append(problem(
                "PDF URI is filled in on {}, but a spreadsheet uploaded on its "
                "own has no files to find them in, so it's ignored. Put the "
                "spreadsheet and the PDFs in a zip.".format(rows_list(unread)),
            ))

    # Labels written in the file (new-…) are kept, and the ones given here
    # skip them, so two articles can't end up with the same label.
    taken = {
        cell_text(row.values.get(KEY)).lower() for row in sheet.rows
        if NEW_KEY.match(cell_text(row.values.get(KEY)))
    }
    rows, label = [], 0
    nameless, skipped, filled = [], [], []
    previous = None  # the last article row given a new- label here, and its source
    for row in sheet.rows:
        values = dict(row.values)
        key = cell_text(values.get(KEY))
        title = cell_text(values.get(TITLE))
        uri = cell_text(values.pop(PDF_URI, "")) if pdfs else ""
        if (
            not key and title and previous is not None
            and previous[1] == (row.source or "")
            and has_author_name(values)
            and article_cells(values, author_headers) == article_cells(previous[0], author_headers)
        ):
            # The article row's title and details filled down onto a further
            # author's row: that author, not another article.
            filled.append(row)
            rows.append(replace(row, values=values))
            continue
        if key or title:
            if not has_author_name(values) and not cell_text(values.get(AUTHOR_ID)):
                # The article's row names no author (often a formula that
                # broke): don't read its leftover author cells (Y, N, a
                # placeholder email) as an author with no name.
                dropped = {h for h in values if h in author_headers and h != KEY}
                if dropped:
                    for header in dropped:
                        del values[header]
                    nameless.append(row)
            if not key:
                label += 1
                while "new-{}".format(label) in taken:
                    label += 1
                values[KEY] = "new-{}".format(label)
                previous = (values, row.source or "")
            else:
                previous = None
            if uri and not cell_text(values.get(PDF_GALLEY)):
                values[PDF_GALLEY] = pdf_path(workbook, row, uri)
        elif has_author_name(values) or cell_text(values.get(AUTHOR_ID)):
            # Another author of the article above. An Author ID says so even
            # without a surname: the export writes one for every author, and
            # an author with a given name only must still be read. Its other
            # cells are kept, so the check says if one differs from the
            # article's row (an article whose title was left blank, say)
            # instead of dropping it. Values filled down from the article's
            # row are fine.
            pass
        else:
            skipped.append(row)
            previous = None
            continue
        rows.append(replace(row, values=values))
    sheet.rows = rows
    if filled:
        workbook.warnings.append(problem(
            "{} repeat{} the title and details of the article above, so {} read as "
            "{} further author{}. If they're separate articles, give each its own "
            "Janeway ID: new-1, new-2 and so on.".format(
                rows_list(filled), "s" if len(filled) == 1 else "",
                "it was" if len(filled) == 1 else "they were",
                "a" if len(filled) == 1 else "its", "" if len(filled) == 1 else "s",
            ),
        ))
    if nameless:
        workbook.warnings.append(problem(
            "{} article row{} had author details but no author name, so no "
            "author was read from {}: {}.".format(
                len(nameless), "" if len(nameless) == 1 else "s",
                "it" if len(nameless) == 1 else "them", rows_list(nameless),
            ),
        ))
    for name, file_rows in by_file(skipped):
        workbook.warnings.append(problem(
            "{}{} row{} had no Janeway ID, Article title or author name, so "
            "{} skipped: {}. (Filled-down formulas often leave such rows.)".format(
                "{}: ".format(name) if name else "",
                len(file_rows), "" if len(file_rows) == 1 else "s",
                "it was" if len(file_rows) == 1 else "they were",
                rows_list(file_rows, numbers_only=True),
            ),
        ))
    return len(skipped)


def article_cells(values, author_headers):
    """A row's article cells (not its ID or author columns), to compare."""
    return {
        header: cell_text(value) for header, value in values.items()
        if header not in author_headers and header not in (KEY, PDF_GALLEY) and cell_text(value)
    }


def by_file(rows):
    """Rows grouped by the spreadsheet they came from, in reading order."""
    grouped = {}
    for row in rows:
        grouped.setdefault(row.source or "", []).append(row)
    return grouped.items()


def rows_list(rows, numbers_only=False, shown=10):
    if numbers_only:
        text = ", ".join(str(row.source_row or row.number) for row in rows[:shown])
        text = ("row " if len(rows) == 1 else "rows ") + text
    else:
        text = ", ".join(row.where for row in rows[:shown])
    return text + (" and {} more".format(len(rows) - shown) if len(rows) > shown else "")


def corresponding_without_account(item, author_plan):
    """Author is primary (Y/N) on an author with no Janeway account is a
    warning, not a problem: the old tool made an account for every author
    and this plugin doesn't, so the flag can't be kept."""
    item.add_warning(
        "{} isn't made the corresponding author, because they "
        "have no Janeway account.".format(author_plan.name()),
        author_plan.row.number, "Author is primary (Y/N)",
    )


def invalid_email(item, row, error):
    """An invalid Author email is left out with a warning. Sheets often
    build placeholder emails from names ("J Van Der Werf@journal.com"), and
    nothing is lost: this plugin makes no accounts."""
    item.add_warning("{} It's left out.".format(error), row.number, "Author email")


def has_author_name(values):
    """Whether a row names an author: a surname, or a corporate author's
    institution. Not a given name on its own: in sheets made for the old
    tool those are mostly formula leftovers (an initial, "M", with an email
    built from it), and a real one is reported in the skipped-rows
    warning."""
    if cell_text(values.get(SURNAME)):
        return True
    try:
        corporate = parse_yes_no(cell_text(values.get(CORPORATE)), "Author is corporate (Y/N)")
    except Invalid:
        corporate = False
    # A corporate author can be named by its ROR ID alone: the planner takes
    # the name from ROR.
    return bool(corporate and (cell_text(values.get(INSTITUTION)) or cell_text(values.get(AUTHOR_ROR))))


def blank_excel_errors(workbook, sheet):
    """Read cells showing an Excel error as blank, and say so once per file
    instead of one problem per cell.

    Not in the columns that decide what a row is (Janeway ID, Article title,
    Author surname): read as blank, an error there would make an existing
    article a new one, or put an author on the wrong article. Those stay
    problems, unless the row holds nothing else (filled-down leftovers)."""
    errors = [entry for entry in workbook.problems if entry.get("excel_error")]
    if not errors:
        return
    rows_at = {(row.source or "", row.source_row or row.number): row for row in sheet.rows}
    kept, blanked = [], []
    for entry in errors:
        place = (entry.get("file") or "", entry.get("file_row") or entry.get("row"))
        row = rows_at.get(place)
        header = schema.normalise_header(entry.get("column") or "")
        if header in DECIDING and row is not None and has_other_content(row, header):
            kept.append(entry)
        else:
            blanked.append(entry)
    workbook.problems = [
        entry for entry in workbook.problems if not entry.get("excel_error")
    ] + [{k: v for k, v in entry.items() if k != "excel_error"} for entry in kept]

    if blanked:
        rows = []
        for row in sheet.rows:
            cleaned = {
                header: value for header, value in row.values.items()
                if not (isinstance(value, str) and value.strip() in EXCEL_ERRORS)
                or (header in DECIDING and has_other_content(row, header))
            }
            if cleaned:
                rows.append(row if len(cleaned) == len(row.values) else replace(row, values=cleaned))
        sheet.rows = rows

    found_by_file = {}
    for entry in blanked:
        name = entry.get("file") or ""
        found = found_by_file.setdefault(name, {"count": 0, "rows": set(), "kinds": set(), "columns": set()})
        found["count"] += 1
        found["rows"].add(entry.get("file_row") or entry.get("row"))
        found["kinds"].add(entry["excel_error"])
        found["columns"].add(entry.get("column") or "")
    for name, found in sorted(found_by_file.items()):
        rows = sorted(number for number in found["rows"] if number)
        count = found["count"]
        shown = ", ".join(str(number) for number in rows[:12]) + (" and more" if len(rows) > 12 else "")
        workbook.warnings.append(problem(
            "{}{} cell{} showed an Excel error ({}) and {} read as blank: {} on "
            "row{} {}.".format(
                "{}: ".format(name) if name else "",
                count,
                "" if count == 1 else "s",
                ", ".join(sorted(found["kinds"])),
                "was" if count == 1 else "were",
                ", ".join(sorted(column for column in found["columns"] if column)),
                "" if len(rows) == 1 else "s", shown,
            ),
        ))


def has_other_content(row, column=None):
    """Whether a row has a cell, other than an Excel error, outside the
    columns that decide what it is. For an error in Janeway ID, a title or
    surname counts too: blanked, the ID would make the row a new article."""
    ignored = {column} if column == KEY else DECIDING
    return any(
        header not in ignored and cell_text(value)
        and not (isinstance(value, str) and value.strip() in EXCEL_ERRORS)
        for header, value in row.values.items()
    )


def pdf_path(workbook, row, uri):
    """The zip member PDF URI refers to, as a path from the top of the zip,
    or the text as given (so the check says it isn't in the zip)."""
    parsed = urlparse(uri)
    if parsed.scheme == "file":
        uri = unquote(parsed.path)
    elif parsed.scheme in ("http", "https"):
        return uri
    # Windows paths ("C:\\pdfs\\x.pdf") read as paths, not URLs.
    path = uri.replace("\\", "/")
    tries = [path] if path.lower().endswith(".pdf") else [path + ".pdf", path]
    for each in tries:
        member = workbook.find_member(each, row=row)
        if member is None and posixpath.basename(each) != each:
            member = workbook.find_member(posixpath.basename(each), row=row)
        if member is not None:
            return member
    return tries[0]
