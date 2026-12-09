"""JATS import: each JATS XML file becomes an article row in the usual
spreadsheet layout, with the XML as its galley and its figures as galley
images. The rows then go through the normal article check, preview and
apply, so a JATS import is checked like any other.

The metadata is read the way the old imports plugin read it.
"""

import datetime
import html
import html.entities
import os
import posixpath
import re
import zipfile

from plugins.batch import conf, layout, schema, spreadsheets, values
from plugins.batch.spreadsheets import Workbook

HEADERS = [
    "Janeway ID", "Article title", "Article abstract", "Keywords", "Rights",
    "Licence", "Author given name", "Author surname", "Author email",
    "Author ORCID", "Author institution", "Author is primary (Y/N)", "DOI",
    "Date accepted", "Date published", "First page", "Last page",
    "Article section", "Stage", "Volume number", "Issue number",
    "PDF galley", "XML galley", "Galley images",
]
AUTHOR_HEADERS = {
    "Author given name", "Author surname", "Author email", "Author ORCID",
    "Author institution", "Author is primary (Y/N)",
}
IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".gif", ".tif", ".tiff", ".svg")
MAX_XML_BYTES = 50 * 1024 * 1024
MAX_PROLOG_BYTES = 64 * 1024
MAX_ENTITY_CHARS = 200
MAX_ENTITY_EXPANSION = 1024 * 1024
ENTITY_NAME = re.compile(rb"[A-Za-z_][\w.-]*")
ENTITY_REFERENCE = re.compile(rb"&(?P<name>[A-Za-z_][\w.-]*);")
XML_ENTITIES = {b"amp", b"lt", b"gt", b"quot", b"apos"}
TITLE_TAGS = {"italic": "i", "bold": "b", "sup": "sup", "sub": "sub"}
ABSTRACT_TAGS = dict(TITLE_TAGS, p="p")
# Footnote and cross-reference markers, which aren't part of the text.
SKIPPED_TAGS = {"xref", "fn", "title", "label"}


class NotJats(ValueError):
    """An XML file that isn't a JATS article, such as a manifest."""


def stage_choices():
    return values.import_stage_choices()


def default_stage():
    from submission import models as submission_models

    return submission_models.STAGE_PUBLISHED


