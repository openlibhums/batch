import io
import ipaddress
import itertools
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase
from PIL import Image

from core import models as core_models
from review import models as review_models
from utils.testing import helpers

from plugins.batch import jats, jobs, records
from plugins.batch.tests.test_batch import csv_upload, zip_bytes
from plugins.batch.tests.test_records import JATS, REVIEW_HEADER, REVIEWER_HEADER, RecordsTestCase


def png_bytes(size=(4, 4)):
    out = io.BytesIO()
    Image.new("RGB", size, "red").save(out, "PNG")
    return out.getvalue()


def public_dns(host, port, *args, **kwargs):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]


class FakeResponse:
    def __init__(self, status=200, body=b"", headers=None, piece_sizes=None):
        self.status = status
        self.headers = dict({"content-type": "image/png"}, **(headers or {}))
        self.body = io.BytesIO(body)
        self.reads = []

    def read(self, amount, decode_content=True):
        self.reads.append(amount)
        return self.body.read(amount)

    def release_conn(self):
        pass


class FakePool:
    """Stands in for the pinned connection pool, recording where each
    request was sent."""

    def __init__(self, responses, calls):
        self.responses = responses
        self.calls = calls

    def urlopen(self, method, target, headers=None, **kwargs):
        self.calls.append((self.ip, target, headers["Host"]))
        return self.responses.pop(0)

    def close(self):
        pass


def fake_pools(*responses):
    calls = []
    queue = list(responses)

    def open_pool(parts, ip):
        pool = FakePool(queue, calls)
        pool.ip = ip
        return pool

    return open_pool, calls


class UrlParsingTests(SimpleTestCase):
    def test_links_that_parsers_disagree_about_are_refused(self):
        for url in (
            "http://127.0.0.1:9\\@example.com/",
            "http://user@example.com/a.png",
            "http://user:pw@example.com/a.png",
            "http://exa mple.com/a.png",
            "http://example.com/a\tb.png",
            "http://example.com/a.png\x00",
            "http://example.com/\x7f",
            "javascript://example.com/",
        ):
            with self.assertRaises(records.DownloadRefused, msg=url):
                records.parse_public_url(url)

    def test_host_is_read_as_urllib3_reads_it(self):
        parts = records.parse_public_url("https://Example.org:8443/a.png?x=1")
        self.assertEqual((parts.scheme, parts.host, parts.port, parts.target), ("https", "example.org", 8443, "/a.png?x=1"))
        self.assertEqual(parts.host_header, "example.org:8443")
        self.assertEqual(records.parse_public_url("http://example.org").host_header, "example.org")

    def test_ipv6_forms_carrying_ipv4_are_refused(self):
        for address in ("64:ff9b::7f00:1", "::7f00:1", "::a00:1", "2002:7f00:1::", "::ffff:10.0.0.1", "64:ff9b:1::1"):
            self.assertFalse(records.is_public_address(ipaddress.ip_address(address)), address)
        for address in ("93.184.216.34", "2606:4700:4700::1111"):
            self.assertTrue(records.is_public_address(ipaddress.ip_address(address)), address)

    def test_nat64_answer_is_refused(self):
        answer = [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("64:ff9b::a9fe:a9fe", 80, 0, 0))]
        with mock.patch("socket.getaddrinfo", return_value=answer), self.assertRaises(records.DownloadRefused):
            records.check_public_url("http://somewhere.example/")

    def test_check_gives_the_address_it_checked(self):
        with mock.patch("socket.getaddrinfo", public_dns):
            parts, ip = records.check_public_url("https://example.org/a.png")
        self.assertEqual((parts.host, ip), ("example.org", "93.184.216.34"))


