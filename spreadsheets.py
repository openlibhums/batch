"""Reading and writing the batch spreadsheet as XLSX or CSV.

An upload can be:
- an .xlsx workbook, whose Articles sheet (or first sheet) is read;
- a .csv file;
- a .zip holding one or more of those plus any galley files they refer to.
  Several spreadsheets are read one after another as if they were one, each
  row remembering its file, so paths are read from that file's folder and
  problems say which file they're in.

Reading never raises for a bad file. It returns a Workbook whose `problems`
say, in plain language, what is wrong.
"""

import csv
import datetime
import io
import os
import posixpath
import zipfile
from dataclasses import dataclass, field

from plugins.batch import conf, schema

# The longest cell read, in characters. Far more than any abstract, and
# small enough that one cell can't cost much time or memory to check.
MAX_CELL_CHARS = 1000000
TOO_LONG_CELL = (
    "{} has a cell longer than {:,} characters. Check it isn't a whole document "
    "pasted into one cell."
)


class csv_cell_limit:
    """Raise csv's field limit (128 KB by default, too small for long HTML
    abstracts) to MAX_CELL_CHARS while reading, and put it back after: the
    limit is shared by the whole process."""

    def __enter__(self):
        self.previous = csv.field_size_limit(MAX_CELL_CHARS)

    def __exit__(self, *exc):
        csv.field_size_limit(self.previous)

XLSX = "xlsx"
CSV = "csv"
FORMATS = ((XLSX, "Excel (.xlsx)"), (CSV, "CSV"))

INSTRUCTIONS_SHEET = "How to use"
LISTS_SHEET = "Lists"
PROBLEMS_HEADER = "Problems"
# The first columns of the problems file for a zip with several spreadsheets.
SOURCE_HEADERS = ("Spreadsheet", "Spreadsheet row")

UTF8_HELP = (
    "In Excel, choose File > Save As and pick \"CSV UTF-8 (Comma delimited)\". "
    "In LibreOffice, tick \"Edit filter settings\" when saving and choose "
    "Unicode (UTF-8)."
)


@dataclass
class Row:
    number: int
    values: dict  # normalised header -> raw cell value
    # For a zip with several spreadsheets: the file this row came from, its
    # row number there, and that file's folder in the zip. Row.number is
    # then unique across all of them.
    source: str = ""
    source_row: int = None
    base: str = None

    @property
    def where(self):
        """The row as people should find it: "row 12", or "row 12 of
        1974/articles.csv" when the zip has several spreadsheets."""
        if self.source:
            return "row {} of {}".format(self.source_row, self.source)
        return "row {}".format(self.number)

    def get(self, header):
        return self.values.get(schema.normalise_header(header))


@dataclass
class Sheet:
    name: str
    headers: list  # as written in the file
    rows: list = field(default_factory=list)

    @property
    def normalised_headers(self):
        return [schema.normalise_header(header) for header in self.headers]

    def has_column(self, header):
        return schema.normalise_header(header) in self.normalised_headers


