"""Regression tests for the second review's findings in the reader, the
planner and the applier."""

import io
import zipfile

import openpyxl
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from core import models as core_models
from submission import models as submission_models
from utils.testing import helpers

from plugins.batch import planner, schema, spreadsheets, values
from plugins.batch.tests.test_batch import BatchTestCase, xlsx_bytes, zip_bytes


def read_csv(data):
    workbook = spreadsheets.Workbook(format=spreadsheets.CSV)
    spreadsheets.read_csv_into(workbook, data, "file.csv")
    return workbook


def formula_workbook(saved_blank=False):
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Articles"
    sheet.append(["Janeway ID", "Article title"])
    sheet.append([1, '=UPPER("x")'])
    sheet.append([2, "plain"])
    buffer = io.BytesIO()
    book.save(buffer)
    data = buffer.getvalue()
    if not saved_blank:
        return data
    # As Excel saves =IF(A2="","",A2): a text result, empty.
    source = zipfile.ZipFile(io.BytesIO(data))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as target:
        for info in source.infolist():
            part = source.read(info)
            if info.filename.endswith("sheet1.xml"):
                part = part.replace(b'<c r="B2"><f>', b'<c r="B2" t="str"><f>')
            target.writestr(info, part)
    return out.getvalue()


class ReaderTests(BatchTestCase):
    def test_a_formula_without_a_saved_result_is_a_problem(self):
        workbook = spreadsheets.read_xlsx(formula_workbook(), "f.xlsx")
        self.assertEqual([(p["row"], p["column"]) for p in workbook.problems], [(2, "Article title")])

    def test_a_saved_blank_result_is_fine(self):
        workbook = spreadsheets.read_xlsx(formula_workbook(saved_blank=True), "f.xlsx")
        self.assertEqual(workbook.problems, [])

    def test_nul_characters_are_dropped_from_csv(self):
        workbook = read_csv(b"Janeway ID,Article title\n1,a\x00b\n")
        self.assertEqual(workbook.sheet("Articles").rows[0].values["article title"], "ab")

    def test_a_huge_csv_cell_is_a_problem_and_the_limit_is_put_back(self):
        import csv

        before = csv.field_size_limit()
        workbook = read_csv(b"Janeway ID,Article title\n1," + b"x" * (spreadsheets.MAX_CELL_CHARS + 1) + b"\n")
        self.assertIn("longer than", workbook.problems[0]["message"])
        self.assertEqual(csv.field_size_limit(), before)

    def test_too_many_shared_strings_is_refused_before_loading(self):
        strings = b"".join(b"<si><t>s</t></si>" for _ in range(50))
        data = zip_bytes({
            "[Content_Types].xml": b"<Types/>",
            "xl/sharedStrings.xml": b"<sst>" + strings + b"</sst>",
        })
        original = spreadsheets.MAX_SHARED_STRINGS
        spreadsheets.MAX_SHARED_STRINGS = 10
        try:
            workbook = spreadsheets.read_xlsx(data, "big.xlsx")
        finally:
            spreadsheets.MAX_SHARED_STRINGS = original
        self.assertIn("different pieces of text", workbook.problems[0]["message"])

    def test_an_encrypted_zip_member_is_a_problem(self):
        data = bytearray(zip_bytes({"s.csv": b"Janeway ID\n1\n"}))
        # Set the "encrypted" flag in the local and central headers.
        for signature, offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
            at = bytes(data).find(signature)
            data[at + offset] |= 0x1
        job = self.check(SimpleUploadedFile("b.zip", bytes(data)))
        self.assertIn("password-protected", " ".join(self.problems(job)))

    def test_too_many_zip_members_is_a_problem(self):
        original = spreadsheets.MAX_ZIP_MEMBERS
        spreadsheets.MAX_ZIP_MEMBERS = 3
        try:
            members = {"s.csv": b"Janeway ID\n1\n"}
            members.update({"f{}.txt".format(n): b"x" for n in range(5)})
            job = self.check(SimpleUploadedFile("b.zip", zip_bytes(members)))
        finally:
            spreadsheets.MAX_ZIP_MEMBERS = original
        self.assertIn("more than the 3", " ".join(self.problems(job)))

    def test_a_long_renamed_label_stays_within_a_key(self):
        long = spreadsheets.renamed_label("x" * 80, "y" * 80)
        other = spreadsheets.renamed_label("x" * 80, "y" * 79 + "z")
        self.assertLessEqual(len(long), 100)
        self.assertNotEqual(long, other)
        self.assertTrue(values.NEW_KEY.match(long))