class PinnedConnectionTests(SimpleTestCase):
    """A real request to a local server: the host is resolved once, and
    the request goes to the checked address with the link's Host header."""

    def test_request_goes_to_the_checked_address(self):
        seen = {}
        body = png_bytes()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen["host"] = self.headers.get("Host")
                seen["path"] = self.path
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        real_getaddrinfo = socket.getaddrinfo
        lookups = []

        def resolve(host, *args, **kwargs):
            if host == "pinned.test":
                lookups.append(host)
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]
            if host != "127.0.0.1":
                raise AssertionError("looked up {}".format(host))
            return real_getaddrinfo(host, *args, **kwargs)

        try:
            # Loopback is allowed for this test alone.
            with mock.patch("socket.getaddrinfo", resolve), \
                    mock.patch.object(records, "is_public_address", return_value=True):
                with records.fetch("http://pinned.test:{}/a.png?x=1".format(port)) as response:
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(b"".join(response.pieces()), body)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(lookups, ["pinned.test"])
        self.assertEqual(seen, {"host": "pinned.test:{}".format(port), "path": "/a.png?x=1"})

    def test_https_names_the_host_for_sni_and_certificate(self):
        pool = records.open_pool(records.parse_public_url("https://example.org/a.png"), "93.184.216.34")
        self.assertEqual(pool.host, "93.184.216.34")
        self.assertEqual(pool.assert_hostname, "example.org")
        self.assertEqual(pool.conn_kw.get("server_hostname"), "example.org")
        self.assertEqual(pool.cert_reqs, "CERT_REQUIRED")
        pool.close()


class DownloadTests(RecordsTestCase):
    def image_plan(self, *urls, articles=None):
        articles = articles or [self.article] * len(urls)
        text = "id_type,id,url\n" + "".join("id,{},{}\n".format(a.pk, u) for a, u in zip(articles, urls, strict=True))
        job = self.check_kind(records.IMAGES, csv_upload("images.csv", text))
        return records.build_plan(records.kind_for(records.IMAGES), self.journal, jobs.read_workbook(job))

    def download(self, plan, *responses):
        open_pool, calls = fake_pools(*responses)
        with mock.patch("socket.getaddrinfo", public_dns), mock.patch.object(records, "open_pool", open_pool):
            downloads = records.download_images(plan, self.files_root)
        return downloads, calls

    def problems_of(self, plan):
        return " ".join(p["message"] for item in plan.items for p in item.problems)

    def test_every_redirect_hop_is_checked_and_pinned(self):
        def resolve(host, port, *args, **kwargs):
            address = "10.0.0.5" if host == "internal.example" else "93.184.216.34"
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))]

        plan = self.image_plan("https://example.org/a.png")
        open_pool, calls = fake_pools(FakeResponse(302, headers={"location": "http://internal.example/x"}))
        with mock.patch("socket.getaddrinfo", resolve), mock.patch.object(records, "open_pool", open_pool):
            records.download_images(plan, self.files_root)
        self.assertEqual(calls, [("93.184.216.34", "/a.png", "example.org")])
        self.assertIn("Couldn't download", self.problems_of(plan))

    def test_reads_64k_pieces_and_checks_the_deadline_on_each(self):
        plan = self.image_plan("https://example.org/a.png")
        response = FakeResponse(body=b"x" * (records.PIECE_BYTES * 5))
        clock = itertools.count()
        with mock.patch("time.monotonic", lambda: next(clock)), mock.patch.object(records, "DOWNLOAD_SECONDS", 4):
            self.download(plan, response)
        self.assertIn("took more than 4 seconds", self.problems_of(plan))
        self.assertTrue(response.reads)
        self.assertEqual(set(response.reads), {records.PIECE_BYTES})

    def test_body_must_be_an_image_pillow_can_verify(self):
        plan = self.image_plan("https://example.org/a.png")
        self.download(plan, FakeResponse(body=b"\x89PNG not really"))
        self.assertIn("isn't an image we can read", self.problems_of(plan))

    def test_decompression_bomb_is_a_problem(self):
        plan = self.image_plan("https://example.org/a.png")
        with mock.patch.object(Image, "MAX_IMAGE_PIXELS", 10):
            self.download(plan, FakeResponse(body=png_bytes((100, 100))))
        self.assertIn("too many pixels", self.problems_of(plan))

    def test_svg_is_refused(self):
        plan = self.image_plan("https://example.org/a.svg")
        self.download(plan, FakeResponse(body=b"<svg/>", headers={"content-type": "image/svg+xml"}))
        self.assertIn("is an SVG", self.problems_of(plan))

    def test_good_image_is_named_by_its_format(self):
        plan = self.image_plan("https://example.org/photo")
        downloads, _calls = self.download(plan, FakeResponse(body=png_bytes()))
        self.assertEqual(downloads[str(self.article.pk)][1], "photo.png")

    def test_total_bytes_per_job_are_capped(self):
        second = helpers.create_article(self.journal, title="Second")
        plan = self.image_plan("https://example.org/a.png", "https://example.org/b.png",
                               articles=[self.article, second])
        with mock.patch.object(records, "MAX_JOB_IMAGE_BYTES", 10):
            self.download(plan, FakeResponse(body=png_bytes()), FakeResponse(body=png_bytes()))
        self.assertIn("more than", self.problems_of(plan))
        self.assertFalse(plan.items[0].problems)
        self.assertTrue(plan.items[1].problems)

    def test_backslash_link_is_a_problem_at_check(self):
        job = self.check_kind(records.IMAGES, csv_upload("images.csv", "id_type,id,url\nid,{},{}\n".format(
            self.article.pk, "http://127.0.0.1:9\\@example.com/a.png")))
        self.assertIn("isn't a link we can download from", " ".join(self.problems(job)))