@dataclass
class Workbook:
    format: str = XLSX
    sheets: dict = field(default_factory=dict)  # sheet name -> Sheet
    problems: list = field(default_factory=list)
    zip_path: str = None
    # Paths in the zip relative to the spreadsheet -> zip member names.
    members: dict = field(default_factory=dict)
    # Every member by its full path in the zip, for paths written from the
    # top of the zip when the spreadsheet is in a folder.
    root_members: dict = field(default_factory=dict)
    # The sheets as read, before layout.convert rewrote them: the problems
    # file is a copy of these.
    original_sheets: dict = field(default_factory=dict)
    # Warnings about the file as a whole, passed on to the plan.
    warnings: list = field(default_factory=list)
    # With several spreadsheets: their names in the zip, in reading order.
    row_sources: list = field(default_factory=list)
    _relative_cache: dict = field(default_factory=dict, repr=False)
    # Lower-cased copies of the member maps, by id of the map.
    _lowered_cache: dict = field(default_factory=dict, repr=False)
    _folder_cache: dict = field(default_factory=dict, repr=False)
    # The zip, opened once: opening one with thousands of files reads its
    # whole directory, which costs more than reading a small galley.
    _archive: object = field(default=None, repr=False)

    def sheet(self, name):
        return self.sheets.get(name)

    @property
    def is_zip(self):
        return bool(self.zip_path)

    def add_problem(self, message, sheet="", row=None, column=""):
        self.problems.append(problem(message, sheet, row, column))

    @property
    def has_several_sheets(self):
        return bool(self.row_sources)

    def _members_for(self, row):
        """Paths relative to the row's spreadsheet, then from the top."""
        base = getattr(row, "base", None)
        if base is None:
            return (self.members, self.root_members)
        if base not in self._relative_cache:
            relative = {}
            for name, member in self.root_members.items():
                rel = posixpath.relpath(name, base) if base else name
                if not rel.startswith("../"):
                    relative[rel] = member
            self._relative_cache[base] = relative
        return (self._relative_cache[base], self.root_members)

    def _lowered(self, members):
        cached = self._lowered_cache.get(id(members))
        if cached is None or cached[0] is not members:
            cached = (members, {key.lower(): value for key, value in members.items()})
            self._lowered_cache[id(members)] = cached
        return cached[1]

    def find_member(self, path, row=None):
        """The zip member for a path written in the sheet, or None. Paths are
        read relative to the spreadsheet's folder (that row's spreadsheet,
        when there are several), then from the top of the zip, ignoring
        case."""
        path = clean_path(path)
        for members in self._members_for(row):
            if path in members:
                return members[path]
            lowered = self._lowered(members)
            if path.lower() in lowered:
                return lowered[path.lower()]
        return None

    def members_in_folder(self, folder, extensions=None, row=None):
        """The files in a folder of the zip (and its subfolders), optionally
        only those with the given extensions."""
        import bisect

        folder = clean_path(folder).rstrip("/").lower() + "/"
        for members in self._members_for(row):
            # A sorted index, built once, finds a folder's files without
            # looking at every file in the zip for every row.
            paths = self._folder_index(members)
            start = bisect.bisect_left(paths, (folder,))
            found = []
            for path, member in paths[start:]:
                if not path.startswith(folder):
                    break
                if not path.endswith("/") and (not extensions or path.endswith(extensions)):
                    found.append(member)
            if found:
                return sorted(found)
        return []

    def _folder_index(self, members):
        cache = self._folder_cache
        cached = cache.get(id(members))
        if cached is None or cached[0] is not members:
            cached = (members, sorted((path.lower(), member) for path, member in members.items()))
            cache[id(members)] = cached
        return cached[1]

    def archive(self):
        if self._archive is None:
            self._archive = zipfile.ZipFile(self.zip_path)
        return self._archive

    def close(self):
        if self._archive is not None:
            self._archive.close()
            self._archive = None

    def open_member(self, member):
        """A member's bytes. Only for small files: use copy_member or
        member_chunks for galleys."""
        return self.archive().read(member)

    def member_chunks(self, member, size=1024 * 1024):
        """A member's bytes in pieces, so big files never sit in memory."""
        with self.archive().open(member) as f:
            while True:
                piece = f.read(size)
                if not piece:
                    return
                yield piece

    def copy_member(self, member, path):
        with open(path, "wb") as out:
            for piece in self.member_chunks(member):
                out.write(piece)

    def member_size(self, member):
        return self.archive().getinfo(member).file_size


def problem(message, sheet="", row_number=None, column="", row=None):
    """A problem or warning. Given the Row, one from a zip with several
    spreadsheets also says which file and which row of it, for people."""
    entry = {"sheet": sheet, "row": row_number, "column": column, "message": message}
    if row is not None and getattr(row, "source", ""):
        entry["file"] = row.source
        entry["file_row"] = row.source_row
    return entry


def clean_path(path):
    path = str(path or "").strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path.lstrip("/")


def cell_text(value):
    """A cell's value as text, the way the user would read it."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "Y" if value else "N"
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return "{:.15g}".format(value)
    if isinstance(value, datetime.datetime):
        if value.time() == datetime.time(0, 0):
            return value.date().isoformat()
        return value.strftime("%Y-%m-%d %H:%M")
    if isinstance(value, datetime.date):
        return value.isoformat()
    return str(value).strip()


# Reading


def read_upload(path, original_filename):
    """Read an uploaded file into a Workbook."""
    name = original_filename.lower()
    if name.endswith(".zip"):
        return read_zip(path)
    if name.endswith((".xlsx", ".csv")) and os.path.getsize(path) > conf.max_sheet_bytes():
        return too_big(original_filename)
    if name.endswith(".xlsx"):
        with open(path, "rb") as f:
            return read_xlsx(f.read(), original_filename)
    if name.endswith(".csv"):
        workbook = Workbook(format=CSV)
        with open(path, "rb") as f:
            read_csv_into(workbook, f.read(), original_filename)
        return workbook
    workbook = Workbook()
    if name.endswith((".xls", ".ods", ".numbers")):
        workbook.add_problem(
            "{} can't be read here. Save it as an Excel Workbook (.xlsx) or as "
            "CSV UTF-8 and upload that.".format(original_filename)
        )
    else:
        workbook.add_problem(
            "Upload an Excel workbook (.xlsx), a CSV file, or a zip containing "
            "one of those and its files."
        )
    return workbook


def too_big(filename):
    workbook = Workbook()
    workbook.add_problem(
        "{} is too big to read: more than {} MB{}. Split it into several "
        "spreadsheets (a zip can hold several) and upload those.".format(
            filename, conf.max_sheet_bytes() // (1024 * 1024),
            " once unpacked" if filename.lower().endswith(".xlsx") else "",
        )
    )
    return workbook


def unpacked_size(data):
    """An XLSX's size once unpacked, from its zip directory (it's never
    unpacked to find out), or None if it isn't a zip."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            return sum(info.file_size for info in archive.infolist())
    except zipfile.BadZipFile:
        return None


