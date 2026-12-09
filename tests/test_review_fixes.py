"""Regression tests for the findings of the plugin's review: the import
pipeline, the spreadsheet reader and the job runner."""

import io
import os
import tempfile
from unittest import mock

import openpyxl
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from core import models as core_models
from journal import models as journal_models
from submission import models as submission_models
from utils.testing import helpers

from plugins.batch import exporter, jobs, layout, planner, spreadsheets
from plugins.batch.models import Job
from plugins.batch.tests.test_batch import BatchTestCase, reload_urls, xlsx_bytes, zip_bytes


def read_csv(text):
    workbook = spreadsheets.Workbook(format=spreadsheets.CSV)
    spreadsheets.read_csv_into(workbook, text.encode(), "file.csv")
    return workbook


class SpreadsheetLimitTests(BatchTestCase):
    def test_a_cell_far_to_the_right_doesnt_pad_every_row(self):
        book = openpyxl.Workbook()
        sheet = book.active
        sheet.title = "Articles"
        sheet.append(["Janeway ID", "Article title"])
        for row in range(2, 200):
            sheet.cell(row=row, column=16384, value="x")
        buffer = io.BytesIO()
        book.save(buffer)
        workbook = spreadsheets.read_xlsx(buffer.getvalue(), "wide.xlsx")
        self.assertEqual(workbook.problems, [])
        self.assertEqual(workbook.sheet("Articles").headers, ["Janeway ID", "Article title"])

    @override_settings(BATCH_MAX_ROWS=3)
    def test_too_many_rows_is_a_problem(self):
        workbook = read_csv("Janeway ID\n1\n2\n3\n4\n")
        self.assertIn("more than 3 rows", workbook.problems[0]["message"])

    @override_settings(BATCH_MAX_ROWS=3)
    def test_blank_rows_past_the_limit_are_ignored(self):
        workbook = read_csv("Janeway ID\n1\n\n\n\n\n")
        self.assertEqual(workbook.problems, [])

    @override_settings(BATCH_MAX_CELLS=5)
    def test_too_many_cells_is_a_problem(self):
        workbook = read_csv("Janeway ID,Article title\n1,a\n2,b\n")
        self.assertIn("too many cells", workbook.problems[0]["message"])

    def test_csv_columns_past_the_limit_are_a_problem(self):
        workbook = read_csv("Janeway ID" + "," * spreadsheets.MAX_COLUMNS + "x\n1\n")
        self.assertIn("has columns past column", workbook.problems[0]["message"])

    def test_a_list_value_starting_with_equals_is_text(self):
        path = os.path.join(tempfile.mkdtemp(dir=self.files_root), "out.xlsx")
        spreadsheets.write_xlsx(path, {"Articles": []}, {"Articles": []},
                                lists={"Sections": ["=HYPERLINK(\"http://x\")"]})
        cell = openpyxl.load_workbook(path)[spreadsheets.LISTS_SHEET].cell(row=2, column=1)
        self.assertEqual(cell.data_type, "s")


