"""The columns of the batch spreadsheet.

This is the single definition of the format. The export writes these
columns, the template documents them and the import reads them, so a file
exported from Janeway can be edited and imported straight back.

There is one sheet, laid out as in the old imports plugin. An article's
first row holds its fields and its first author. Each further author goes on
a row of its own below, with the same Janeway ID (or a blank one) and only the
author columns filled in.

On import, a blank cell means "leave this as it is". To empty a field, write
[clear] in the cell.
"""

from dataclasses import dataclass, field
from typing import Optional

ARTICLES = "Articles"
SHEETS = (ARTICLES,)

# Which part of the row a column belongs to.
ARTICLE = "article"
AUTHOR = "author"

CLEAR = "[clear]"

# Kinds of value, which decide how a cell is read and what the template
# says about it.
TEXT = "text"
HTML = "html"
INTEGER = "integer"
DATE = "date"
YES_NO = "yes_no"
CHOICE = "choice"
LIST = "list"
FILE = "file"
FILES = "files"
KEY = "key"

KEYWORD_SEPARATOR = ","
FILE_SEPARATOR = ";"

IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".tif", ".tiff", ".bmp")

GALLEY_TYPES = {
    # column header: (galley type, label, accepted extensions)
    "PDF galley": ("pdf", "PDF", (".pdf",)),
    "XML galley": ("xml", "XML", (".xml",)),
    "HTML galley": ("html", "HTML", (".html", ".htm")),
    "EPUB galley": ("epub", "EPUB", (".epub",)),
}


@dataclass
class Column:
    header: str
    group: str
    kind: str
    help: str
    example: str = ""
    clearable: bool = True
    width: int = 18
    # For CHOICE columns: the name of the list of allowed values, filled in
    # per journal by spreadsheets.choice_lists().
    choice_list: Optional[str] = None
    # Shown in the template but never read on import.
    read_only: bool = False
    # For LIST and FILES columns.
    separator: str = FILE_SEPARATOR
    custom_field: Optional[object] = field(default=None, repr=False)

    @property
    def normalised(self):
        return normalise_header(self.header)

    @property
    def is_author(self):
        return self.group == AUTHOR


def normalise_header(header):
    return " ".join(str(header or "").split()).lower()


JANEWAY_ID_HELP = (
    "The article's Janeway ID. Leave it blank to add a new article. An "
    "article's further authors go on the rows below it, with Janeway ID and "
    "Article title blank."
)

ARTICLE_COLUMNS = [
    Column(
        "Janeway ID", ARTICLE, KEY, JANEWAY_ID_HELP,
        example="123", clearable=False, width=12,
    ),
    Column(
        "Article title", ARTICLE, HTML, "Required for a new article.",
        example="On the Origin of Species", clearable=False, width=40,
    ),
    Column("Article abstract", ARTICLE, HTML, "HTML is allowed.", width=50),
    Column(
        "Keywords", ARTICLE, LIST,
        "Separate keywords with commas. They keep the order you give.",
        example="history, science, evolution", width=30,
        separator=KEYWORD_SEPARATOR,
    ),
    Column("Rights", ARTICLE, HTML, "The article's copyright or rights statement. Can be HTML.", width=30),
    Column(
        "Licence", ARTICLE, CHOICE,
        "One of the journal's licences, by short name, name or URL.",
        example="CC BY 4.0", choice_list="licences",
    ),
    Column(
        "Language", ARTICLE, CHOICE,
        "The language's name or its three-letter code.",
        example="English", choice_list="languages",
    ),
    Column(
        "Peer reviewed (Y/N)", ARTICLE, YES_NO, "",
        example="Y", clearable=False, width=10,
    ),
]

