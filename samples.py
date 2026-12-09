"""The sample zip offered with the templates: a spreadsheet adding three
articles, with a PDF galley, an XML galley with figures and an HTML galley
with an image, laid out as an import expects."""
import os
import struct
import zipfile
import zlib

from plugins.batch import exporter, schema, spreadsheets, values

SAMPLES = [
    {
        "title": "A sample article with a PDF galley",
        "keywords": "sample, PDF",
        "galley": ("PDF URI", "files/sample-1/article.pdf"),
        "authors": [
            ("Ada", "Okafor", "ada.okafor@example.org", "University of Leeds", "GB"),
            ("Tomás", "Ruiz", "", "Universidad de Granada", "ES"),
        ],
    },
    {
        "title": "A sample article with an XML galley",
        "keywords": "sample, JATS, XML",
        "galley": ("XML galley", "files/sample-2/article.xml"),
        "images": "files/sample-2/images/",
        "authors": [("Mei", "Chen", "mei.chen@example.org", "Kyoto University", "JP")],
    },
    {
        "title": "A sample article with an HTML galley",
        "keywords": "sample, HTML",
        "galley": ("HTML galley", "files/sample-3/article.html"),
        "images": "files/sample-3/images/figure-1.png",
        "authors": [("Kwame", "Mensah", "", "University of Cape Town", "ZA")],
    },
]

README = [
    "",
    "This sample zip adds three articles. Use it as a model for your own:",
    "  The first has a PDF, given in PDF URI: files/sample-1/article.pdf",
    "  The second has a JATS XML galley and two figures: files/sample-2/article.xml, with Galley",
    "        images set to the folder files/sample-2/images/ (every image in it is added)",
    "  The third has an HTML galley and one image: files/sample-3/article.html, with Galley images",
    "        set to the file files/sample-3/images/figure-1.png",
    "  The paths in PDF URI and the galley columns are the files' paths inside the zip.",
    "  Their Janeway IDs are blank, which makes them new articles.",
    "  The first has two authors: the second is on the row below, with the author columns only.",
    "",
    "Uploading it as it is would add these sample articles to the journal, so change them first,",
    "or discard the job after looking at the check.",
]


def write_sample_zip(journal, path):
    """Write the sample zip to path."""
    columns = schema.columns(journal)
    used = {"Janeway ID", "Article title", "Article abstract", "Keywords", "Article section",
            "Licence", "Language", "Peer reviewed (Y/N)", "Author given name", "Author surname",
            "Author email", "Author institution", "Author country", "Author is primary (Y/N)",
            "PDF URI", "XML galley", "HTML galley", "Galley images"}
    columns = [column for column in columns if column.header in used]
    section = values.journal_sections(journal).first()
    licence = sample_licence(journal)

    rows = []
    for sample in SAMPLES:
        for index, (given, surname, email, institution, country) in enumerate(sample["authors"]):
            row = {
                "Author given name": given,
                "Author surname": surname,
                "Author email": email,
                "Author institution": institution,
                "Author country": country,
            }
            if index == 0:
                header, galley = sample["galley"]
                row.update({
                    "Article title": sample["title"],
                    "Article abstract": "<p>A sample abstract. Replace it with the article's own.</p>",
                    "Keywords": sample["keywords"],
                    "Article section": section.name if section else "",
                    "Licence": licence,
                    "Language": "English",
                    "Peer reviewed (Y/N)": "Y",
                    header: galley,
                    "Galley images": sample.get("images", ""),
                })
            rows.append([row.get(column.header, "") for column in columns])

    folder = os.path.dirname(path)
    sheet_path = os.path.join(folder, "sample-import.xlsx")
    spreadsheets.write_xlsx(
        sheet_path, {schema.ARTICLES: rows}, {schema.ARTICLES: columns},
        lists=spreadsheets.choice_lists(journal),
        instructions=exporter.instructions(journal) + README,
    )
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.write(sheet_path, "sample-import.xlsx")
        archive.writestr("files/sample-1/article.pdf", pdf(SAMPLES[0]["title"]))
        archive.writestr("files/sample-2/article.xml", jats(SAMPLES[1]["title"]))
        archive.writestr("files/sample-2/images/figure-1.png", png(400, 240, (23, 121, 186)))
        archive.writestr("files/sample-2/images/figure-2.png", png(400, 240, (27, 122, 58)))
        archive.writestr("files/sample-3/article.html", html(SAMPLES[2]["title"]))
        archive.writestr("files/sample-3/images/figure-1.png", png(320, 240, (154, 91, 0)))
    os.remove(sheet_path)
    return path


def sample_licence(journal):
    """A licence the import will recognise: one whose short name is unique
    in the journal, else one's URL, else none."""
    licences = list(values.journal_licences(journal))
    names = [licence.short_name for licence in licences]
    for licence in licences:
        if licence.short_name and names.count(licence.short_name) == 1:
            return licence.short_name
    for licence in licences:
        if licence.url:
            return licence.url
    return ""


def pdf(title):
    """A one-page PDF showing the title."""
    text = title.encode("latin-1", "replace").replace(b"(", b"").replace(b")", b"")
    stream = b"BT /F1 18 Tf 72 760 Td (" + text + b") Tj ET"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
        b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    body = b"%PDF-1.4\n"
    offsets = []
    for number, obj in enumerate(objects, start=1):
        offsets.append(len(body))
        body += b"%d 0 obj\n" % number + obj + b"\nendobj\n"
    xref = len(body)
    body += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for offset in offsets:
        body += b"%010d 00000 n \n" % offset
    body += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return body


def png(width, height, rgb):
    """A plain coloured PNG, standing in for a figure."""
    raw = b"".join(b"\x00" + bytes(rgb) * width for _ in range(height))

    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def jats(title):
    """A small JATS article whose figures point at the images by name."""
    return """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE article PUBLIC "-//NLM//DTD JATS (Z39.96) Journal Publishing DTD v1.2 20190208//EN" "JATS-journalpublishing1.dtd">
<article xmlns:xlink="http://www.w3.org/1999/xlink" article-type="research-article" xml:lang="en">
  <front>
    <article-meta>
      <title-group><article-title>{title}</article-title></title-group>
      <contrib-group>
        <contrib contrib-type="author"><name><surname>Chen</surname><given-names>Mei</given-names></name></contrib>
      </contrib-group>
      <abstract><p>A sample abstract. Replace it with the article's own.</p></abstract>
    </article-meta>
  </front>
  <body>
    <sec>
      <title>Introduction</title>
      <p>Sample body text. The figures below refer to their images by file name, which is how
      Janeway matches them to the images uploaded with the galley.</p>
      <fig id="f1">
        <label>Figure 1</label>
        <caption><p>The first sample figure.</p></caption>
        <graphic xlink:href="figure-1.png"/>
      </fig>
      <fig id="f2">
        <label>Figure 2</label>
        <caption><p>The second sample figure.</p></caption>
        <graphic xlink:href="figure-2.png"/>
      </fig>
    </sec>
  </body>
</article>
""".format(title=title).encode("utf-8")


def html(title):
    """A small HTML galley with one image, referred to by file name."""
    return """<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><title>{title}</title></head>
<body>
<h1>{title}</h1>
<p>Sample body text. The image below is referred to by its file name, which is how Janeway
matches it to the image uploaded with the galley.</p>
<figure>
  <img src="figure-1.png" alt="A plain coloured rectangle standing in for a figure">
  <figcaption>Figure 1. A sample figure.</figcaption>
</figure>
</body>
</html>
""".format(title=title).encode("utf-8")