class PlannerFixTests(BatchTestCase):
    def test_many_new_articles_with_one_title_get_one_warning_each(self):
        rows = [["", "Book Review", "Smith{}".format(n), "Abstract {}".format(n)] for n in range(40)]
        job = self.check(self.articles_csv(["Janeway ID", "Article title", "Author surname", "Abstract"], *rows))
        for item in job.items.all():
            same = [w for w in item.warnings if "same title" in w["message"]]
            self.assertEqual(len(same), 1, item.warnings)
            self.assertIn("and 34 more", same[0]["message"])

    def test_an_html_galley_uploaded_again_is_unchanged(self):
        html = b'<html><head><meta charset="utf-8"><style>p{}</style></head><body><p>Hi</p></body></html>'
        data = xlsx_bytes({"Articles": [["Janeway ID", "HTML galley"], [self.article.pk, "a.html"]]})
        upload = zip_bytes({"s.xlsx": data, "a.html": html})
        self.check_and_apply(SimpleUploadedFile("b.zip", upload))
        again = self.check(SimpleUploadedFile("b.zip", upload))
        self.assertEqual(again.summary["unchanged"], 1, self.describe(again))

    def test_a_title_that_grows_when_stored_is_a_problem(self):
        title = "A & B " * 166
        job = self.check(self.articles_csv(["Janeway ID", "Article title"], [str(self.article.pk), title]))
        self.assertIn("stored as HTML codes", " ".join(self.problems(job)))

    def test_a_section_name_with_double_spaces_matches(self):
        job = self.check(self.articles_csv(["Janeway ID", "Article section"], [str(self.article.pk), "Reviews "]))
        job2 = self.check(self.articles_csv(["Janeway ID", "Article section"], [str(self.article.pk), "Re views"]))
        self.assertEqual(self.problems(job), [])
        self.assertEqual(job.items.get().warnings, [])
        # "Re views" is another name, so it would be a new section.
        self.assertIn("applying will create it", " ".join(w["message"] for w in job2.items.get().warnings))
        named = submission_models.Section.objects.create(journal=self.journal, name="Book Reviews")
        job3 = self.check(self.articles_csv(["Janeway ID", "Article section"], [str(self.article.pk), "Book  Reviews"]))
        self.assertEqual(self.problems(job3), [])
        self.assertTrue(any(c["new"] == named.name for i in job3.items.all() for c in i.changes))

    def test_issue_title_moves_between_issues_with_one_number(self):
        self.issue.issue_title = "Special A"
        self.issue.save()
        # Not helpers.create_issue, which would return self.issue again.
        other = journal_models.Issue.objects.create(
            journal=self.journal, volume=3, issue="2", issue_title="Special B",
            issue_type=self.issue.issue_type, date=self.issue.date,
        )
        self.check_and_apply(self.articles_csv(
            ["Janeway ID", "Volume number", "Issue number", "Issue title"],
            [str(self.article.pk), "3", "2", "Special B"],
        ))
        self.article.refresh_from_db()
        self.assertEqual(self.article.primary_issue, other)

    def test_a_mistyped_issue_title_doesnt_move_the_article(self):
        helpers.create_issue(self.journal, vol=3, number=2)
        job = self.check(self.articles_csv(
            ["Janeway ID", "Volume number", "Issue number", "Issue title"],
            [str(self.article.pk), "3", "2", "Not a title"],
        ))
        self.assertEqual(job.summary["unchanged"], 1, self.describe(job))

    def test_clearing_the_institution_removes_every_affiliation(self):
        core_models.ControlledAffiliation.objects.create(
            frozen_author=self.first_author, is_primary=False,
            organization=core_models.Organization.objects.create(),
        )
        self.check_and_apply(self.articles_csv(
            ["Janeway ID", "Author ID", "Author surname", "Author institution"],
            [str(self.article.pk), str(self.first_author.pk), "Darwin", "[clear]"],
            [str(self.article.pk), str(self.second_author.pk), "Wallace", ""],
        ))
        self.assertFalse(core_models.ControlledAffiliation.objects.filter(frozen_author=self.first_author).exists())

    def test_an_institution_named_as_in_ror_shows_the_link(self):
        core_models.Country.objects.get_or_create(code="FR", defaults={"name": "France"})
        organization = core_models.Organization.objects.create(ror_id="05f82e368")
        core_models.OrganizationName.objects.create(value="Example ROR University", label_for=organization)
        job = self.check(self.articles_csv(
            ["Janeway ID", "Author ID", "Author surname", "Author institution", "Author country"],
            [str(self.article.pk), str(self.first_author.pk), "Darwin", "Example ROR University", "FR"],
            [str(self.article.pk), str(self.second_author.pk), "Wallace", ""],
        ))
        item = job.items.get()
        self.assertTrue(any(c["field"].endswith("ROR") for c in item.changes), item.changes)
        self.assertTrue(any("is in Janeway's ROR data" in w["message"] for w in item.warnings), item.warnings)

    def test_a_new_institution_gets_its_own_organisation(self):
        shared = core_models.Organization.objects.create()
        core_models.OrganizationName.objects.create(value="Shared Institute", custom_label_for=shared)
        self.check_and_apply(self.articles_csv(
            ["Janeway ID", "Author ID", "Author surname", "Author institution", "Author country"],
            [str(self.article.pk), str(self.first_author.pk), "Darwin", "Shared Institute", ""],
            [str(self.article.pk), str(self.second_author.pk), "Wallace", ""],
        ))
        affiliation = core_models.ControlledAffiliation.objects.get(frozen_author=self.first_author)
        self.assertNotEqual(affiliation.organization_id, shared.pk)

    def test_linking_an_author_to_an_account_is_shown(self):
        helpers.create_user("wallace@example.org", ["author"], journal=self.journal)
        job = self.check(self.articles_csv(
            ["Janeway ID", "Author ID", "Author surname", "Author is primary (Y/N)"],
            [str(self.article.pk), str(self.first_author.pk), "Darwin", "N"],
            [str(self.article.pk), str(self.second_author.pk), "Wallace", "Y"],
        ))
        changes = [c["field"] for c in job.items.get().changes]
        self.assertIn("Alfred Wallace: Account", changes)

    def test_an_excel_error_in_the_id_with_a_title_stays_a_problem(self):
        data = xlsx_bytes({"Articles": [
            ["Janeway ID", "Article title", "Author surname"], ["#REF!", "On Things", "Smith"],
        ]})
        job = self.check(SimpleUploadedFile("s.xlsx", data))
        self.assertIn("#REF!", " ".join(p["message"] for p in job.file_problems))

    def test_a_filled_down_title_is_a_further_author(self):
        job = self.check(self.articles_csv(
            ["Janeway ID", "Article title", "Author surname"],
            ["", "A new article", "First"],
            ["", "A new article", "Second"],
        ))
        self.assertEqual(job.items.count(), 1, self.describe(job))
        self.assertIn("further author", " ".join(w["message"] for w in job.summary["file_warnings"]))

    def test_planning_takes_the_same_queries_for_more_articles(self):
        for n in range(4):
            helpers.create_article(self.journal, title="More {}".format(n), stage=submission_models.STAGE_PUBLISHED)

        def queries(ids):
            folder = tempfile.mkdtemp(dir=self.files_root)
            path = exporter.export(self.journal, submission_models.Article.objects.filter(pk__in=ids),
                                   os.path.join(folder, "x"), "csv", False)
            workbook = spreadsheets.read_upload(path, "x.csv")
            layout.convert(workbook)
            with CaptureQueriesContext(connection) as captured:
                planner.build_plan(self.journal, workbook)
            return len(captured.captured_queries)

        # The article with authors and affiliations first: with only an
        # article without them, Django skips the nested prefetches.
        ids = [self.article.pk] + list(
            submission_models.Article.objects.filter(journal=self.journal).exclude(pk=self.article.pk)
            .values_list("pk", flat=True)
        )
        self.assertEqual(queries(ids[:1]), queries(ids))