AUTHOR_COLUMNS = [
    Column("Author salutation", AUTHOR, TEXT, "e.g. Dr or Prof.", width=10),
    Column("Author given name", AUTHOR, TEXT, "", example="Charles"),
    Column("Author middle name", AUTHOR, TEXT, "The author's middle name or initial.", "J."),
    Column(
        "Author surname", AUTHOR, TEXT,
        "Required for a new author unless it is corporate.",
        example="Darwin",
    ),
    Column("Author suffix", AUTHOR, TEXT, "e.g. Jr or III.", width=10),
    Column(
        "Author email", AUTHOR, TEXT,
        "If a Janeway account has this email, the author is linked to it.",
        example="c.darwin@example.org", width=24,
    ),
    Column(
        "Author ORCID", AUTHOR, TEXT, "The ORCID iD or its https://orcid.org/ link.",
        example="0000-0002-1825-0097", width=20,
    ),
    Column(
        "Author institution", AUTHOR, TEXT,
        "The author's main affiliation. For a corporate author, this is its "
        "name. [clear] removes the affiliation.",
        example="University of Cambridge", width=24,
    ),
    Column("Author department", AUTHOR, TEXT, "The department within the Author institution. Needs an institution.", width=20),
    Column("Author biography", AUTHOR, HTML, "A short biography, shown with the article. Can be HTML.", width=30),
    Column(
        "Author is primary (Y/N)", AUTHOR, YES_NO,
        "Y for the article's corresponding author. If no Janeway account has "
        "the email given, they aren't made the corresponding author, with a "
        "warning.",
        example="Y", clearable=False, width=10,
    ),
    Column(
        "Author is corporate (Y/N)", AUTHOR, YES_NO,
        "Y if the author is an organisation.",
        example="N", clearable=False, width=10,
    ),
]

PUBLICATION_COLUMNS = [
    Column(
        "DOI", ARTICLE, TEXT,
        "The bare DOI or a https://doi.org/ link.",
        example="10.1234/abcd.123", width=24,
    ),
    Column(
        "DOI (URL form)", ARTICLE, TEXT,
        "Written by the export for convenience. Ignored on import: change "
        "the DOI column instead.",
        clearable=False, width=24, read_only=True,
    ),
    Column(
        "Date accepted", ARTICLE, DATE,
        "YYYY-MM-DD, or YYYY-MM-DD HH:MM in Janeway's time zone.",
        example="2024-03-01",
    ),
    Column(
        "Date published", ARTICLE, DATE,
        "YYYY-MM-DD, or YYYY-MM-DD HH:MM in Janeway's time zone. "
        "Required when the stage is Published.",
        example="2024-05-01",
    ),
    Column("Article number", ARTICLE, INTEGER, "A whole number: the article's number, for journals that number articles instead of pages.", "12", width=10),
    Column("First page", ARTICLE, INTEGER, "", example="1", width=10),
    Column("Last page", ARTICLE, INTEGER, "", example="20", width=10),
    Column(
        "Page numbers (custom)", ARTICLE, TEXT,
        "Replaces the first and last page when displayed, e.g. i-xii.",
    ),
    Column("Competing interests", ARTICLE, HTML, "The article's competing interests statement. Can be HTML.", width=30),
    Column(
        "Article section", ARTICLE, CHOICE,
        "One of the journal's sections. A name the journal doesn't have is "
        "created when the file is applied, with a warning. Required for a new "
        "article unless the journal has only one section.",
        example="Articles", clearable=False, choice_list="sections",
    ),
    Column(
        "Stage", ARTICLE, CHOICE,
        "For new articles only. Leave blank for Unassigned. To move an "
        "existing article, use the workflow.",
        example="Published", clearable=False, choice_list="stages",
    ),
    Column(
        "File import identifier", ARTICLE, TEXT,
        "Written by the export (the article's Janeway ID), as the old imports "
        "plugin did. Ignored on import: give galley files in PDF URI or the "
        "galley columns instead.",
        clearable=False, width=12, read_only=True,
    ),
    Column(
        "Journal code", ARTICLE, TEXT,
        "Optional. If given, it must be this journal's code, which guards "
        "against uploading a file to the wrong journal.",
        clearable=False, width=10,
    ),
    Column(
        "Journal title override", ARTICLE, TEXT,
        "Shown instead of the journal's name for this article.",
    ),
    Column("ISSN override", ARTICLE, TEXT, "An ISSN to show for this article instead of the journal's.", "1234-5678", width=12),
    Column(
        "Volume number", ARTICLE, INTEGER,
        "With Issue number, puts the article in that issue, which is created "
        "if it doesn't exist. Write [clear] to take the article out of its "
        "issue.",
        example="12", width=10,
    ),
    Column("Issue number", ARTICLE, TEXT, "", example="2", width=10),
    Column(
        "Issue title", ARTICLE, TEXT,
        "Picks between issues with the same number, and names an issue this "
        "import creates.",
    ),
    Column(
        "Issue pub date", ARTICLE, DATE,
        "Only used when the issue is created by this import.",
        example="2024-05-01",
    ),
    Column(
        "PDF URI", ARTICLE, TEXT,
        "The article's PDF: the path of a file in the zip you upload, read "
        "from the spreadsheet's folder, with or without .pdf. Used when PDF "
        "galley is empty. Web addresses aren't fetched.",
        example="files/123/article.pdf", clearable=False, width=24,
    ),
]