class DateTests(BatchTestCase):
    def test_noon_is_a_time_not_a_date(self):
        stored = timezone.make_aware(timezone.datetime(2024, 3, 1, 9, 0))
        self.assertFalse(values.same_moment(values.parse_date("2024-03-01 12:00"), stored))
        self.assertTrue(values.same_moment(values.parse_date("2024-03-01"), stored))

    def test_an_implausible_year_is_a_problem(self):
        with self.assertRaises(values.Invalid):
            values.parse_date("9999-12-31")
        with self.assertRaises(values.Invalid):
            values.parse_date("0001-01-01")


class CustomFieldTests(BatchTestCase):
    def make_field(self, name, kind, **kwargs):
        return submission_models.Field.objects.create(
            journal=self.journal, name=name, kind=kind, order=kwargs.pop("order", 1),
            required=False, **kwargs,
        )

    def test_a_checkbox_is_stored_as_janeway_stores_it(self):
        field = self.make_field("Agreed", "check")
        self.check_and_apply(self.articles_csv(["Janeway ID", "Agreed"], [str(self.article.pk), "Y"]))
        answer = submission_models.FieldAnswer.objects.get(article=self.article, field=field)
        self.assertEqual(answer.answer, "on")
        self.check_and_apply(self.articles_csv(["Janeway ID", "Agreed"], [str(self.article.pk), "N"]))
        self.assertFalse(submission_models.FieldAnswer.objects.filter(article=self.article, field=field).exists())

    def test_an_exported_checkbox_is_unchanged(self):
        field = self.make_field("Agreed", "check")
        submission_models.FieldAnswer.objects.create(field=field, article=self.article, answer="on")
        job = self.check(self.articles_csv(["Janeway ID", "Agreed"], [str(self.article.pk), "Y"]))
        self.assertEqual(job.summary["unchanged"], 1, self.describe(job))

    def test_an_email_answer_keeps_its_case(self):
        field = self.make_field("Contact", "email")
        self.check_and_apply(self.articles_csv(["Janeway ID", "Contact"], [str(self.article.pk), "Ann.Smith@Example.org"]))
        self.assertEqual(
            submission_models.FieldAnswer.objects.get(article=self.article, field=field).answer, "Ann.Smith@Example.org",
        )

    def test_an_old_answer_no_longer_a_choice_is_unchanged(self):
        field = self.make_field("Colour", "select", choices="Red|Green")
        submission_models.FieldAnswer.objects.create(field=field, article=self.article, answer="Blue")
        job = self.check(self.articles_csv(["Janeway ID", "Colour"], [str(self.article.pk), "Blue"]))
        self.assertEqual(self.problems(job), [])
        self.assertEqual(job.summary["unchanged"], 1, self.describe(job))

    def test_fields_sharing_a_name_both_get_their_ids(self):
        first = self.make_field("Notes", "text", order=1)
        second = self.make_field("Notes", "text", order=2)
        headers = [c.header for c in schema.columns(self.journal) if c.custom_field is not None]
        self.assertIn("Notes (custom field {})".format(first.pk), headers)
        self.assertIn("Notes (custom field {})".format(second.pk), headers)

    def test_two_answers_to_one_field_dont_stop_the_apply(self):
        field = self.make_field("Notes", "text")
        submission_models.FieldAnswer.objects.create(field=field, article=self.article, answer="a")
        submission_models.FieldAnswer.objects.create(field=field, article=self.article, answer="b")
        job = self.check_and_apply(self.articles_csv(["Janeway ID", "Notes"], [str(self.article.pk), "c"]))
        self.assertEqual(self.problems(job), [])
        self.assertEqual(
            list(submission_models.FieldAnswer.objects.filter(article=self.article, field=field).values_list("answer", flat=True)),
            ["c"],
        )