class ImageIdentityTests(RecordsTestCase):
    def apply_image(self, url):
        open_pool, _calls = fake_pools(FakeResponse(body=png_bytes()))
        job = self.check_kind(records.IMAGES, csv_upload("images.csv", "id_type,id,url\nid,{},{}\n".format(
            self.article.pk, url)))
        with mock.patch("socket.getaddrinfo", public_dns), mock.patch.object(records, "open_pool", open_pool), \
                mock.patch.object(records, "resize_large_image"):
            self.apply(job)
        self.article.refresh_from_db()
        return self.article.large_image_file

    def image_job(self, url):
        return self.check_kind(records.IMAGES, csv_upload("images.csv", "id_type,id,url\nid,{},{}\n".format(
            self.article.pk, url)))

    def test_identity_is_link_and_stored_file(self):
        saved = self.apply_image("https://example.org/a.png")
        self.assertEqual(saved.description, "https://example.org/a.png|{}".format(saved.uuid_filename))
        self.assertEqual(self.image_job("https://example.org/a.png").summary["unchanged"], 1)
        # Replaced in Janeway since: no longer the imported file.
        saved.uuid_filename = "replaced.png"
        saved.save()
        self.assertEqual(self.image_job("https://example.org/a.png").summary["unchanged"], 0)

    def test_a_new_image_overwrites_the_file_as_janeway_does(self):
        first = self.apply_image("https://example.org/a.png")
        second = self.apply_image("https://example.org/b.png")
        self.assertEqual(first.pk, second.pk)
        self.assertNotEqual(second.uuid_filename, first.uuid_filename)
        self.assertTrue(second.history.filter(uuid_filename=first.uuid_filename).exists())
        self.assertTrue(second.description.startswith("https://example.org/b.png|"))


def review_line(article, identifier=None, decision="accept", assigned="2024-01-10", accepted="2024-01-12",
                completed="2024-02-01", filename="", round_number="1", reviewer="kim@example.org"):
    return "{},{},{},ed@example.org,{},{},Fine.,{},{},{},{},open\n".format(
        "doi" if identifier else "id", identifier or article.pk, reviewer, round_number, decision, filename,
        assigned, accepted, completed,
    )