def article_for(label):
    """ "a" or "an" before a file type's name: an XML, an HTML, a PDF."""
    return "an" if label[:1].upper() in "AEFHILMNORSX" else "a"


GALLEY_COLUMNS = [
    Column(
        header, ARTICLE, FILE,
        "The path of {} {} file in the zip you upload, e.g. "
        "files/123/article.{}. If the article already has {} {} galley, its "
        "file is replaced and the old one is kept in its history.".format(
            article_for(label), label, extensions[0].lstrip("."), article_for(label), label,
        ),
        example="files/123/article{}".format(extensions[0]),
        clearable=False, width=24,
    )
    for header, (_type, label, extensions) in GALLEY_TYPES.items()
]

EXTRA_AUTHOR_COLUMNS = [
    Column(
        "Author ID", AUTHOR, INTEGER,
        "Identifies an existing author. Leave blank to add an author.",
        clearable=False, width=10,
    ),
    Column(
        "Author ROR", AUTHOR, TEXT,
        "The institution's ROR ID or its https://ror.org/ link. When given, it "
        "sets the affiliation (and its country), and Author institution is "
        "just for reading. The organisation must be in Janeway's ROR data.",
        example="https://ror.org/013meh722", clearable=False, width=22,
    ),
    Column(
        "Author country", AUTHOR, CHOICE,
        "The institution's country, by name or two-letter code.",
        example="GB", choice_list="countries", width=12,
    ),
]

EXTRA_ARTICLE_COLUMNS = [
    Column("Total pages", ARTICLE, INTEGER, "", example="20", width=10),
]

GALLEY_IMAGES_COLUMN = Column(
    "Galley images", ARTICLE, FILES,
    "Images for the XML and HTML galleys: paths in the zip separated by "
    "semicolons, or a folder ending in /. An image with the same name as an "
    "existing one replaces it.",
    example="files/123/images/", clearable=False, width=24,
)

AUTHOR_ROWS_HELP = (
    "An article's first row holds its first author. Put each further author "
    "on a row of its own below, with Janeway ID and Article title blank and "
    "only the author columns filled in. The rows are the article's complete "
    "author list, in order: an existing author who isn't listed is removed. "
    "If no row of an article has anything in the author columns, its authors "
    "are left as they are."
)


def columns(journal):
    """Every column of the sheet for a journal, in order, including its
    custom fields.

    First the old imports plugin's columns, in its order, then the
    journal's custom fields, then the columns this plugin adds. Columns are
    read by header, never by position."""
    result = ARTICLE_COLUMNS + AUTHOR_COLUMNS + PUBLICATION_COLUMNS
    extras = EXTRA_AUTHOR_COLUMNS + EXTRA_ARTICLE_COLUMNS + [DELETED_FIELDS_COLUMN]
    files = GALLEY_COLUMNS + [GALLEY_IMAGES_COLUMN]
    taken = {column.normalised for column in result + extras + files}
    taken.add(normalise_header("Problems"))
    fields = list(custom_fields(journal))
    counts = {}
    for custom in fields:
        name = normalise_header(" ".join(str(custom.name).split()) or "Custom field")
        counts[name] = counts.get(name, 0) + 1
    for custom in fields:
        # Field names aren't unique, and could match a standard column, so
        # every custom field gets a header of its own: its name if that's
        # free, otherwise its name and id. A name two fields share gets the
        # id on both, so reordering the fields can't swap their answers.
        header = " ".join(str(custom.name).split()) or "Custom field"
        if normalise_header(header) in taken or counts[normalise_header(header)] > 1:
            header = "{} (custom field {})".format(header, custom.pk)
        taken.add(normalise_header(header))
        result.append(
            Column(
                header, ARTICLE, HTML,
                "A custom submission field for this journal.",
                width=24, custom_field=custom,
            )
        )
    return result + extras + files


# Written by the export only, as the old plugin's "Unknown Field" columns were.
DELETED_FIELDS_COLUMN = Column(
    "Answers to deleted custom fields", ARTICLE, TEXT,
    "Answers this article has to custom fields that have since been deleted, "
    "for reference. Ignored on import.",
    clearable=False, width=24, read_only=True,
)


def custom_fields(journal):
    from submission import models as submission_models

    return submission_models.Field.objects.filter(journal=journal).order_by(
        "order", "pk",
    )