class PlannerTests(BatchTestCase):
    def test_titles_differing_only_in_html_are_the_same(self):
        rows = [["", "A <i>study</i>", "Smith"], ["", "A study", "Jones"]]
        job = self.check(self.articles_csv(["Janeway ID", "Article title", "Author surname"], *rows))
        warnings = [w["message"] for item in job.items.all() for w in item.warnings]
        self.assertEqual(sum("same title" in w for w in warnings), 2, warnings)

    def test_too_many_keywords_is_a_problem(self):
        words = ", ".join("word{}".format(n) for n in range(planner.MAX_KEYWORDS + 1))
        job = self.check(self.articles_csv(["Janeway ID", "Keywords"], [str(self.article.pk), words]))
        self.assertIn("can have at most {}".format(planner.MAX_KEYWORDS), " ".join(self.problems(job)))

    def test_long_values_are_shortened_in_the_preview_but_still_differ(self):
        base = "x" * (planner.SHOWN_MAX_CHARS + 50)
        first, second = planner.shortened(base + "a"), planner.shortened(base + "b")
        self.assertLess(len(first), planner.SHOWN_MAX_CHARS + 100)
        self.assertNotEqual(first, second)

    def test_an_issue_without_a_type_isnt_regular(self):
        issue = helpers.create_issue(self.journal, vol=9, number=9)
        issue.issue_type = None
        issue.save()
        self.assertFalse(planner.is_regular_issue(issue))

    def test_changing_the_institution_keeps_other_affiliations(self):
        other = core_models.ControlledAffiliation.objects.create(
            frozen_author=self.first_author, is_primary=False,
            organization=core_models.Organization.objects.create(),
        )
        self.check_and_apply(self.articles_csv(
            ["Janeway ID", "Author ID", "Author surname", "Author institution"],
            [str(self.article.pk), str(self.first_author.pk), "Darwin", "A New Institute"],
            [str(self.article.pk), str(self.second_author.pk), "Wallace", ""],
        ))
        self.assertTrue(core_models.ControlledAffiliation.objects.filter(pk=other.pk).exists())

    def test_an_existing_author_without_a_name_doesnt_stop_other_changes(self):
        self.first_author.first_name = ""
        self.first_author.last_name = ""
        self.first_author.save()
        job = self.check(self.articles_csv(
            ["Janeway ID", "Author ID", "Author biography"],
            [str(self.article.pk), str(self.first_author.pk), "A biography."],
            [str(self.article.pk), str(self.second_author.pk), ""],
        ))
        self.assertNotIn("would have no name", " ".join(self.problems(job)))

    def test_clearing_dois_lists_them_all(self):
        from identifiers import models as id_models

        id_models.Identifier.objects.create(article=self.article, id_type="doi", identifier="10.1234/one")
        id_models.Identifier.objects.create(article=self.article, id_type="doi", identifier="10.1234/two")
        job = self.check(self.articles_csv(["Janeway ID", "DOI"], [str(self.article.pk), "[clear]"]))
        old = [c["old"] for i in job.items.all() for c in i.changes if c["field"] == "DOI"]
        self.assertIn("10.1234/two", old[0])

    def test_a_second_galley_is_mentioned_only_when_replacing(self):
        html = b"<html><body><p>Hi</p></body></html>"
        data = xlsx_bytes({"Articles": [["Janeway ID", "HTML galley"], [self.article.pk, "a.html"]]})
        upload = zip_bytes({"s.xlsx": data, "a.html": html})
        self.check_and_apply(SimpleUploadedFile("b.zip", upload))
        first = core_models.Galley.objects.get(article=self.article, type="html")
        core_models.Galley.objects.create(article=self.article, type="html", label="HTML 2", file=first.file)
        again = self.check(SimpleUploadedFile("b.zip", upload))
        warnings = [w["message"] for item in again.items.all() for w in item.warnings]
        self.assertFalse(any("galleys" in w for w in warnings), warnings)


class NeverAppliedTwiceTests(BatchTestCase):
    def test_a_run_that_lost_the_job_rolls_back(self):
        from unittest import mock

        from plugins.batch import jobs
        from plugins.batch.models import Job

        job = self.check(self.articles_csv(["Janeway ID", "Rights"], [str(self.article.pk), "Lost"]))
        real = jobs.owner_check

        def taken_meanwhile(job, applied_at):
            mark = real(job, applied_at)

            def mark_applied():
                # Failed as stuck by housekeeping while the apply ran.
                Job.objects.filter(pk=job.pk).update(started=None)
                mark()

            return mark_applied

        with mock.patch.object(jobs, "owner_check", taken_meanwhile):
            jobs.start_apply(job)
        self.article.refresh_from_db()
        self.assertNotEqual(self.article.rights, "Lost")
        self.assertIsNone(jobs.committed_applied(job))


class OtherJournalTests(BatchTestCase):
    def setUp(self):
        super().setUp()
        self.job = self.check(self.articles_csv(["Janeway ID", "Rights"], [str(self.article.pk), "Mine"]))
        self.client.force_login(self.other_editor)

    def post(self, name, **kwargs):
        from django.urls import reverse

        return self.client.post(reverse(name, kwargs=kwargs), {}, SERVER_NAME="testserver")

    def test_other_journals_editors_cant_act_on_a_job(self):
        from plugins.batch.models import Job

        for name in ("batch_job_apply", "batch_job_discard", "batch_queue_cancel"):
            response = self.post(name, job_id=self.job.pk)
            self.assertIn(response.status_code, (302, 403, 404), name)
        self.assertTrue(Job.objects.filter(pk=self.job.pk).exists())
        self.job.refresh_from_db()
        self.assertFalse(self.job.is_applied)
        self.article.refresh_from_db()
        self.assertNotEqual(self.article.rights, "Mine")

    def test_other_journals_editors_cant_download(self):
        from django.urls import reverse

        response = self.client.get(
            reverse("batch_job_download", kwargs={"job_id": self.job.pk, "which": "upload"}),
            SERVER_NAME="testserver",
        )
        self.assertIn(response.status_code, (302, 403, 404))
        self.assertNotIn(b"Mine", b"".join(getattr(response, "streaming_content", [response.content])))