class ReviewTests(RecordsTestCase):
    def assignment(self):
        return review_models.ReviewAssignment.objects.get(article=self.article, reviewer__email="kim@example.org")

    def changes(self, job):
        return {change["field"] for item in job.items.all() for change in item.changes}

    def test_reimport_without_dates_keeps_due_date_and_completion(self):
        self.apply(self.check_kind(records.REVIEWS, csv_upload("r.csv", REVIEW_HEADER + review_line(self.article))))
        before = self.assignment()
        self.assertTrue(before.is_complete)
        job = self.check_kind(records.REVIEWS, csv_upload("r.csv", REVIEW_HEADER + review_line(
            self.article, decision="minor_revisions", assigned="", accepted="", completed="")))
        self.assertNotIn("Complete", self.changes(job))
        self.assertNotIn("Date due", self.changes(job))
        self.apply(job)
        after = self.assignment()
        self.assertTrue(after.is_complete)
        self.assertEqual(after.date_due, before.date_due)
        self.assertEqual(after.decision, "minor_revisions")

    def test_completed_without_accepted_is_accepted_on_completion(self):
        job = self.check_kind(records.REVIEWS, csv_upload("r.csv", REVIEW_HEADER + review_line(
            self.article, accepted="")))
        self.assertIn("Date accepted", self.changes(job))
        self.apply(job)
        assignment = self.assignment()
        self.assertEqual(assignment.date_accepted, assignment.date_complete)
        self.assertEqual(assignment.status["code"], "complete")

    def test_withdrawn_is_complete(self):
        self.apply(self.check_kind(records.REVIEWS, csv_upload("r.csv", REVIEW_HEADER + review_line(
            self.article, decision="withdrawn", accepted="", completed=""))))
        assignment = self.assignment()
        self.assertTrue(assignment.is_complete)
        self.assertIsNotNone(assignment.date_complete)
        self.assertEqual(assignment.status["code"], "withdrawn")

    def test_withdrawn_without_dates_is_completed_when_applied(self):
        job = self.check_kind(records.REVIEWS, csv_upload("r.csv", REVIEW_HEADER + review_line(
            self.article, decision="withdrawn", assigned="", accepted="", completed="")))
        self.apply(job)
        self.assertIsNotNone(self.assignment().date_complete)
        again = self.check_kind(records.REVIEWS, csv_upload("r.csv", REVIEW_HEADER + review_line(
            self.article, decision="withdrawn", assigned="", accepted="", completed="")))
        self.assertEqual(again.summary["unchanged"], 1, self.changes(again))

    def test_existing_assignment_writes_are_all_shown(self):
        self.apply(self.check_kind(records.REVIEWS, csv_upload("r.csv", REVIEW_HEADER + review_line(
            self.article, accepted="", completed=""))))
        assignment = self.assignment()
        self.assertFalse(assignment.is_complete)
        job = self.check_kind(records.REVIEWS, csv_upload("r.csv", REVIEW_HEADER + review_line(
            self.article, accepted="")))
        self.assertTrue({"Date completed", "Date accepted", "Complete", "Date due"} <= self.changes(job))

    def test_round_number_over_the_database_limit(self):
        job = self.check_kind(records.REVIEWS, csv_upload("r.csv", REVIEW_HEADER + review_line(
            self.article, round_number="2147483648")))
        self.assertIn("from 1 to 2,147,483,647", " ".join(self.problems(job)))

    def test_doi_is_normalised(self):
        job = self.check_kind(records.REVIEWS, csv_upload("r.csv", REVIEW_HEADER + review_line(
            self.article, identifier="https://doi.org/10.1234/ORIG.1")))
        self.assertEqual(job.summary["create"], 1, self.describe(job))

    def test_absolute_review_path_without_a_zip_is_a_warning(self):
        job = self.check_kind(records.REVIEWS, csv_upload("r.csv", REVIEW_HEADER + review_line(
            self.article, filename="/var/www/janeway/files/kim.pdf")))
        self.assertTrue(job.can_apply, self.describe(job))
        self.assertIn("path on another computer", str([i.warnings for i in job.items.all()]))

    def test_absolute_review_path_in_a_zip_matches_by_name(self):
        upload = SimpleUploadedFile("reviews.zip", zip_bytes({
            "reviews.csv": REVIEW_HEADER + review_line(self.article, filename="/srv/old/files/Kim.pdf"),
            "files/kim.pdf": b"%PDF-1.4 review",
        }))
        self.apply(self.check_kind(records.REVIEWS, upload))
        self.assertIsNotNone(self.assignment().review_file)

    def test_ambiguous_absolute_review_path_warns(self):
        upload = SimpleUploadedFile("reviews.zip", zip_bytes({
            "reviews.csv": REVIEW_HEADER + review_line(self.article, filename="C:\\old\\kim.pdf"),
            "a/kim.pdf": b"%PDF-1.4 a",
            "b/kim.pdf": b"%PDF-1.4 b",
        }))
        job = self.check_kind(records.REVIEWS, upload)
        self.assertTrue(job.can_apply, self.describe(job))
        self.assertIn("2 files named like", str([i.warnings for i in job.items.all()]))