def read_upload(path, original_filename, journal, options):
    """A Workbook of article rows made from an uploaded JATS file or zip."""
    workbook = Workbook(format=spreadsheets.CSV)
    name = original_filename.lower()
    if name.endswith(".xml"):
        wrapped = path + ".zip"
        if not os.path.exists(wrapped):
            with zipfile.ZipFile(wrapped, "w", zipfile.ZIP_DEFLATED) as archive:
                archive.write(path, arcname=os.path.basename(original_filename))
        path = wrapped
    elif not name.endswith(".zip"):
        workbook.add_problem(
            "Upload a JATS XML file, or a zip containing JATS XML files and their figures."
        )
        return workbook
    if not zipfile.is_zipfile(path):
        workbook.add_problem(
            "The file you uploaded isn't a valid zip file. It may be damaged. "
            "Open it on your computer to check, then zip it again and upload that."
        )
        return workbook

    with zipfile.ZipFile(path) as archive:
        infos = [
            info for info in archive.infolist()
            if not info.is_dir() and not spreadsheets.ignorable_member(info.filename)
        ]
        unsafe = [info.filename for info in infos if not spreadsheets.safe_member(info.filename)]
        if unsafe:
            workbook.add_problem("The zip contains paths we can't accept: {}.".format(", ".join(unsafe[:5])))
            return workbook
        if sum(info.file_size for info in infos) > conf.max_unzipped_bytes():
            workbook.add_problem(
                "The zip's contents are more than the {} MB allowed. Split the "
                "files across several uploads.".format(conf.max_unzipped_bytes() // (1024 * 1024))
            )
            return workbook
        names = [info.filename for info in infos]
        xml_members = sorted(n for n in names if n.lower().endswith(".xml"))
        if not xml_members:
            workbook.add_problem("The zip doesn't contain any JATS XML files.")
            return workbook

        stage = (options or {}).get("stage") or default_stage()
        rows = [list(HEADERS)]
        articles = 0
        skipped = []
        index = NameIndex(names)
        for member in xml_members:
            if archive.getinfo(member).file_size > MAX_XML_BYTES:
                workbook.add_problem("{} is larger than the {} MB a JATS file can be.".format(
                    member, MAX_XML_BYTES // (1024 * 1024)))
                continue
            try:
                meta = parse(archive.read(member))
            except NotJats as error:
                skipped.append((member, error))
                continue
            except ValueError as error:
                workbook.add_problem("{}: {}".format(member, error))
                continue
            articles += 1
            meta["file_date"] = datetime.date(*archive.getinfo(member).date_time[:3])
            rows.extend(rows_for(workbook, meta, member, index, journal, stage, len(xml_members)))
        if articles:
            for member, error in skipped:
                workbook.warnings.append(spreadsheets.problem("{} was skipped: {}".format(member, error)))
        elif not workbook.problems:
            for member, error in skipped:
                workbook.add_problem("{}: {}".format(member, error))

    if workbook.problems:
        return workbook
    rows = spreadsheets.bounded_rows(rows, workbook, original_filename)
    if rows is None:
        return workbook
    workbook.zip_path = path
    for member in names:
        workbook.members[member] = member
        workbook.root_members[member] = member
    spreadsheets.add_sheet(workbook, schema.ARTICLES, rows)
    layout.convert(workbook)
    return workbook


class NameIndex:
    """The zip's file names, indexed by folder once rather than scanned for
    every XML file."""

    def __init__(self, names):
        self.names = names
        self.lowered = {}
        self.by_folder = {}
        self.by_grandparent = {}
        for name in names:
            self.lowered.setdefault(name.lower(), name)
            parent = posixpath.dirname(name)
            self.by_folder.setdefault(parent, []).append(name)
            if parent:
                self.by_grandparent.setdefault(posixpath.dirname(parent), []).append(name)

    def in_folder(self, folder):
        return self.by_folder.get(folder, [])

    def nearby(self, folder):
        """{basename lowercased: path} for files in the folder and the
        folders directly inside it (figures/, say), as the old reader
        looked."""
        found = {}
        for name in self.in_folder(folder) + self.by_grandparent.get(folder, []):
            found.setdefault(posixpath.basename(name).lower(), name)
        return found


def rows_for(workbook, meta, member, index, journal, stage, xml_count):
    article = existing_article(journal, meta)
    folder = posixpath.dirname(member)
    published = meta["date_published"]
    if published is None and article is None:
        # The file's date in the zip, not today's, so checking and applying
        # on different days give the same rows.
        published = meta.get("file_date") or datetime.date.today()
        workbook.warnings.append(spreadsheets.problem(
            "{} has no publication date, so the date of the file itself ({}) "
            "is used. Change it in Janeway if it's wrong.".format(member, published.isoformat()),
        ))
    for message in meta.get("notes") or []:
        workbook.warnings.append(spreadsheets.problem("{}: {}".format(member, message)))
    licence = licence_for(journal, meta["license_url"])
    if meta["license_url"] and not licence:
        workbook.warnings.append(spreadsheets.problem(
            "{}: its licence {} doesn't match any of the journal's licences, so none is set.".format(
                member, meta["license_url"]),
        ))
    row = {header: "" for header in HEADERS}
    row.update({
        "Janeway ID": str(article.pk) if article else "",
        "Article title": meta["title"],
        "Article abstract": meta["abstract"],
        "Keywords": values.join_keywords(sorted(meta["keywords"])),
        "Rights": meta["rights"] or "",
        "Licence": licence,
        "DOI": meta["doi"] or "",
        "Date accepted": iso(meta["date_accepted"]),
        "Date published": iso(published),
        "First page": meta["first_page"] or "",
        "Last page": meta["last_page"] or "",
        "Article section": section_for(journal, meta["section"]),
        "Stage": stage if not article else "",
        "Volume number": meta["volume"] or "",
        "Issue number": meta["issue"] or "",
        "XML galley": member,
    })
    here = index.in_folder(folder)
    pdfs = [n for n in here if n.lower().endswith(".pdf")]
    stem = posixpath.splitext(member)[0].lower()
    same_name = [n for n in pdfs if posixpath.splitext(n)[0].lower() == stem]
    if same_name:
        row["PDF galley"] = same_name[0]
    elif len(pdfs) == 1 and len([n for n in here if n.lower().endswith(".xml")]) == 1:
        row["PDF galley"] = pdfs[0]

    images = []
    nearby = index.nearby(folder)
    for href in meta["images"]:
        found = find_image(href, folder, index.lowered, nearby)
        if found is None:
            workbook.warnings.append(spreadsheets.problem(
                "{} uses the image {}, which isn't in the zip, so the XML galley "
                "will show it as missing.".format(member, href),
            ))
        elif not found.lower().endswith(schema.IMAGE_EXTENSIONS):
            workbook.warnings.append(spreadsheets.problem(
                "{} uses {} as a figure, which isn't an image, so it isn't added to the "
                "galley.".format(member, found),
            ))
        elif found not in images:
            images.append(found)
    row["Galley images"] = "; ".join(images)

    authors = meta["authors"] or [{}]
    result = []
    # The planner allows one corresponding author: the first one marked.
    primary = next((index for index, author in enumerate(authors) if author.get("correspondence")), None)
    for index, author in enumerate(authors):
        line = dict(row) if index == 0 else {header: "" for header in HEADERS}
        if author:
            line.update({
                "Author given name": author.get("first_name", ""),
                "Author surname": author.get("last_name", ""),
                "Author email": author.get("email", ""),
                "Author ORCID": author.get("orcid", ""),
                "Author institution": author.get("institution") or "",
                "Author is primary (Y/N)": "Y" if index == primary else "",
            })
        result.append([line[header] for header in HEADERS])
    return result


def find_image(href, folder, lowered, nearby):
    target = posixpath.normpath(posixpath.join(folder, href)) if folder else posixpath.normpath(href)
    for candidate in [target] + [target + extension for extension in IMAGE_EXTENSIONS]:
        if candidate.lower() in lowered:
            return lowered[candidate.lower()]
    base = posixpath.basename(href).lower()
    for candidate in [base] + [base + extension for extension in IMAGE_EXTENSIONS]:
        if candidate in nearby:
            return nearby[candidate]
    return None


def existing_article(journal, meta):
    from identifiers import models as identifier_models

    if not meta["doi"]:
        return None
    try:
        doi = values.parse_doi(meta["doi"])
    except values.Invalid:
        return None
    found = identifier_models.Identifier.objects.filter(
        id_type="doi", identifier__iexact=doi, article__journal=journal,
    ).select_related("article").first()
    return found.article if found else None


def licence_for(journal, url):
    from submission import models as submission_models

    if not url:
        return ""
    wanted = url.rstrip("/").replace("http://", "https://").lower()
    for licence in submission_models.Licence.objects.filter(journal=journal):
        if licence.url and licence.url.rstrip("/").replace("http://", "https://").lower() == wanted:
            return licence.short_name
    return ""


def section_for(journal, article_type):
    from submission import models as submission_models

    if not article_type:
        return ""
    readable = article_type.replace("-", " ").replace("_", " ").strip().capitalize()
    for section in submission_models.Section.objects.filter(journal=journal):
        if section.name and section.name.lower() in (article_type.lower(), readable.lower()):
            return section.name
    return readable


def iso(value):
    return value.isoformat() if value else ""


# Reading the XML


def find_doctype(data):
    """(start, end, internal subset) of the DOCTYPE, or None. Only the
    prolog is read, up to the root element and at most MAX_PROLOG_BYTES,
    in one pass, so a crafted file can't make it slow."""
    limit = min(len(data), MAX_PROLOG_BYTES)
    position = 0
    while True:
        start = data.find(b"<", position, limit)
        if start < 0:
            if len(data) > MAX_PROLOG_BYTES:
                raise ValueError("its root element doesn't start in the first {} KB.".format(
                    MAX_PROLOG_BYTES // 1024))
            return None
        if data.startswith(b"<?", start):
            end = data.find(b"?>", start + 2, limit)
        elif data.startswith(b"<!--", start):
            end = data.find(b"-->", start + 4, limit)
        elif data[start:start + 9].upper() == b"<!DOCTYPE":
            return scan_doctype(data, start, limit)
        else:
            return None
        if end < 0:
            raise ValueError("its prolog isn't closed in the first {} KB.".format(MAX_PROLOG_BYTES // 1024))
        position = end + 2


def scan_doctype(data, start, limit):
    position = start + 9
    quote = None
    subset_start = subset_end = None
    while position < limit:
        char = data[position:position + 1]
        if quote:
            if char == quote:
                quote = None
        elif subset_start is not None and subset_end is None:
            if data.startswith(b"<!--", position):
                end = data.find(b"-->", position + 4, limit)
                if end < 0:
                    break
                position = end + 3
                continue
            if char in (b'"', b"'"):
                quote = char
            elif char == b"]":
                subset_end = position
        elif char in (b'"', b"'"):
            quote = char
        elif char == b"[" and subset_start is None:
            subset_start = position + 1
        elif char == b">":
            subset = data[subset_start:subset_end] if subset_start is not None and subset_end else b""
            return start, position + 1, subset
        position += 1
    raise ValueError("its DOCTYPE isn't closed in the first {} KB.".format(MAX_PROLOG_BYTES // 1024))


def entity_declarations(subset):
    """{name: value} for the general entities declared with a literal
    value, read in one pass. Raises ValueError for a value over
    MAX_ENTITY_CHARS."""
    declared = {}
    position = 0
    while True:
        start = subset.find(b"<!ENTITY", position)
        if start < 0:
            return declared
        position = start + 8
        rest = subset[position:position + 1]
        if not rest.isspace():
            continue
        while subset[position:position + 1].isspace():
            position += 1
        name = ENTITY_NAME.match(subset, position)
        if name is None:
            # A parameter entity (%) or something else: not used.
            continue
        position = name.end()
        while subset[position:position + 1].isspace():
            position += 1
        quote = subset[position:position + 1]
        if quote not in (b'"', b"'"):
            continue
        end = subset.find(quote, position + 1)
        if end < 0:
            return declared
        value = subset[position + 1:end]
        if len(value) > MAX_ENTITY_CHARS:
            raise ValueError("it declares the entity {} with a value longer than {} characters.".format(
                name.group(0).decode("ascii", "replace"), MAX_ENTITY_CHARS))
        declared.setdefault(name.group(0), value)
        position = end + 1


def prepare_xml(data):
    """The XML without its DOCTYPE, with the entities it declares and HTML's
    named entities (&nbsp;, &mdash;) written as character references. A
    DOCTYPE with declarations makes the parser drop the document, and an
    undefined entity is silently lost. External entities are never
    fetched: only entities declared with a short literal value are used,
    their values aren't expanded further, and the expansion is capped."""
    declared = {}
    found = find_doctype(data)
    if found:
        start, end, subset = found
        declared = entity_declarations(subset)
        data = data[:start] + data[end:]
    expanded = [0]

    def replace(found):
        name = found.group("name")
        if name in XML_ENTITIES:
            return found.group(0)
        if name in declared:
            expanded[0] += len(declared[name])
            if expanded[0] > MAX_ENTITY_EXPANSION:
                raise ValueError("its entities expand to more than {} MB.".format(
                    MAX_ENTITY_EXPANSION // (1024 * 1024)))
            return declared[name]
        codepoint = html.entities.name2codepoint.get(name.decode("ascii", "ignore"))
        if codepoint is not None:
            return "&#{};".format(codepoint).encode("ascii")
        return found.group(0)

    return ENTITY_REFERENCE.sub(replace, data)


def href_of(tag):
    for name, value in tag.attrs.items():
        if name == "href" or name.endswith(":href"):
            return value
    return None


def parse(data):
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(prepare_xml(data), "lxml-xml")
    meta_soup = soup.find("article-meta")
    if meta_soup is None:
        raise NotJats("it isn't a JATS article (it has no <article-meta>).")
    article = soup.find("article")
    history = meta_soup.find("history")
    notes = []
    issue, volume = issue_and_volume(soup, notes)
    ids = {
        (tag.attrs.get("pub-id-type") or ""): tag.text.strip()
        for tag in meta_soup.find_all("article-id")
    }
    rights = soup.find("copyright-statement")
    if not ids.get("doi"):
        notes.append("it has no DOI, so importing it again would add a second article rather than "
                     "update this one.")
    abstract = abstract_soup(meta_soup)
    return {
        "title": title(meta_soup),
        "abstract": rich_text(abstract, ABSTRACT_TAGS).strip() if abstract is not None else "",
        "keywords": keywords(meta_soup, article),
        "section": article.attrs.get("article-type") if article is not None else "",
        "date_published": pub_date(soup),
        "date_accepted": history_date(history, "accepted") if history else None,
        "license_url": licence_url(soup),
        "rights": rights.text.strip() if rights else None,
        "first_page": whole(meta_soup.find("fpage")),
        "last_page": whole(meta_soup.find("lpage")),
        "issue": issue,
        "volume": volume,
        "doi": ids.get("doi"),
        "authors": authors(meta_soup, notes),
        "images": [
            href_of(graphic) for graphic in soup.find_all(["graphic", "inline-graphic"]) if href_of(graphic)
        ],
        "notes": notes,
    }


def title(meta_soup):
    tag = meta_soup.find("article-title")
    if tag is None:
        return ""
    return title_html(tag).strip()


def title_html(tag):
    """The title's text, escaped, keeping italic, bold, superscript and
    subscript as HTML. Other markup is dropped and its text kept;
    footnote and cross-reference markers are dropped with their text."""
    return rich_text(tag, TITLE_TAGS)


def rich_text(tag, kept):
    from bs4 import NavigableString
    from bs4.element import PreformattedString

    out = []
    for child in tag.children:
        if isinstance(child, PreformattedString):
            continue
        if isinstance(child, NavigableString):
            out.append(html.escape(str(child), quote=False))
            continue
        if child.name in SKIPPED_TAGS:
            continue
        inner = rich_text(child, kept)
        html_tag = kept.get(child.name)
        out.append("<{0}>{1}</{0}>".format(html_tag, inner) if html_tag else inner)
    return "".join(out)


def abstract_soup(meta_soup):
    """The article's main abstract: one without an abstract-type (a
    graphical abstract or teaser, say), or else the first."""
    found = meta_soup.find_all("abstract")
    plain = [tag for tag in found if not tag.get("abstract-type")]
    return (plain or found or [None])[0]


def keywords(meta_soup, article):
    """The keywords of one group: the one in the article's language, or
    else the first, so translations aren't mixed in."""
    groups = meta_soup.find_all("kwd-group")
    if not groups:
        return set()
    language = article.get("xml:lang") if article is not None else None
    matching = [group for group in groups if language and group.get("xml:lang") == language]
    group = (matching or groups)[0]
    return {" ".join(kwd.get_text(" ").split()) for kwd in group.find_all("kwd") if kwd.get_text().strip()}


def licence_url(soup):
    """The licence link: an ali:license_ref, the license's own href, or a
    link inside it."""
    for tag in soup.find_all(lambda t: t.name in ("license_ref", "ali:license_ref")):
        if tag.get_text().strip():
            return tag.get_text().strip()
    license_soup = soup.find("license")
    if license_soup is None:
        return None
    if href_of(license_soup):
        return href_of(license_soup)
    for link in license_soup.find_all(["ext-link", "uri"]):
        if href_of(link):
            return href_of(link)
    return None


def affiliation_text(aff):
    """The affiliation's words, without its label and with no space before
    punctuation, as institution text."""
    from bs4 import NavigableString
    from bs4.element import PreformattedString

    def in_label(child):
        for parent in child.parents:
            if parent is aff:
                return False
            if parent.name == "label":
                return True
        return False

    parts = []
    for child in aff.descendants:
        if not isinstance(child, NavigableString) or isinstance(child, PreformattedString):
            continue
        if in_label(child):
            continue
        if str(child).strip():
            parts.append(str(child).strip())
    text = " ".join(parts)
    text = re.sub(r"\s+([,.;:)\]])", r"\1", text)
    return re.sub(r"([(\[])\s+", r"\1", text)


def whole(tag):
    try:
        return int(tag.text.strip())
    except (AttributeError, ValueError):
        return None


def issue_and_volume(soup, notes):
    """The issue as written (Janeway's issue numbers are text: "1-2" and
    "S1" are real issues) and the volume as a whole number. A volume with
    no issue goes in issue 0, as the old plugin did."""
    meta = soup.find("article-meta") or soup
    volume_tag, issue_tag = meta.find("volume"), meta.find("issue")
    volume = None
    if volume_tag is not None and volume_tag.text.strip():
        text = volume_tag.text.strip()
        digits = re.search(r"\d+", text)
        if digits is None:
            notes.append("its volume \"{}\" isn't a number, so the article isn't put in an issue.".format(text))
        else:
            volume = int(digits.group(0))
            if digits.group(0) != text:
                notes.append("its volume \"{}\" is read as {}.".format(text, volume))
    issue = " ".join(issue_tag.text.split()) if issue_tag is not None else ""
    if volume is None:
        if issue and volume_tag is None:
            notes.append("it has an issue but no volume, so the article isn't put in an issue.")
        return None, None
    if not issue:
        notes.append("it has a volume but no issue, so it goes in volume {}, issue 0.".format(volume))
        issue = "0"
    return issue, volume


def date_from(tag):
    if tag is None or tag.find("year") is None:
        return None
    try:
        day = int(tag.find("day").text) if tag.find("day") else 1
        month = int(tag.find("month").text) if tag.find("month") else 1
        return datetime.date(int(tag.find("year").text), month, day)
    except ValueError:
        return None


def pub_date(soup):
    tag = (
        soup.find("pub-date", attrs={"date-type": "pub"})
        or soup.find("pub-date", attrs={"pub-type": "epub"})
        or soup.find("pub-date")
    )
    return date_from(tag)


def history_date(history, kind):
    return date_from(history.find("date", {"date-type": kind}))


def authors(meta_soup, warnings=None):
    notes = meta_soup.find("author-notes")
    notes_email = notes.find("email") if notes is not None else None
    result = []
    for contrib in meta_soup.find_all("contrib", {"contrib-type": "author"}):
        surname = contrib.find("surname")
        if surname is None:
            continue
        given = contrib.find("given-names")
        institution = affiliation_text(contrib.find("aff")) if contrib.find("aff") else ""
        if not institution:
            aff = None
            for xref in contrib.find_all("xref", {"ref-type": "aff"}):
                # rid can list several: the first that's found is used,
                # as Janeway keeps one institution here.
                for rid in (xref.get("rid") or "").split():
                    aff = meta_soup.find("aff", {"id": rid})
                    if aff is not None:
                        break
                if aff is not None:
                    break
            if aff is not None:
                institution = affiliation_text(aff)
        email = contrib.find("email")
        corresponding = contrib.attrs.get("corresp") == "yes" or contrib.find(
            "xref", {"ref-type": "corresp"}) is not None
        if corresponding and email is None and notes_email is not None:
            # Used once: other corresponding authors don't share it.
            email, notes_email = notes_email, None
        orcid = ""
        for contrib_id in contrib.find_all("contrib-id"):
            if contrib_id.attrs.get("contrib-id-type") == "orcid" and contrib_id.text.strip():
                try:
                    orcid = values.parse_orcid(contrib_id.text)
                except values.Invalid:
                    orcid = ""
                    if warnings is not None:
                        warnings.append("{}'s ORCID \"{}\" isn't a valid ORCID, so it's left out.".format(
                            surname.text.strip(), contrib_id.text.strip()))
        result.append({
            "first_name": given.text.strip() if given else "",
            "last_name": surname.text.strip(),
            "email": email.text.strip() if email else "",
            "orcid": orcid,
            "institution": institution,
            "correspondence": corresponding,
        })
    return result