# openpyxl holds these parts whole, as Python objects, even read-only: a
# few hundred KB of upload can unpack to millions of strings.
MAX_STYLES_BYTES = 32 * 1024 * 1024
MAX_SHARED_STRINGS = 2000000


def oversized_part(data):
    """Why an XLSX's shared strings or styles are too big to read, or None."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for info in archive.infolist():
                name = info.filename.lower()
                if name.endswith("styles.xml") and info.file_size > MAX_STYLES_BYTES:
                    return "its styles take up {} MB".format(info.file_size // (1024 * 1024))
                if name.endswith("sharedstrings.xml"):
                    count = count_shared_strings(archive, info, min(MAX_SHARED_STRINGS, conf.max_cells()))
                    if count is not None:
                        return "it has more than {:,} different pieces of text".format(count)
    except (zipfile.BadZipFile, OSError, RuntimeError, NotImplementedError, EOFError):
        return None  # openpyxl will say it can't be opened.
    return None


def count_shared_strings(archive, info, limit):
    """Count <si> entries without loading them; the limit if there are more
    than it, else None."""
    count = 0
    tail = b""
    with archive.open(info) as part:
        while True:
            piece = part.read(1024 * 1024)
            if not piece:
                return None
            chunk = tail + piece
            # "<si>" or "<si " (with attributes); not "<sis…".
            count += chunk.count(b"<si>") + chunk.count(b"<si ")
            # Entries split across pieces are counted once: the tail is
            # shorter than a whole marker.
            tail = chunk[-3:]
            if count > limit:
                return limit


def read_xlsx(data, filename):
    import openpyxl

    size = unpacked_size(data)
    if size is not None and size > conf.max_sheet_bytes():
        # openpyxl holds parts like sharedStrings.xml whole, even read-only:
        # a small file can unpack to gigabytes.
        return too_big(filename)
    workbook = Workbook(format=XLSX)
    oversized = oversized_part(data)
    if oversized:
        workbook.add_problem(
            "{} can't be read: {}. Copy the rows you need into a new workbook, "
            "save that and upload it.".format(filename, oversized)
        )
        return workbook
    try:
        book = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception:
        workbook.add_problem(
            "{} couldn't be opened as an Excel workbook. Open it in Excel or "
            "LibreOffice and save it as .xlsx, then upload it again.".format(filename)
        )
        return workbook

    by_name = {ws.title.strip().lower(): ws for ws in book.worksheets}
    ws = by_name.get(schema.ARTICLES.lower())
    if ws is None:
        # A workbook the user made themselves: use its first real sheet.
        ws = next(
            (ws for ws in book.worksheets if ws.title not in (INSTRUCTIONS_SHEET, LISTS_SHEET)),
            None,
        )
    if ws is None:
        workbook.add_problem(
            "{} has no Articles sheet. Download the template to see the layout "
            "we expect.".format(filename)
        )
    else:
        try:
            # Some generators write a wrong sheet size, and read-only mode
            # would stop there and silently lose rows.
            ws.reset_dimensions()
            rows = bounded_rows(
                ws.iter_rows(values_only=True, max_col=MAX_COLUMNS, max_row=2 * conf.max_rows() + 1),
                workbook, filename,
            )
            if rows is not None:
                extra = next(ws.iter_rows(min_row=1, max_row=1, min_col=MAX_COLUMNS + 1, values_only=True), ())
                if any(value not in (None, "") for value in extra):
                    workbook.add_problem(TOO_WIDE.format(os.path.basename(filename), MAX_COLUMNS))
                    rows = None
        except Exception:
            rows = None
            workbook.add_problem(
                "{} couldn't be read. Open it in Excel or LibreOffice, save it as "
                ".xlsx again, and upload that.".format(filename)
            )
        sheet_path = getattr(ws, "_worksheet_path", None)
        book.close()
        if rows is not None and not workbook.problems:
            add_sheet(workbook, schema.ARTICLES, rows)
            if workbook.sheet(schema.ARTICLES) and sheet_path:
                check_formulas(workbook, data, sheet_path, rows)
        return workbook
    book.close()
    return workbook


EXCEL_ERRORS = {
    "#N/A", "#REF!", "#VALUE!", "#DIV/0!", "#NAME?", "#NULL!", "#NUM!",
    "#GETTING_DATA", "#SPILL!", "#CALC!", "#FIELD!", "#BLOCKED!", "#UNKNOWN!",
}


def check_formulas(workbook, data, sheet_path, values_rows):
    """Formulas whose result wasn't saved in the file (some tools don't save
    them) read as blank, which would quietly mean "no change". Find them
    and say so.

    Read from the sheet's XML in one pass. A formula cell whose result is
    an empty text value (t="str", Excel's result for =IF(A2="","",A2)) is
    a saved blank, which is fine; one with no value, or an empty value
    that isn't text, wasn't calculated."""
    from xml.etree.ElementTree import iterparse

    sheet = workbook.sheet(schema.ARTICLES)
    width = len(sheet.headers)
    last_row = len(values_rows)
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive, archive.open(sheet_path.lstrip("/")) as part:
            for _event, element in iterparse(part, events=("end",)):
                if not element.tag.endswith("}c") and element.tag != "c":
                    if element.tag.endswith("}row") or element.tag == "row":
                        element.clear()
                    continue
                children = {child.tag.rsplit("}", 1)[-1]: child for child in element}
                saved = "is" in children or (
                    "v" in children
                    # An empty result is saved only as text (t="str"):
                    # tools that never calculate (openpyxl) write an empty
                    # <v> on a number cell.
                    and ((children["v"].text or "") != "" or element.get("t") == "str")
                )
                if "f" in children and not saved:
                    row_number, column = cell_position(element.get("r") or "")
                    if 2 <= row_number <= last_row and 0 <= column < width:
                        workbook.add_problem(
                            "This cell has a formula whose result wasn't saved in the file. "
                            "Open the file in Excel or LibreOffice and save it, or type the "
                            "value in instead of the formula.",
                            sheet=schema.ARTICLES, row=row_number, column=sheet.headers[column],
                        )
    except Exception:
        return


def cell_position(reference):
    """("B12") → (12, 1): the row number and the 0-based column."""
    letters = "".join(ch for ch in reference if ch.isalpha()).upper()
    digits = "".join(ch for ch in reference if ch.isdigit())
    column = 0
    for letter in letters:
        column = column * 26 + (ord(letter) - 64)
    return (int(digits) if digits else 0), column - 1


def read_csv_into(workbook, data, filename):
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        line = data[: error.start].count(b"\n") + 1
        workbook.add_problem(
            "{} isn't saved as UTF-8, so some characters can't be read (the "
            "first is on line {}). {}".format(os.path.basename(filename), line, UTF8_HELP)
        )
        return

    if "\x00" in text:
        # Never meant (it's how some tools pad), and databases refuse it.
        text = text.replace("\x00", "")
    try:
        with csv_cell_limit():
            rows = bounded_rows(
                ([csv_unescape(value) for value in row] for row in csv.reader(io.StringIO(text, newline=""))),
                workbook, filename, check_width=True,
            )
    except csv.Error as error:
        if "field larger than field limit" in str(error):
            workbook.add_problem(TOO_LONG_CELL.format(os.path.basename(filename), MAX_CELL_CHARS))
            return
        workbook.add_problem(
            "{} couldn't be read as CSV ({}). Check it was saved as CSV UTF-8 "
            "(Comma delimited).".format(os.path.basename(filename), error)
        )
        return
    if rows is None:
        return
    if rows and len(rows[0]) == 1 and (";" in rows[0][0] or "\t" in rows[0][0]):
        separator = "semicolons" if ";" in rows[0][0] else "tabs"
        workbook.add_problem(
            "{} uses {} between columns. Save it as CSV UTF-8 (Comma "
            "delimited) and upload it again.".format(os.path.basename(filename), separator)
        )
        return
    add_sheet(workbook, schema.ARTICLES, rows)


# Text starting with one of these is run as a formula by Excel. Exports write
# it as text: XLSX cells are typed as strings, and CSV values get a leading
# apostrophe, which is taken off again on import.
FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r")


def csv_escape(value):
    # Text that really starts with ' and a formula character gets one more
    # ', so reading it back (which takes one off) gives it unchanged.
    if isinstance(value, str) and (
        value.startswith(FORMULA_STARTS)
        or (value.startswith("'") and value[1:].startswith(FORMULA_STARTS))
    ):
        return "'" + value
    return value


def csv_unescape(value):
    rest = value[1:]
    if value.startswith("'") and (
        rest.startswith(FORMULA_STARTS)
        or (rest.startswith("'") and rest[1:].startswith(FORMULA_STARTS))
    ):
        return rest
    return value


# Far more than any journal's columns. A row is read only this far, so a
# cell written at column XFD can't make every row 16,384 cells long.
MAX_COLUMNS = 500
TOO_WIDE = "{} has columns past column {}. Delete the empty columns at the right of the sheet and upload it again."
TOO_LONG = "{} has more than {} rows. Split it into smaller files, or ask your administrator to raise BATCH_MAX_ROWS."
TOO_MANY_CELLS = "{} has too many cells to read (more than {:,}). Delete any empty rows and columns that have stray content, or split it into smaller files."


def is_blank(value):
    return value is None or value == ""


def bounded_rows(rows, workbook, filename, check_width=False):
    """The rows, each cut after its last filled cell, read one at a time and
    stopped at the row and cell limits, so a small file can't take all the
    server's memory. None, with a problem, if the file is over a limit."""
    name = os.path.basename(filename)
    limit_rows, limit_cells = conf.max_rows(), conf.max_cells()
    kept = []
    cells = 0
    for index, row in enumerate(rows):
        row = list(row)
        if check_width and len(row) > MAX_COLUMNS:
            if any(not is_blank(value) for value in row[MAX_COLUMNS:]):
                workbook.add_problem(TOO_WIDE.format(name, MAX_COLUMNS))
                return None
            del row[MAX_COLUMNS:]
        while row and is_blank(row[-1]):
            row.pop()
        if index > limit_rows:
            # Past the limit (the header plus limit_rows): blank rows there
            # are ignored, but not for ever.
            if row:
                workbook.add_problem(TOO_LONG.format(name, limit_rows))
                return None
            if index > 2 * limit_rows:
                break
            continue
        if any(isinstance(value, str) and len(value) > MAX_CELL_CHARS for value in row):
            workbook.add_problem(TOO_LONG_CELL.format(name, MAX_CELL_CHARS))
            return None
        cells += len(row)
        if cells > limit_cells:
            workbook.add_problem(TOO_MANY_CELLS.format(name, limit_cells))
            return None
        kept.append(tuple(row))
    while kept and not kept[-1]:
        kept.pop()
    return kept


def add_sheet(workbook, sheet_name, rows):
    if not rows:
        workbook.add_problem("The {} sheet is empty.".format(sheet_name), sheet=sheet_name)
        return

    headers = [cell_text(value) for value in rows[0]]
    while headers and not headers[-1]:
        headers.pop()

    seen = {}
    for index, header in enumerate(headers):
        normalised = schema.normalise_header(header)
        if not normalised:
            continue
        if normalised in seen:
            workbook.add_problem(
                "The column {} appears twice. Delete one of them.".format(header),
                sheet=sheet_name, row=1, column=header,
            )
        seen[normalised] = index

    sheet = Sheet(name=sheet_name, headers=headers)
    normalised = [schema.normalise_header(header) if header else "" for header in headers]
    for number, values in enumerate(rows[1:], start=2):
        for index, value in enumerate(values[: len(headers)]):
            if isinstance(value, str) and value.strip() in EXCEL_ERRORS and headers[index]:
                workbook.add_problem(
                    "Excel shows an error ({}) in this cell. Fix the formula, or "
                    "type the value in.".format(value.strip()),
                    sheet=sheet_name, row=number, column=headers[index],
                )
                # Marked with the error so the old-format reader can read
                # the cell as blank (layout.blank_excel_errors).
                workbook.problems[-1]["excel_error"] = value.strip()
        # Only cells with something in them are kept: a missing cell reads
        # as blank, and big sheets are mostly empty cells.
        row = Row(
            number=number,
            values={
                normalised[index]: value
                for index, value in enumerate(values[: len(headers)])
                if normalised[index] and cell_text(value) != ""
            },
        )
        if row.values:
            sheet.rows.append(row)
    workbook.sheets[sheet_name] = sheet
    warn_far_rows(workbook, sheet)


# Rows this far below the one before them are probably a stray value, not
# an article.
FAR_GAP = 1000


def warn_far_rows(workbook, sheet):
    """Say when something sits far below the rest of the sheet: a value
    left at row 900,000 makes the sheet that long, so the check and the
    problems file go through every row down to it."""
    previous = 1
    for index, row in enumerate(sheet.rows):
        if row.number - previous > FAR_GAP:
            far = sheet.rows[index:]
            shown = ", ".join("{:,}".format(each.number) for each in far[:3])
            workbook.warnings.append(problem(
                "Rows {:,} to {:,} are empty, but row{} {}{} below them {} "
                "something in {}. If {} not an article, delete {} in Excel or "
                "LibreOffice (select the rows below your last article and "
                "delete them), so the sheet ends at your last article.".format(
                    previous + 1, row.number - 1,
                    "" if len(far) == 1 else "s", shown,
                    " and {:,} more".format(len(far) - 3) if len(far) > 3 else "",
                    "has" if len(far) == 1 else "have",
                    "it" if len(far) == 1 else "them",
                    "it's" if len(far) == 1 else "they're",
                    "it" if len(far) == 1 else "them",
                ),
                sheet=sheet.name,
            ))
            return
        previous = row.number


def read_zip(path):
    workbook = Workbook()
    if not zipfile.is_zipfile(path):
        workbook.add_problem(
            "The file you uploaded isn't a valid zip file. It may be damaged, "
            "or not finished downloading. Open it on your computer to check, "
            "then zip it again and upload that."
        )
        return workbook

    with zipfile.ZipFile(path) as archive:
        listed = archive.infolist()
        if len(listed) > MAX_ZIP_MEMBERS:
            workbook.add_problem(
                "The zip holds {:,} files, more than the {:,} we can read at once. Split "
                "them across several zips.".format(len(listed), MAX_ZIP_MEMBERS)
            )
            return workbook
        infos = [
            info for info in listed
            if not info.is_dir() and not ignorable_member(info.filename)
        ]
        unreadable = [info.filename for info in infos if not readable_member(info)]
        if unreadable:
            workbook.add_problem(
                "Some files in the zip are password-protected or compressed in a way we "
                "can't read ({}). Zip them again without a password, with your "
                "computer's built-in zip.".format(", ".join(unreadable[:5]))
            )
            return workbook
        unsafe = [info.filename for info in infos if not safe_member(info.filename)]
        if unsafe:
            workbook.add_problem(
                "The zip contains paths we can't accept: {}.".format(", ".join(unsafe[:5]))
            )
            return workbook
        total = sum(info.file_size for info in infos)
        if total > conf.max_unzipped_bytes():
            workbook.add_problem(
                "The zip's contents are {} MB, more than the {} MB allowed. Split "
                "the files across several uploads.".format(
                    total // (1024 * 1024), conf.max_unzipped_bytes() // (1024 * 1024),
                )
            )
            return workbook

        names = [info.filename for info in infos]
        sheets = sorted(
            (name for name in names if name.lower().endswith((".xlsx", ".csv"))),
            key=lambda name: (name.count("/"), name.lower()),
        )
        if not sheets:
            workbook.add_problem(
                "The zip doesn't contain a spreadsheet. Add your .xlsx or .csv "
                "file to it."
            )
            return workbook

        if len(sheets) == 1:
            sheet_member = sheets[0]
            workbook = read_member_sheet(archive, sheet_member)
            base = posixpath.dirname(sheet_member)
            for name in names:
                if name == sheet_member:
                    continue
                relative = posixpath.relpath(name, base) if base else name
                if not relative.startswith("../"):
                    workbook.members[relative] = name
        else:
            read, total, cells = [], 0, 0
            for member in sheets:
                member_book = read_member_sheet(archive, member)
                sheet = member_book.sheet(schema.ARTICLES)
                total += len(sheet.rows) if sheet else 0
                cells += sum(len(row.values) for row in sheet.rows) if sheet else 0
                read.append((member, member_book))
                if cells > conf.max_cells():
                    workbook.add_problem(
                        "The zip's spreadsheets have more than {:,} cells between them. "
                        "Split them across several zips.".format(conf.max_cells())
                    )
                    return workbook
                if total > conf.max_rows():
                    # Each file is within the limit, but together they're
                    # not: stop before reading the rest.
                    workbook.add_problem(
                        "The zip's spreadsheets have more than {} rows between them. Split them "
                        "across several zips.".format(conf.max_rows())
                    )
                    return workbook
            workbook = merge_sheets(read)

    workbook.zip_path = path
    for name in names:
        if name not in sheets:
            workbook.root_members[name] = name
    return workbook


def read_member_sheet(archive, member):
    """One spreadsheet in a zip, read into a Workbook of its own."""
    if archive.getinfo(member).file_size > conf.max_sheet_bytes():
        return too_big(posixpath.basename(member))
    try:
        data = archive.read(member)
    except ZIP_READ_ERRORS:
        workbook = Workbook(format=CSV)
        workbook.add_problem(
            "{} is damaged inside the zip and couldn't be read. Zip the files again "
            "and upload that.".format(posixpath.basename(member))
        )
        return workbook
    if member.lower().endswith(".xlsx"):
        return read_xlsx(data, posixpath.basename(member))
    workbook = Workbook(format=CSV)
    read_csv_into(workbook, data, member)
    return workbook


# A zip's directory is read whole: this bounds its memory.
MAX_ZIP_MEMBERS = 100000
READABLE_COMPRESSION = {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA}


def zip_read_errors():
    import zlib

    return (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError, OSError)


ZIP_READ_ERRORS = zip_read_errors()


def readable_member(info):
    """Not encrypted, and compressed with a method Python can read
    (Windows writes Deflate64 for big zips, 7-Zip can write PPMd)."""
    return not (info.flag_bits & 0x1) and info.compress_type in READABLE_COMPRESSION


def merge_sheets(read):
    """Several spreadsheets as one: their rows one after another, each
    remembering its file. Columns are all the columns any of them has.

    new- labels only have to be unique within a file. If two files use the
    same one (both start at new-1, say), every new- label is given its
    file's name, e.g. new-1974-1, so they stay separate articles."""
    merged = Workbook(format=CSV)
    merged.row_sources = [member for member, _workbook in read]
    if any(member.lower().endswith(".xlsx") for member in merged.row_sources):
        merged.format = XLSX
    headers, seen = [], set()
    sheets = []
    for member, workbook in read:
        for entry in workbook.warnings:
            merged.warnings.append(dict(entry, message="{}: {}".format(member, entry["message"])))
        for entry in workbook.problems:
            # Reading problems are about that file: point at it, not at a
            # row of the combined sheet.
            entry = dict(entry, message="{}: {}".format(member, entry["message"]))
            if entry.get("row"):
                entry.update(file=member, file_row=entry["row"], row=None)
            merged.problems.append(entry)
        sheet = workbook.sheet(schema.ARTICLES)
        if sheet is None:
            continue
        sheets.append((member, sheet))
        for header in sheet.headers:
            if header and schema.normalise_header(header) not in seen:
                seen.add(schema.normalise_header(header))
                headers.append(header)

    key_header = schema.normalise_header("Janeway ID")
    files_by_label = {}
    for member, sheet in sheets:
        for row in sheet.rows:
            text = cell_text(row.values.get(key_header)).strip().lower()
            if text.startswith("new-"):
                files_by_label.setdefault(text, set()).add(member)
    rename = any(len(files) > 1 for files in files_by_label.values())
    stems = file_labels([member for member, _sheet in sheets]) if rename else {}

    rows = []
    number = 1
    for member, sheet in sheets:
        for row in sheet.rows:
            number += 1
            values = dict(row.values)
            text = cell_text(values.get(key_header)).strip()
            if rename and text.lower().startswith("new-"):
                values[key_header] = renamed_label(stems[member], text[4:])
            rows.append(Row(
                number=number, values=values, source=member, source_row=row.number,
                base=posixpath.dirname(member),
            ))
    merged.sheets[schema.ARTICLES] = Sheet(name=schema.ARTICLES, headers=headers, rows=rows)
    return merged


def renamed_label(stem, label):
    """new-<file>-<label>, kept within the 100 characters a job item's key
    holds (cut short, it couldn't be matched to its article after the
    apply). A long one keeps its start and a digest of the whole."""
    import hashlib

    renamed = "new-{}-{}".format(stem, label)
    if len(renamed) <= 100:
        return renamed
    return "{}-{}".format(renamed[:89], hashlib.sha1(renamed.encode("utf-8")).hexdigest()[:10])


def file_labels(members):
    """A short label for each file, for new- labels: the part of its name
    that differs from the others (e.g. 1974 for ...-1974.csv), else its
    whole name, made safe for a label."""
    import re

    stems = [posixpath.splitext(posixpath.basename(member))[0] for member in members]
    # Common parts are trimmed at a separator, so "...-1974" and "...-1982"
    # give 1974 and 1982, not 74 and 82.
    prefix = os.path.commonprefix(stems)
    prefix = prefix[: max(prefix.rfind(c) for c in "-_ .") + 1]
    suffix = os.path.commonprefix([stem[::-1] for stem in stems])[::-1]
    cuts = [suffix.find(c) for c in "-_ ." if c in suffix]
    suffix = suffix[min(cuts):] if cuts else ""
    labels = {}
    for member, stem in zip(members, stems, strict=True):
        core = stem[len(prefix): len(stem) - len(suffix) if suffix else None] or stem
        label = re.sub(r"[^\w.\-]+", "-", core).strip("-") or stem
        labels[member] = label[:40]
    if len(set(labels.values())) < len(labels):
        # Not distinct: number them instead.
        labels = {member: "file{}".format(index) for index, member in enumerate(members, start=1)}
    return labels


def ignorable_member(name):
    """Files that operating systems and Office add to zips: macOS resource
    forks (__MACOSX/ and ._ files), Office lock files, folder thumbnails."""
    base = posixpath.basename(name)
    return (
        name.startswith("__MACOSX/")
        or base.startswith(("~$", "._"))
        or base in (".DS_Store", "Thumbs.db", "desktop.ini")
    )


def safe_member(name):
    if name.startswith("/") or "\\" in name:
        return False
    return ".." not in name.split("/")


# Writing


def choice_lists(journal):
    """The allowed values for each CHOICE column, for the template's drop-downs."""
    from core import models as core_models
    from submission import models as submission_models

    from plugins.batch import values

    return {
        "sections": [section.name for section in values.journal_sections(journal)],
        "licences": [licence.short_name for licence in values.journal_licences(journal)],
        "languages": [label for _code, label in submission_models.LANGUAGE_CHOICES],
        "stages": [label for _code, label in values.import_stage_choices()],
        "countries": list(core_models.Country.objects.values_list("code", flat=True)),
    }


def write_xlsx(path, sheets, columns_by_sheet=None, lists=None, instructions=None,
               problems=None):
    """Write sheets as an XLSX workbook.

    :param sheets: {sheet name: list of rows}, each row a list of values in
        the order of that sheet's headers.
    :param columns_by_sheet: {sheet name: [Column]} for headers, notes,
        widths and drop-downs. Without it, sheets must be
        {sheet name: (headers, rows)}.
    :param lists: {choice list name: [values]} for drop-downs.
    :param instructions: lines for a "How to use" sheet at the front.
    :param problems: {(sheet name, row number): {header: message}} to
        highlight cells and add a Problems column.
    """
    import openpyxl
    from openpyxl.comments import Comment
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation

    book = openpyxl.Workbook()
    book.remove(book.active)
    header_font = Font(bold=True)
    header_fill = PatternFill("solid", fgColor="DDEBF7")
    read_only_fill = PatternFill("solid", fgColor="EEEEEE")
    problem_fill = PatternFill("solid", fgColor="F8CBAD")
    problems = problems or {}

    if instructions:
        ws = book.create_sheet(INSTRUCTIONS_SHEET)
        ws.column_dimensions["A"].width = 110
        for line in instructions:
            ws.append([line])
            cell = ws.cell(row=ws.max_row, column=1)
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            if line and not line.startswith(" ") and line.endswith(":"):
                cell.font = header_font
        ws.cell(row=1, column=1).font = Font(bold=True, size=14)

    list_ranges = {}
    for index, (name, values) in enumerate(sorted((lists or {}).items()), start=1):
        if values:
            letter = get_column_letter(index)
            list_ranges[name] = "'{}'!${}$2:${}${}".format(
                LISTS_SHEET, letter, letter, len(values) + 1,
            )

    for sheet_name, content in sheets.items():
        if columns_by_sheet:
            columns = columns_by_sheet[sheet_name]
            headers = [column.header for column in columns]
            rows = content
        else:
            columns = None
            headers, rows = content

        sheet_problems = {
            number: cells for (name, number), cells in problems.items()
            if name == sheet_name
        }
        if sheet_problems:
            headers = list(headers) + [PROBLEMS_HEADER]

        ws = book.create_sheet(sheet_name)
        ws.append(headers)
        ws.freeze_panes = "B2"
        for index, header in enumerate(headers, start=1):
            cell = ws.cell(row=1, column=index)
            if isinstance(header, str) and header.startswith("="):
                # A custom field's name is text, never a live formula.
                cell.data_type = "s"
            cell.font = header_font
            cell.fill = header_fill
            column = columns[index - 1] if columns and index <= len(columns) else None
            letter = get_column_letter(index)
            ws.column_dimensions[letter].width = column.width if column else 30
            if column:
                note = column.help or ""
                if column.example:
                    note = "{}\nExample: {}".format(note, column.example).strip()
                if note:
                    cell.comment = Comment(note, "Janeway", width=320, height=140)
                if column.read_only:
                    cell.fill = read_only_fill
                if column.kind in (schema.KEY, schema.INTEGER, schema.TEXT):
                    # Keep IDs and numbers as text so Excel can't reformat them.
                    ws.column_dimensions[letter].number_format = "@"
                validation_source = None
                if column.kind == schema.YES_NO:
                    validation_source = '"Y,N"'
                elif column.choice_list and column.choice_list in list_ranges:
                    validation_source = "={}".format(list_ranges[column.choice_list])
                if validation_source:
                    validation = DataValidation(
                        type="list",
                        formula1=validation_source,
                        allow_blank=True,
                        showErrorMessage=False,
                    )
                    # The whole column, so rows added later get it too.
                    validation.add("{0}2:{0}1048576".format(letter))
                    ws.add_data_validation(validation)

        for row_index, values in enumerate(rows, start=2):
            row_problems = sheet_problems.get(row_index, {})
            values = list(values)
            if not values and not row_problems:
                continue
            if sheet_problems:
                values = values + [" ".join(row_problems.values())]
            for index, value in enumerate(values, start=1):
                header = headers[index - 1]
                if (value is None or value == "") and header not in row_problems:
                    # No cell for an empty value: most cells of a big sheet
                    # are empty, and each one costs memory and file size.
                    continue
                if isinstance(value, str):
                    value = ILLEGAL_CHARACTERS_RE.sub("", value)
                cell = ws.cell(row=row_index, column=index, value=value)
                if isinstance(value, str) and value.startswith("="):
                    # Never a live formula: exported text is the submitter's.
                    cell.data_type = "s"
                if header in row_problems:
                    cell.fill = problem_fill
                    cell.comment = Comment(row_problems[header], "Janeway", width=320, height=100)
                elif header == PROBLEMS_HEADER and row_problems:
                    cell.fill = problem_fill
            if row_problems.get(""):
                ws.cell(row=row_index, column=1).fill = problem_fill

    if lists:
        lists_ws = book.create_sheet(LISTS_SHEET)
        for index, (name, values) in enumerate(sorted(lists.items()), start=1):
            lists_ws.cell(row=1, column=index, value=name).font = header_font
            for row_index, value in enumerate(values, start=2):
                cell = lists_ws.cell(row=row_index, column=index, value=value)
                if isinstance(value, str) and value.startswith("="):
                    cell.data_type = "s"
        lists_ws.sheet_state = "hidden"

    book.save(path)


def write_csv(path_or_file, headers, rows, problems=None):
    """Write one sheet as UTF-8 CSV, with a byte order mark so Excel reads it
    as UTF-8."""
    if problems:
        headers = list(headers) + [PROBLEMS_HEADER]
    own = isinstance(path_or_file, str)
    f = open(path_or_file, "w", encoding="utf-8-sig", newline="") if own else path_or_file
    try:
        writer = csv.writer(f)
        writer.writerow([csv_escape(header) for header in headers])
        for row_number, values in enumerate(rows, start=2):
            values = list(values)
            if not values and row_number not in (problems or {}):
                # An empty row as an empty line, keeping the rows below on
                # their own row numbers.
                writer.writerow([])
                continue
            if problems:
                values = values + [" ".join(problems.get(row_number, {}).values())]
            writer.writerow(["" if value is None else csv_escape(value) for value in values])
    finally:
        if own:
            f.close()