def countries():
    for code, name in (("GB", "United Kingdom"), ("FR", "France")):
        core_models.Country.objects.get_or_create(code=code, defaults={"name": name})


class PeopleTests(RecordsTestCase):
    def setUp(self):
        super().setUp()
        countries()

    def reviewers(self, *lines, **options):
        return self.check_kind(records.REVIEWERS, csv_upload("r.csv", REVIEWER_HEADER + "".join(lines)), **options)

    def test_new_accounts_are_active(self):
        self.apply(self.reviewers(",Ada,,Lovelace,ada@example.org,,,,\n"))
        self.assertTrue(core_models.Account.objects.get(email="ada@example.org").is_active)

    def test_contact_names_must_fit_and_no_account_is_made(self):
        job = self.check_kind(records.CONTACTS, csv_upload("c.csv", "name,email,role\n{} Lovelace,ada@example.org,Editor\n".format(
            "A" * 400)))
        self.assertIn("Name can be at most", " ".join(self.problems(job)))
        self.apply(self.check_kind(records.CONTACTS, csv_upload("c.csv", "name,email,role\nAda Lovelace,ada@example.org,Editor\n")))
        # Janeway 1.8's contacts hold their own name and email.
        self.assertFalse(core_models.Account.objects.filter(email="ada@example.org").exists())

    def test_email_over_254_characters(self):
        email = "a" * 60 + "@" + ".".join(["b" * 60] * 4) + ".org"
        job = self.reviewers(",Ada,,Lovelace,{},,,,\n".format(email))
        self.assertTrue(self.problems(job))
        self.assertFalse(job.can_apply)

    def test_username_already_taken(self):
        helpers.create_user("other@example.org").__class__.objects.filter(email="other@example.org").update(
            username="clash@example.org")
        job = self.reviewers(",Ada,,Lovelace,Clash@example.org,,,,\n")
        self.assertIn("already has clash@example.org as its username", " ".join(self.problems(job)))

    def test_uk_is_gb(self):
        self.apply(self.reviewers(",Ada,,Lovelace,ada@example.org,,Example University,UK,\n"))
        account = core_models.Account.objects.get(email="ada@example.org")
        self.assertEqual(account.country.code, "GB")

    def test_password_emails_are_capped(self):
        with mock.patch.object(records, "MAX_RESET_EMAILS", 1):
            job = self.reviewers(",A,,One,one@example.org,,,,\n", ",B,,Two,two@example.org,,,,\n", send_reset=True)
            self.assertIn("untick the option", " ".join(self.problems(job)))
            without = self.reviewers(",A,,One,one@example.org,,,,\n", ",B,,Two,two@example.org,,,,\n")
            self.assertTrue(without.can_apply, self.describe(without))


class RorAffiliationTests(RecordsTestCase):
    def setUp(self):
        super().setUp()
        countries()
        self.ror = core_models.Organization.objects.create(ror_id="02mb95055")
        core_models.OrganizationName.objects.create(value="Birkbeck, University of London", label_for=self.ror)
        core_models.OrganizationName.objects.create(value="Birkbeck College", alias_for=self.ror)
        self.person = helpers.create_user("bbk@example.org")
        self.person.first_name, self.person.last_name = "Ada", "Lovelace"
        self.person.save()
        core_models.ControlledAffiliation.objects.create(
            account=self.person, organization=self.ror, department="History", is_primary=True,
        )

    def editors(self, line):
        return self.check_kind(records.EDITORS, csv_upload("e.csv", (
            "salutation, firstname, middlename, lastname, email_address, department, institution, country\n" + line
        )))

    def test_an_alias_is_no_change_and_rors_country_is_kept(self):
        job = self.editors(",Ada,,Lovelace,bbk@example.org,History,Birkbeck College,FR\n")
        fields = {c["field"] for item in job.items.all() for c in item.changes}
        self.assertNotIn("Institution", fields)
        self.assertNotIn("Country", fields)
        self.assertIn("is in Janeway's ROR data", str([i.warnings for i in job.items.all()]))

    def test_department_change_keeps_the_ror_link(self):
        self.apply(self.editors(",Ada,,Lovelace,bbk@example.org,Philosophy,Birkbeck College,\n"))
        affiliation = self.person.primary_affiliation()
        self.assertEqual(affiliation.organization, self.ror)
        self.assertEqual(affiliation.department, "Philosophy")