class JobRunnerFixTests(BatchTestCase):
    def running_job(self, **fields):
        return Job.objects.create(
            journal=self.journal, created_by=self.editor, kind=Job.KIND_IMPORT,
            step=Job.STEP_CHECK, state=Job.STATE_RUNNING,
            started=timezone.now() - timezone.timedelta(hours=7), **fields,
        )

    def test_a_run_failed_as_stale_cant_overwrite_its_result(self):
        job = self.running_job()
        live = Job.objects.get(pk=job.pk)
        jobs.fail_stale_jobs()
        job.refresh_from_db()
        self.assertEqual(job.state, Job.STATE_FAILED)
        live.state = Job.STATE_DONE
        live.message = ""
        jobs.save_result(live)
        job.refresh_from_db()
        self.assertEqual(job.state, Job.STATE_FAILED)

    def test_a_stale_apply_that_committed_is_done(self):
        job = self.running_job()
        Job.objects.filter(pk=job.pk).update(step=Job.STEP_APPLY, applied=timezone.now())
        jobs.fail_stale_jobs()
        job.refresh_from_db()
        self.assertEqual(job.state, Job.STATE_DONE)

    def test_committed_applied_reads_the_database(self):
        job = self.running_job()
        self.assertIsNone(jobs.committed_applied(job))
        Job.objects.filter(pk=job.pk).update(applied=timezone.now())
        self.assertIsNotNone(jobs.committed_applied(job))

    def test_an_old_failed_export_folder_is_deleted(self):
        job = Job.objects.create(
            journal=self.journal, created_by=self.editor, kind=Job.KIND_EXPORT, step=Job.STEP_EXPORT,
            state=Job.STATE_FAILED, finished=timezone.now() - timezone.timedelta(days=60),
        )
        os.makedirs(job.directory)
        with open(os.path.join(job.directory, "partial.zip"), "wb") as f:
            f.write(b"partial")
        jobs.purge_old_files()
        self.assertFalse(os.path.exists(job.directory))
        job.refresh_from_db()
        self.assertTrue(job.files_purged)

    def test_one_housekeeping_step_failing_doesnt_stop_the_rest(self):
        with mock.patch.object(jobs, "fail_stale_jobs", side_effect=RuntimeError("boom")), \
                mock.patch.object(jobs, "purge_old_files") as purge:
            jobs.housekeeping(force=True)
        purge.assert_called_once()

    @override_settings(BATCH_MAX_FILES_GB=0)
    def test_a_full_journal_cant_upload_more(self):
        self.assertIn("Discard jobs", jobs.space_problem(self.journal, 1))


class ViewFixTests(BatchTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        from utils import models as utils_models

        from plugins.batch import plugin_settings

        plugin_settings.install()
        utils_models.Plugin.objects.filter(name="batch").update(enabled=True)

    def setUp(self):
        super().setUp()
        reload_urls()
        self.client.force_login(self.editor)

    def test_the_template_has_the_galley_columns(self):
        from django.urls import reverse

        response = self.client.get(reverse("batch_template", args=["csv"]), SERVER_NAME="testserver")
        header = b"".join(response.streaming_content).decode("utf-8-sig").splitlines()[0]
        self.assertIn("PDF galley", header)
