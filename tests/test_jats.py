from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase

from submission import models as submission_models

from plugins.batch import jats, records
from plugins.batch.tests.test_batch import zip_bytes
from plugins.batch.tests.test_records import JATS, RecordsTestCase


def jats_with(meta="", contribs=None, title="A title", body=""):
    contribs = contribs if contribs is not None else (
        '<contrib contrib-type="author"><name><surname>Hopper</surname></name></contrib>'
    )
    return """<?xml version="1.0" encoding="UTF-8"?>
<article xmlns:xlink="http://www.w3.org/1999/xlink"><front><article-meta>
<title-group><article-title>{title}</article-title></title-group>
<contrib-group>{contribs}</contrib-group>
{meta}
</article-meta></front><body>{body}</body></article>""".format(
        title=title, contribs=contribs, meta=meta, body=body,
    ).encode()


class ParseTests(SimpleTestCase):
    def test_only_the_first_corresponding_author_is_primary_and_gets_the_notes_email(self):
        xml = jats_with(
            meta="<author-notes><corresp><email>office@example.org</email></corresp></author-notes>",
            contribs=(
                '<contrib contrib-type="author" corresp="yes"><name><surname>A</surname></name></contrib>'
                '<contrib contrib-type="author" corresp="yes"><name><surname>B</surname></name></contrib>'
            ),
        )
        authors = jats.parse(xml)["authors"]
        self.assertEqual([a["email"] for a in authors], ["office@example.org", ""])
        self.assertEqual([a["correspondence"] for a in authors], [True, True])

    def test_volume_without_issue_is_issue_zero(self):
        meta = jats.parse(jats_with(meta="<volume>7</volume>"))
        self.assertEqual((meta["volume"], meta["issue"]), (7, "0"))
        self.assertIn("issue 0", meta["notes"][0])

    def test_issue_is_kept_as_written(self):
        for written in ("1-2", "S1", "1/2"):
            meta = jats.parse(jats_with(meta="<volume>3</volume><issue>{}</issue>".format(written)))
            self.assertEqual(meta["issue"], written)

    def test_volume_that_isnt_a_number_is_a_note(self):
        meta = jats.parse(jats_with(meta="<volume>Spring</volume><issue>1</issue>"))
        self.assertEqual((meta["volume"], meta["issue"]), (None, None))
        self.assertIn("isn't a number", meta["notes"][0])

    def test_title_is_escaped_html(self):
        meta = jats.parse(jats_with(title='p &lt; 0.05 &amp; <italic toggle="yes">E. coli</italic> H<sub>2</sub>O'))
        self.assertEqual(meta["title"], "p &lt; 0.05 &amp; <i>E. coli</i> H<sub>2</sub>O")

    def test_several_affiliation_ids_use_the_first_found(self):
        xml = jats_with(
            meta='<aff id="aff1"><label>1</label>First Uni</aff><aff id="aff2">Second Uni</aff>',
            contribs=(
                '<contrib contrib-type="author"><name><surname>A</surname></name>'
                '<xref ref-type="aff" rid="aff1 aff2"/></contrib>'
            ),
        )
        self.assertEqual(jats.parse(xml)["authors"][0]["institution"], "First Uni")

    def test_image_links_under_any_xlink_prefix(self):
        xml = jats_with(body='<fig><graphic xmlns:xl="http://www.w3.org/1999/xlink" xl:href="f1.png"/></fig>')
        self.assertEqual(jats.parse(xml)["images"], ["f1.png"])

    def test_internal_dtd_and_html_entities(self):
        xml = jats_with(title="Title&nbsp;here &mdash; &house; &amp;").replace(
            b"<article ",
            b'<!DOCTYPE article [<!ENTITY house "Home">]>\n<article ',
        )
        self.assertEqual(jats.parse(xml)["title"], "Title\xa0here — Home &amp;")

    def test_external_entities_are_not_read(self):
        xml = jats_with(title="&secret;").replace(
            b"<article ",
            b'<!DOCTYPE article [<!ENTITY secret SYSTEM "file:///etc/passwd">]>\n<article ',
        )
        self.assertNotIn("root", jats.parse(xml)["title"])

    def test_not_jats(self):
        with self.assertRaises(jats.NotJats):
            jats.parse(b"<manifest/>")


class ReadUploadTests(RecordsTestCase):
    def test_two_corresponding_authors_import(self):
        xml = JATS.replace(
            b"</contrib-group>",
            b'<contrib contrib-type="author" corresp="yes"><name><surname>Lovelace</surname></name></contrib>'
            b"</contrib-group>",
        )
        job = self.check_kind(records.JATS, SimpleUploadedFile("one.xml", xml))
        self.assertEqual(job.summary["create"], 1, self.describe(job))

    def test_figure_in_a_subfolder_is_found(self):
        xml = JATS.replace(b"figures/one.png", b"one.png")
        upload = SimpleUploadedFile("jats.zip", zip_bytes({"a/one.xml": xml, "a/figures/one.png": b"\x89PNG\r\n"}))
        job = self.check_kind(records.JATS, upload)
        self.assertNotIn("isn't in the zip", str(job.summary.get("file_warnings")), self.describe(job))
        self.apply(job)
        article = submission_models.Article.objects.get(title__contains="JATS")
        self.assertEqual(article.galley_set.get().images.count(), 1)

    def test_doi_written_as_a_url_updates_the_article(self):
        xml = JATS.replace(b"10.5555/jats.1", b"https://doi.org/10.1234/orig.1")
        job = self.check_kind(records.JATS, SimpleUploadedFile("one.xml", xml))
        self.assertEqual(job.items.get().article, self.article, self.describe(job))

    def test_keywords_with_commas_keep_one_space(self):
        xml = JATS.replace(b"<kwd>compilers</kwd>", b"<kwd>compilers</kwd><kwd>Smith, John</kwd>")
        job = self.check_kind(records.JATS, SimpleUploadedFile("one.xml", xml))
        self.apply(job)
        article = submission_models.Article.objects.get(title__contains="JATS")
        self.assertEqual(sorted(k.word for k in article.keywords.all()), ["Smith, John", "compilers"])

    def test_missing_pub_date_uses_the_file_date_not_today(self):
        xml = JATS.replace(b'<pub-date date-type="pub"><day>2</day><month>3</month><year>2024</year></pub-date>', b"")
        import io
        import zipfile

        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr(zipfile.ZipInfo("one.xml", date_time=(2020, 5, 6, 0, 0, 0)), xml)
        job = self.check_kind(records.JATS, SimpleUploadedFile("jats.zip", buffer.getvalue()))
        self.assertIn("2020-05-06", str(job.summary.get("file_warnings")), self.describe(job))
        self.apply(job)
        article = submission_models.Article.objects.get(title__contains="JATS")
        self.assertEqual(article.date_published.date().isoformat(), "2020-05-06")

    def test_a_non_jats_xml_in_the_zip_is_skipped(self):
        upload = SimpleUploadedFile("jats.zip", zip_bytes({"one.xml": JATS, "manifest.xml": b"<manifest/>"}))
        job = self.check_kind(records.JATS, upload)
        self.assertEqual(job.summary["create"], 1, self.describe(job))
        self.assertIn("manifest.xml was skipped", str(job.summary.get("file_warnings")))