def jats_doc(meta="", contribs=None, title="A title", body="", article_attrs=""):
    contribs = contribs if contribs is not None else (
        '<contrib contrib-type="author"><name><surname>Hopper</surname></name></contrib>'
    )
    return """<?xml version="1.0" encoding="UTF-8"?>
<article xmlns:xlink="http://www.w3.org/1999/xlink" xmlns:ali="http://www.niso.org/schemas/ali/1.0/" {attrs}>
<front><article-meta>
<article-id pub-id-type="doi">10.5555/r2.1</article-id>
<title-group><article-title>{title}</article-title></title-group>
<contrib-group>{contribs}</contrib-group>
{meta}
</article-meta></front><body>{body}</body></article>""".format(
        title=title, contribs=contribs, meta=meta, body=body, attrs=article_attrs,
    ).encode()


class JatsParseTests(SimpleTestCase):
    def test_long_entity_values_are_refused(self):
        xml = jats_doc(title="&big;").replace(
            b"<article ", b'<!DOCTYPE article [<!ENTITY big "' + b"x" * 201 + b'">]>\n<article ')
        with self.assertRaises(ValueError):
            jats.parse(xml)

    def test_total_entity_expansion_is_capped(self):
        xml = jats_doc(title="&e;" * 50).replace(b"<article ", b'<!DOCTYPE article [<!ENTITY e "xxxxxxxxxx">]>\n<article ')
        with mock.patch.object(jats, "MAX_ENTITY_EXPANSION", 100), self.assertRaises(ValueError):
            jats.parse(xml)

    def test_prolog_scan_is_bounded_and_fast(self):
        hostile = b'<?xml version="1.0"?><!DOCTYPE a [' + b"<!ENTITY " * 200000
        started = time.monotonic()
        with self.assertRaises(ValueError):
            jats.prepare_xml(hostile)
        self.assertLess(time.monotonic() - started, 2)
        with self.assertRaises(ValueError):
            jats.prepare_xml(b"<!--" + b"x" * (70 * 1024) + b"--><article/>")

    def test_brackets_inside_entity_values(self):
        xml = jats_doc(title="&x;").replace(b"<article ", b'<!DOCTYPE article [<!ENTITY x "a]b">]>\n<article ')
        self.assertEqual(jats.parse(xml)["title"], "a]b")

    def test_abstract_is_html_without_its_title(self):
        meta = jats.parse(jats_doc(meta=(
            '<abstract><title>Abstract</title><p>One &lt; <italic>two</italic><xref ref-type="bibr">1</xref></p>'
            "<p>Next<sup>2</sup></p></abstract>"
        )))
        self.assertEqual(meta["abstract"], "<p>One &lt; <i>two</i></p><p>Next<sup>2</sup></p>")

    def test_no_doi_is_noted(self):
        meta = jats.parse(jats_doc().replace(b'<article-id pub-id-type="doi">10.5555/r2.1</article-id>', b""))
        self.assertIn("no DOI", " ".join(meta["notes"]))

    def test_bad_orcid_is_dropped_with_a_note(self):
        meta = jats.parse(jats_doc(contribs=(
            '<contrib contrib-type="author"><contrib-id contrib-id-type="orcid">https://orcid.org/0000-0002-1825-0098'
            "</contrib-id><name><surname>Hopper</surname></name></contrib>"
            '<contrib contrib-type="author"><contrib-id contrib-id-type="orcid">https://orcid.org/0000-0002-1825-0097'
            "</contrib-id><name><surname>Lovelace</surname></name></contrib>"
        )))
        self.assertEqual([a["orcid"] for a in meta["authors"]], ["", "0000-0002-1825-0097"])
        self.assertIn("isn't a valid ORCID", " ".join(meta["notes"]))

    def test_affiliation_has_no_space_before_punctuation(self):
        meta = jats.parse(jats_doc(contribs=(
            '<contrib contrib-type="author"><name><surname>Hopper</surname></name>'
            "<aff><label>a</label><institution>Example University</institution>, "
            "<addr-line>London</addr-line> (<country>UK</country>)</aff></contrib>"
        )))
        self.assertEqual(meta["authors"][0]["institution"], "Example University, London (UK)")

    def test_keywords_from_one_group(self):
        groups = '<kwd-group xml:lang="fr"><kwd>chat</kwd></kwd-group><kwd-group xml:lang="en"><kwd>cat</kwd></kwd-group>'
        self.assertEqual(jats.parse(jats_doc(meta=groups, article_attrs='xml:lang="en"'))["keywords"], {"cat"})
        self.assertEqual(jats.parse(jats_doc(meta=groups))["keywords"], {"chat"})

    def test_title_drops_footnote_markers(self):
        meta = jats.parse(jats_doc(title='Title<xref ref-type="fn" rid="f1">*</xref><fn id="f1"><p>Note</p></fn>'))
        self.assertEqual(meta["title"], "Title")

    def test_licence_from_ali_license_ref_or_ext_link(self):
        ali = "<permissions><license><ali:license_ref>http://creativecommons.org/licenses/by/4.0</ali:license_ref></license></permissions>"
        self.assertEqual(jats.parse(jats_doc(meta=ali))["license_url"], "http://creativecommons.org/licenses/by/4.0")
        link = ('<permissions><license><license-p>See <ext-link xlink:href="https://example.org/l">it</ext-link>'
                "</license-p></license></permissions>")
        self.assertEqual(jats.parse(jats_doc(meta=link))["license_url"], "https://example.org/l")

    def test_corresponding_author_by_xref(self):
        meta = jats.parse(jats_doc(contribs=(
            '<contrib contrib-type="author"><name><surname>A</surname></name></contrib>'
            '<contrib contrib-type="author"><name><surname>B</surname></name><xref ref-type="corresp" rid="c1"/></contrib>'
        )))
        self.assertEqual([a["correspondence"] for a in meta["authors"]], [False, True])

    def test_name_index(self):
        index = jats.NameIndex(["a/one.xml", "a/figures/f.png", "a/b/c/deep.png", "other.png"])
        self.assertEqual(index.in_folder("a"), ["a/one.xml"])
        self.assertEqual(sorted(index.nearby("a")), ["f.png", "one.xml"])


class JatsUploadTests(RecordsTestCase):
    def file_warnings(self, job):
        return str(job.summary.get("file_warnings")) + str([i.warnings for i in job.items.all()])

    def test_member_size_cap(self):
        with mock.patch.object(jats, "MAX_XML_BYTES", 10):
            job = self.check_kind(records.JATS, SimpleUploadedFile("one.xml", JATS))
        self.assertIn("larger than", " ".join(self.problems(job)))

    def test_rows_go_through_the_row_limits(self):
        with mock.patch("plugins.batch.conf.max_rows", return_value=0):
            job = self.check_kind(records.JATS, SimpleUploadedFile("one.xml", JATS))
        self.assertTrue(self.problems(job))
        self.assertFalse(job.can_apply)

    def test_non_image_figure_is_dropped_with_a_warning(self):
        xml = JATS.replace(b"figures/one.png", b"figures/movie.mp4")
        job = self.check_kind(records.JATS, SimpleUploadedFile("j.zip", zip_bytes({
            "one.xml": xml, "figures/movie.mp4": b"\x00\x00",
        })))
        self.assertIn("isn't an image", self.file_warnings(job))
        self.assertTrue(job.can_apply, self.describe(job))

    def test_licence_matches_the_journal_or_warns(self):
        ali = (b"<permissions><license><ali:license_ref xmlns:ali=\"http://www.niso.org/schemas/ali/1.0/\">"
               b"http://creativecommons.org/licenses/by/4.0</ali:license_ref></license></permissions></article-meta>")
        known = JATS.replace(b"</article-meta>", ali)
        meta = jats.parse(known)
        self.assertEqual(jats.licence_for(self.journal, meta["license_url"]), "CC BY 4.0")
        unknown = JATS.replace(b"</article-meta>", ali.replace(b"/by/4.0", b"/by-nd/2.0"))
        job = self.check_kind(records.JATS, SimpleUploadedFile("one.xml", unknown))
        self.assertIn("doesn't match any of the journal's licences", self.file_warnings(job))
