import csv
import io
import os
import shutil
import tempfile
import zipfile
from unittest import mock

import openpyxl
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from core import files, models as core_models
from identifiers import models as id_models
from submission import models as submission_models
from utils.testing import helpers

from plugins.batch import jobs, spreadsheets
from plugins.batch.models import Job, JobItem



def csv_upload(name, text, encoding="utf-8"):
    return SimpleUploadedFile(name, text.encode(encoding), content_type="text/csv")


def xlsx_bytes(sheets):
    """sheets: {name: [header row, row, …]}"""
    book = openpyxl.Workbook()
    book.remove(book.active)
    for name, rows in sheets.items():
        ws = book.create_sheet(name)
        for row in rows:
            ws.append(row)
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def zip_bytes(members):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return buffer.getvalue()


@override_settings(BATCH_JOB_BACKEND="inline")
class BatchTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.press = helpers.create_press()
        cls.journal, cls.other_journal = helpers.create_journals()
        cls.editor = helpers.create_editor(cls.journal)
        cls.other_editor = helpers.create_editor(cls.other_journal, email="other@example.org")
        cls.section = helpers.create_section(cls.journal, name="Articles", plural="Articles")
        cls.reviews = helpers.create_section(cls.journal, name="Reviews", plural="Reviews")
        cls.licence = submission_models.Licence.objects.create(
            journal=cls.journal, name="Creative Commons Attribution 4.0",
            short_name="CC BY 4.0", url="https://creativecommons.org/licenses/by/4.0/",
        )
        cls.article = helpers.create_article(
            cls.journal,
            title="The original title",
            abstract="An abstract.",
            section=cls.section,
            stage=submission_models.STAGE_PUBLISHED,
            date_published=timezone.make_aware(timezone.datetime(2024, 5, 1, 12)),
            license=cls.licence,
            first_page=1,
            last_page=20,
        )
        cls.issue = helpers.create_issue(cls.journal, vol=3, number=2, articles=[cls.article])
        cls.article.primary_issue = cls.issue
        cls.article.save()
        id_models.Identifier.objects.create(
            article=cls.article, id_type="doi", identifier="10.1234/orig.1",
        )
        for order, word in enumerate(["history", "science"], start=1):
            keyword = submission_models.Keyword.objects.create(word=word)
            submission_models.KeywordArticle.objects.create(
                article=cls.article, keyword=keyword, order=order,
            )
        cls.author_account = helpers.create_user("darwin@example.org", ["author"], journal=cls.journal)
        cls.first_author = helpers.create_frozen_author(
            cls.article, first_name="Charles", last_name="Darwin",
            frozen_email="darwin@example.org", frozen_orcid="", name_suffix="", order=1,
        )
        cls.first_author.author = cls.author_account
        cls.first_author.save()
        core_models.ControlledAffiliation.get_or_create_without_ror(
            institution="University of Cambridge", department="Botany",
            frozen_author=cls.first_author,
        )
        cls.second_author = helpers.create_frozen_author(
            cls.article, first_name="Alfred", last_name="Wallace",
            frozen_email="wallace@example.org", frozen_orcid="", name_suffix="", order=2,
        )
        cls.article.correspondence_author = cls.author_account
        cls.article.save()
        cls.custom_field = submission_models.Field.objects.create(
            journal=cls.journal, name="Funding statement", kind="text", order=1,
            help_text="",
        )
        submission_models.FieldAnswer.objects.create(
            field=cls.custom_field, article=cls.article, answer="Funded by the Royal Society.",
        )
        cls.other_article = helpers.create_article(cls.other_journal, title="Elsewhere")

    def setUp(self):
        super().setUp()
        # Job files go to a folder of their own, never the install's real
        # files/batch, which tests would otherwise delete.
        self.files_root = tempfile.mkdtemp(prefix="batch-test-")
        self.files_override = override_settings(BATCH_FILES_ROOT=self.files_root)
        self.files_override.enable()

    def tearDown(self):
        self.files_override.disable()
        shutil.rmtree(self.files_root, ignore_errors=True)
        super().tearDown()

    def check(self, uploaded):
        job = jobs.start_import(self.journal, self.editor, uploaded)
        job.refresh_from_db()
        return job

    def check_and_apply(self, uploaded):
        job = self.check(uploaded)
        self.assertTrue(job.can_apply, self.describe(job))
        jobs.start_apply(job)
        job.refresh_from_db()
        self.assertTrue(job.is_applied, self.describe(job))
        return job

    def describe(self, job):
        return "status={} message={} problems={} file_problems={} detail={}".format(
            job.status(), job.message,
            [p for item in job.items.all() for p in item.problems],
            job.file_problems, job.error_detail[-1500:],
        )

    def export_job(self, file_format=spreadsheets.XLSX, include_files=False, **options):
        job = jobs.start_export(self.journal, self.editor, dict(
            {"scope": "all", "format": file_format, "files": include_files}, **options,
        ))
        job.refresh_from_db()
        self.assertEqual(job.state, Job.STATE_DONE, self.describe(job))
        return job

    def articles_csv(self, header, *rows):
        buffer = io.StringIO()
        csv.writer(buffer, lineterminator="\n").writerows([header, *rows])
        return csv_upload("articles.csv", buffer.getvalue())

    def problems(self, job):
        return [p["message"] for p in job.file_problems] + [
            p["message"] for item in job.items.all() for p in item.problems
        ]


class ReadingTests(BatchTestCase):
    def test_csv_that_isnt_utf8_is_rejected_with_its_line(self):
        job = self.check(csv_upload(
            "articles.csv", "Janeway ID,Article title\n{},Café\n".format(self.article.pk),
            encoding="latin-1",
        ))
        self.assertEqual(job.status(), "Needs fixing")
        [message] = self.problems(job)
        self.assertIn("isn't saved as UTF-8", message)
        self.assertIn("line 2", message)
        self.assertIn("CSV UTF-8", message)

    def test_csv_with_byte_order_mark_is_read(self):
        upload = SimpleUploadedFile(
            "articles.csv",
            "﻿Janeway ID,Article title\n{},Café\n".format(self.article.pk).encode("utf-8"),
        )
        self.check_and_apply(upload)
        self.article.refresh_from_db()
        self.assertEqual(self.article.title, "Café")

    def test_semicolon_csv_is_explained(self):
        job = self.check(csv_upload("articles.csv", "Janeway ID;Article title\n1;x\n"))
        self.assertIn("semicolons", self.problems(job)[0])

    def test_excel_float_ids_match(self):
        data = xlsx_bytes({"Articles": [["Janeway ID", "Journal title override"], [float(self.article.pk), "New"]]})
        job = self.check(SimpleUploadedFile("edit.xlsx", data))
        self.assertTrue(job.can_apply, self.describe(job))
        self.assertEqual(job.summary["update"], 1)

    def test_unknown_column_is_a_warning(self):
        job = self.check(self.articles_csv(["Janeway ID", "Titel"], [str(self.article.pk), "x"]))
        self.assertFalse(job.problem_count)
        self.assertIn("Titel", job.summary["file_warnings"][0]["message"])

    def test_old_excel_format_is_refused_with_advice(self):
        job = self.check(SimpleUploadedFile("old.xls", b"\xd0\xcf\x11\xe0"))
        self.assertIn(".xlsx", self.problems(job)[0])


class MatchingTests(BatchTestCase):
    """An ID that doesn't resolve is always an error, never a new article."""

    def test_unknown_id_is_a_problem_not_a_new_article(self):
        before = submission_models.Article.objects.count()
        job = self.check(self.articles_csv(["Janeway ID", "Article title"], ["999999", "Ghost"]))
        self.assertIn("no article with Janeway ID 999999", self.problems(job)[0])
        self.assertFalse(job.can_apply)
        self.assertEqual(submission_models.Article.objects.count(), before)

    def test_article_in_another_journal_is_not_found(self):
        job = self.check(self.articles_csv(["Janeway ID", "Article title"], [str(self.other_article.pk), "Mine"]))
        self.assertIn("no article with Janeway ID", self.problems(job)[0])

    def test_blank_id_with_a_title_is_a_new_article(self):
        before = submission_models.Article.objects.count()
        job = self.check(self.articles_csv(["Janeway ID", "Article title"], ["", "Untitled"]))
        self.assertIn("A new article needs an Article section", self.problems(job)[0])
        self.assertEqual(submission_models.Article.objects.count(), before)

    def test_blank_id_without_a_title_is_a_problem(self):
        job = self.check(self.articles_csv(["Janeway ID", "Article title", "Author surname"], ["", "", "Okafor"]))
        self.assertIn("there's no article above it", self.problems(job)[0])

    def test_whitespace_around_id_is_ignored(self):
        job = self.check(self.articles_csv(["Janeway ID", "Journal title override"], [" {} ".format(self.article.pk), "x"]))
        self.assertEqual(job.summary["update"], 1, self.describe(job))

    def test_same_id_twice_is_a_problem(self):
        job = self.check(self.articles_csv(
            ["Janeway ID", "Journal title override"], [str(self.article.pk), "a"], ["new-1", ""],
            [str(self.article.pk), "b"],
        ))
        self.assertIn("also on row 2", " ".join(self.problems(job)))

    def test_new_article_with_an_existing_doi_points_to_it(self):
        job = self.check(self.articles_csv(
            ["Janeway ID", "Article title", "Article section", "DOI"], ["new-1", "Copy", "Articles", "10.1234/orig.1"],
        ))
        message = self.problems(job)[0]
        self.assertIn("already belongs to article {}".format(self.article.pk), message)
        self.assertIn("use Janeway ID {}".format(self.article.pk), message)

    def test_new_article_with_an_existing_title_is_warned(self):
        job = self.check(self.articles_csv(
            ["Janeway ID", "Article title", "Article section"], ["new-1", "The original title", "Articles"],
        ))
        item = job.items.get()
        self.assertTrue(any("already has this title" in w["message"] for w in item.warnings))

    def test_reimporting_a_result_updates_rather_than_duplicates(self):
        first = self.check_and_apply(self.articles_csv(
            ["Janeway ID", "Article title", "Article section"], ["new-1", "Brand new", "Articles"],
        ))
        created = first.items.get().article
        with open(first.result_path, "rb") as f:
            data = f.read()
        before = submission_models.Article.objects.count()
        second = self.check(SimpleUploadedFile(first.result_name, data))
        self.assertEqual(second.summary["unchanged"], 1, self.describe(second))
        self.assertEqual(second.items.get().article, created)
        self.assertEqual(submission_models.Article.objects.count(), before)


class UpdateTests(BatchTestCase):
    def test_blank_cell_keeps_value_and_clear_empties_it(self):
        self.check_and_apply(self.articles_csv(
            ["Janeway ID", "Article title", "Article abstract", "First page"],
            [str(self.article.pk), "", "[clear]", "5"],
        ))
        self.article.refresh_from_db()
        self.assertEqual(self.article.title, "The original title")
        self.assertFalse(self.article.abstract)
        self.assertEqual(self.article.first_page, 5)

    def test_preview_lists_old_and_new_values(self):
        job = self.check(self.articles_csv(["Janeway ID", "Article title"], [str(self.article.pk), "Better"]))
        change = job.items.get().changes[0]
        self.assertEqual(
            (change["field"], change["old"], change["new"]), ("Article title", "The original title", "Better"),
        )
        self.article.refresh_from_db()
        self.assertEqual(self.article.title, "The original title", "Checking must not change anything")

    def test_ambiguous_date_is_explained(self):
        job = self.check(self.articles_csv(["Janeway ID", "Date accepted"], [str(self.article.pk), "03/04/22"]))
        message = self.problems(job)[0]
        self.assertIn("YYYY-MM-DD", message)
        self.assertEqual(job.items.get().problems[0]["column"], "Date accepted")
        self.assertEqual(job.items.get().problems[0]["row"], 2)

    def test_unknown_section_is_created_with_a_warning(self):
        job = self.check(self.articles_csv(["Janeway ID", "Article section"], [str(self.article.pk), "Essays"]))
        self.assertEqual(self.problems(job), [])
        self.assertIn("applying will create it", " ".join(w["message"] for w in job.items.get().warnings))

    def test_stage_of_existing_article_cant_change(self):
        job = self.check(self.articles_csv(["Janeway ID", "Stage"], [str(self.article.pk), "Accepted"]))
        self.assertIn("workflow", self.problems(job)[0])

    def test_keywords_doi_licence_issue_and_custom_field(self):
        self.check_and_apply(self.articles_csv(
            ["Janeway ID", "Keywords", "DOI", "Licence", "Volume number", "Issue number", "Issue title", "Funding statement"],
            [str(self.article.pk), "science, evolution", "https://doi.org/10.1234/new.2",
             "[clear]", "4", "1", "Special", "None."],
        ))
        self.article.refresh_from_db()
        self.assertEqual([k.word for k in self.article.keywords.all()], ["science", "evolution"])
        self.assertEqual(self.article.get_doi(), "10.1234/new.2")
        self.assertIsNone(self.article.license)
        self.assertEqual((self.article.primary_issue.volume, self.article.primary_issue.issue), (4, "1"))
        self.assertEqual(self.article.primary_issue.issue_title, "Special")
        self.assertNotIn(self.article, self.issue.articles.all())
        self.assertEqual(
            submission_models.FieldAnswer.objects.get(field=self.custom_field, article=self.article).answer,
            "None.",
        )

    def test_issues_sharing_a_number(self):
        issue_type = self.issue.issue_type
        twin = helpers.create_issue(self.journal, vol=7, number=1)
        twin.issue_title = "Spring"
        twin.save()
        from journal import models as journal_models

        autumn = journal_models.Issue.objects.create(
            journal=self.journal, volume=7, issue="1", issue_title="Autumn", issue_type=issue_type,
        )
        ambiguous = self.check(self.articles_csv(["Janeway ID", "Volume number", "Issue number"], [str(self.article.pk), "7", "1"]))
        self.assertIn("2 issues numbered Volume 7, Issue 1", self.problems(ambiguous)[0])
        self.assertIn("Spring", self.problems(ambiguous)[0])

        self.check_and_apply(self.articles_csv(
            ["Janeway ID", "Volume number", "Issue number", "Issue title"], [str(self.article.pk), "7", "1", "Autumn"],
        ))
        self.article.refresh_from_db()
        self.assertEqual(self.article.primary_issue, autumn)
        again = self.check(self.articles_csv(["Janeway ID", "Volume number", "Issue number"], [str(self.article.pk), "7", "1"]))
        self.assertEqual(again.status(), "Nothing to change", self.describe(again))

    def test_invalid_stored_doi_round_trips(self):
        id_models.Identifier.objects.filter(article=self.article, id_type="doi").update(identifier="/bad.8")
        job = self.check(self.articles_csv(["Janeway ID", "DOI"], [str(self.article.pk), "/bad.8"]))
        self.assertEqual(job.status(), "Nothing to change", self.describe(job))

    def test_repeated_keyword_is_not_a_change(self):
        job = self.check(self.articles_csv(["Janeway ID", "Keywords"], [str(self.article.pk), "history, science, history"]))
        self.assertEqual(job.status(), "Nothing to change", self.describe(job))

    def test_changed_after_check_is_not_applied(self):
        job = self.check(self.articles_csv(["Janeway ID", "Journal title override"], [str(self.article.pk), "From the file"]))
        submission_models.Article.objects.filter(pk=self.article.pk).update(publication_title="Edited in Janeway")
        jobs.start_apply(job)
        job.refresh_from_db()
        self.assertEqual(job.step, Job.STEP_CHECK)
        self.assertIn("edited in Janeway", job.message)
        self.article.refresh_from_db()
        self.assertEqual(self.article.publication_title, "Edited in Janeway")
        self.assertEqual(job.items.get().changes[0]["old"], "Edited in Janeway")

    def test_failure_while_applying_changes_nothing(self):
        job = self.check(self.articles_csv(
            ["Janeway ID", "Article title", "Article section"],
            [str(self.article.pk), "Changed", ""],
            ["new-1", "Brand new", "Articles"],
        ))
        before = submission_models.Article.objects.count()
        with mock.patch("plugins.batch.applier.create_article", side_effect=RuntimeError("boom")):
            jobs.start_apply(job)
        job.refresh_from_db()
        self.assertEqual(job.state, Job.STATE_FAILED)
        self.assertIn("nothing was changed", job.message)
        self.assertIn("boom", job.error_detail)
        self.article.refresh_from_db()
        self.assertEqual(self.article.title, "The original title")
        self.assertEqual(submission_models.Article.objects.count(), before)


class NewArticleTests(BatchTestCase):
    def test_new_article_with_authors_including_a_corporate_one(self):
        data = xlsx_bytes({
            "Articles": [
                ["Janeway ID", "Article title", "Article section", "Stage", "Date published", "Volume number", "Issue number",
                 "Author given name", "Author surname", "Author email", "Author institution", "Author is corporate (Y/N)", "Author is primary (Y/N)"],
                ["new-1", "Fresh", "Reviews", "Published", "2024-06-01", 5, 1,
                 "Charles", "Darwin", "Darwin@example.org", "Cambridge", "N", "Y"],
                [None, None, None, None, None, None, None,
                 None, None, None, "The Linnean Society", "Y", None],
            ],
        })
        before = submission_models.Article.objects.count()
        job = self.check_and_apply(SimpleUploadedFile("new.xlsx", data))
        self.assertEqual(submission_models.Article.objects.count(), before + 1)
        article = job.items.get().article
        self.assertEqual(article.section, self.reviews)
        self.assertEqual(article.stage, submission_models.STAGE_PUBLISHED)
        self.assertEqual(article.primary_issue.volume, 5)
        authors = list(article.frozen_authors().order_by("order"))
        self.assertEqual([a.last_name for a in authors], ["Darwin", ""])
        self.assertEqual(authors[0].author, self.author_account)
        self.assertEqual(authors[0].institution, "Cambridge")
        self.assertTrue(authors[1].is_corporate)
        self.assertEqual(authors[1].corporate_name, "The Linnean Society")
        self.assertEqual(article.correspondence_author, self.author_account)
        self.assertTrue(job.result_name.endswith(".xlsx"))

    def test_new_article_needs_title_and_published_date(self):
        job = self.check(self.articles_csv(
            ["Janeway ID", "Article section", "Stage"], ["new-1", "Articles", "Published"],
        ))
        problems = self.problems(job)
        self.assertIn("A new article needs an Article title.", problems)
        self.assertIn("A published article needs a Date published.", problems)

    def test_author_rows_repeat_the_id_or_leave_it_blank(self):
        job = self.check(self.articles_csv(
            ["Janeway ID", "Article title", "Article section", "Author surname"],
            ["new-1", "A", "Articles", "First"],
            ["new-1", "", "", "Second"],
            ["", "", "", "Third"],
        ))
        item = job.items.get()
        self.assertEqual(item.rows, {"Articles": [2, 3, 4]})
        fields = [c["field"] for c in item.changes]
        self.assertIn("New author: Second", fields)
        self.assertIn("New author: Third", fields)
        self.assertNotIn("Author order", fields)

    def test_article_fields_on_an_author_row_are_a_problem(self):
        job = self.check(self.articles_csv(
            ["Janeway ID", "Article title", "Journal title override", "Author surname"],
            ["new-1", "A", "", "First"],
            ["", "", "B", "Second"],
        ))
        self.assertIn("so it can only hold an author. Put Journal title override on row 2", self.problems(job)[0])

    def test_rows_of_an_article_must_be_together(self):
        job = self.check(self.articles_csv(
            ["Janeway ID", "Journal title override"],
            [str(self.article.pk), "x"],
            ["new-1", ""],
            [str(self.article.pk), ""],
        ))
        self.assertIn("Keep all of an article's rows together", " ".join(self.problems(job)))

    def test_blank_id_with_a_title_below_an_article_is_a_new_article(self):
        job = self.check(self.articles_csv(
            ["Janeway ID", "Article title", "Article section"],
            [str(self.article.pk), "", ""],
            ["", "A new article", "Articles"],
        ))
        self.assertTrue(job.can_apply, self.describe(job))
        self.assertEqual(job.summary["create"], 1)

    def test_written_new_labels_are_not_reused(self):
        job = self.check(self.articles_csv(
            ["Janeway ID", "Article title", "Article section"],
            ["", "Blank ID", "Articles"],
            ["new-1", "Written label", "Articles"],
        ))
        self.assertTrue(job.can_apply, self.describe(job))
        self.assertEqual(job.summary["create"], 2)
        self.assertEqual(
            sorted(job.items.values_list("key", "title")),
            [("new-1", "Written label"), ("new-2", "Blank ID")],
        )

    def test_first_row_without_an_id(self):
        job = self.check(self.articles_csv(["Janeway ID", "Author surname"], ["", "Orphan"]))
        self.assertIn("there's no article above it", self.problems(job)[0])

    def test_journal_code_must_match(self):
        job = self.check(self.articles_csv(
            ["Janeway ID", "Journal code", "Journal title override"], [str(self.article.pk), "nope", "x"],
        ))
        self.assertIn("Check you're uploading the file to the right journal", job.file_problems[0]["message"])

    def test_old_export_only_columns_are_ignored_quietly(self):
        job = self.check(self.articles_csv(
            ["Janeway ID", "File import identifier", "DOI (URL form)", "Journal title override"],
            [str(self.article.pk), "999", "https://doi.org/10.1/x", "x"],
        ))
        self.assertEqual(job.summary["file_warnings"], [])
        self.assertEqual(job.summary["update"], 1, self.describe(job))

    def test_corresponding_author_without_an_account_is_a_warning(self):
        data = xlsx_bytes({
            "Articles": [["Janeway ID", "Article title", "Article section", "Author surname", "Author email", "Author is primary (Y/N)"],
                         ["", "A", "Articles", "Nobody", "nobody@example.org", "Y"]],
        })
        job = self.check(SimpleUploadedFile("new.xlsx", data))
        self.assertTrue(job.can_apply, self.describe(job))
        warnings = [w["message"] for w in job.items.get().warnings]
        self.assertTrue(any("isn't made the corresponding author" in w for w in warnings), warnings)


class AuthorUpdateTests(BatchTestCase):
    def test_listed_authors_are_the_complete_list(self):
        data = xlsx_bytes({
            "Articles": [
                ["Janeway ID", "Author ID", "Author given name", "Author surname"],
                [self.article.pk, self.second_author.pk, None, None],
                [self.article.pk, None, "Gregor", "Mendel"],
            ],
        })
        job = self.check(SimpleUploadedFile("authors.xlsx", data))
        fields = [c["field"] for c in job.items.get().changes]
        self.assertIn("Remove author", fields)
        self.assertIn("New author: Gregor Mendel", fields)
        self.assertIn("Corresponding author", fields)
        jobs.start_apply(job)
        authors = list(self.article.frozen_authors().order_by("order"))
        self.assertEqual([a.last_name for a in authors], ["Wallace", "Mendel"])
        self.article.refresh_from_db()
        self.assertIsNone(self.article.correspondence_author)

    def test_new_first_author_shows_the_new_order(self):
        data = xlsx_bytes({
            "Articles": [
                ["Janeway ID", "Author ID", "Author surname"],
                [self.article.pk, None, "Mendel"],
                [self.article.pk, self.first_author.pk, None],
                [self.article.pk, self.second_author.pk, None],
            ],
        })
        job = self.check(SimpleUploadedFile("authors.xlsx", data))
        order = [c for c in job.items.get().changes if c["field"] == "Author order"]
        self.assertEqual(order[0]["new"], "Mendel, Charles Darwin, Alfred Wallace")

    def test_author_id_from_another_article_is_a_problem(self):
        stranger = helpers.create_frozen_author(self.other_article)
        data = xlsx_bytes({"Articles": [["Janeway ID", "Author ID"], [self.article.pk, stranger.pk]]})
        job = self.check(SimpleUploadedFile("authors.xlsx", data))
        self.assertIn("isn't an author of article", self.problems(job)[0])

    def test_affiliation_change_keeps_other_fields(self):
        data = xlsx_bytes({"Articles": [
            ["Janeway ID", "Author ID", "Author institution"],
            [self.article.pk, self.first_author.pk, "Down House"],
            [self.article.pk, self.second_author.pk, None],
        ]})
        self.check_and_apply(SimpleUploadedFile("authors.xlsx", data))
        self.first_author.refresh_from_db()
        self.assertEqual(self.first_author.institution, "Down House")
        self.assertEqual(self.first_author.department, "Botany")
        self.assertEqual(self.first_author.first_name, "Charles")


class GalleyTests(BatchTestCase):
    def test_galleys_are_added_then_replaced_in_place(self):
        data = xlsx_bytes({"Articles": [
            ["Janeway ID", "PDF galley"], [self.article.pk, "files/paper.pdf"],
        ]})
        upload = zip_bytes({"sheet.xlsx": data, "files/paper.pdf": b"%PDF-1.4 first"})
        self.check_and_apply(SimpleUploadedFile("batch.zip", upload))
        galley = core_models.Galley.objects.get(article=self.article, type="pdf")
        with open(galley.file.self_article_path(), "rb") as f:
            self.assertEqual(f.read(), b"%PDF-1.4 first")

        same = self.check(SimpleUploadedFile("batch.zip", upload))
        self.assertEqual(same.summary["unchanged"], 1, "An identical file isn't a change")

        upload = zip_bytes({"sheet.xlsx": data, "files/paper.pdf": b"%PDF-1.4 second"})
        self.check_and_apply(SimpleUploadedFile("batch.zip", upload))
        replaced = core_models.Galley.objects.get(article=self.article, type="pdf")
        self.assertEqual(replaced.pk, galley.pk)
        with open(replaced.file.self_article_path(), "rb") as f:
            self.assertEqual(f.read(), b"%PDF-1.4 second")
        self.assertEqual(replaced.file.history.count(), 1)

    def test_missing_file_and_wrong_type_are_problems(self):
        data = xlsx_bytes({"Articles": [
            ["Janeway ID", "PDF galley", "XML galley"],
            [self.article.pk, "files/missing.pdf", "files/paper.docx"],
        ]})
        job = self.check(SimpleUploadedFile("batch.zip", zip_bytes({"sheet.xlsx": data})))
        problems = self.problems(job)
        self.assertIn("files/missing.pdf isn't in the zip.", problems)
        self.assertTrue(any("must be a XML file" in p for p in problems))

    def test_galley_column_without_a_zip_is_explained(self):
        job = self.check(self.articles_csv(["Janeway ID", "PDF galley"], [str(self.article.pk), "a.pdf"]))
        self.assertIn("Upload a zip", self.problems(job)[0])

    def test_failed_apply_removes_written_files(self):
        data = xlsx_bytes({"Articles": [
            ["Janeway ID", "Article title", "PDF galley"], [self.article.pk, "New title", "paper.pdf"],
        ]})
        job = self.check(SimpleUploadedFile("batch.zip", zip_bytes({"s.xlsx": data, "paper.pdf": b"%PDF"})))
        folder = os.path.join(settings.BASE_DIR, "files", "articles", str(self.article.pk))
        before = set(os.listdir(folder)) if os.path.isdir(folder) else set()
        with mock.patch("submission.models.Article.save", side_effect=RuntimeError("late failure")):
            jobs.start_apply(job)
        job.refresh_from_db()
        self.assertEqual(job.state, Job.STATE_FAILED)
        after = set(os.listdir(folder)) if os.path.isdir(folder) else set()
        self.assertEqual(after, before)
        self.assertFalse(core_models.Galley.objects.filter(article=self.article).exists())


class RoundTripTests(BatchTestCase):
    """An export, imported unchanged, changes nothing."""

    def add_galleys(self):
        pdf = files.save_file_to_article(ContentFile(b"%PDF-1.4 x", name="paper.pdf"), self.article, self.editor)
        core_models.Galley.objects.create(article=self.article, file=pdf, label="PDF", type="pdf")
        xml = files.save_file_to_article(ContentFile(b"<article/>", name="paper.xml"), self.article, self.editor)
        xml_galley = core_models.Galley.objects.create(article=self.article, file=xml, label="XML", type="xml")
        image = files.save_file_to_article(ContentFile(b"PNG", name="fig1.png"), self.article, self.editor)
        xml_galley.images.add(image)

    def assert_round_trip(self, file_format, include_files=False):
        export = self.export_job(file_format, include_files)
        with open(export.result_path, "rb") as f:
            data = f.read()
        job = self.check(SimpleUploadedFile(export.result_name, data))
        self.assertFalse(job.problem_count, self.describe(job))
        changed = [(item.key, item.changes) for item in job.items.exclude(action=JobItem.ACTION_UNCHANGED)]
        self.assertEqual(changed, [])
        self.assertEqual(job.status(), "Nothing to change")

    def test_xlsx(self):
        self.assert_round_trip(spreadsheets.XLSX)

    def test_csv(self):
        self.assert_round_trip(spreadsheets.CSV)

    def test_xlsx_with_files(self):
        self.add_galleys()
        self.assert_round_trip(spreadsheets.XLSX, include_files=True)

    def test_csv_with_files(self):
        self.add_galleys()
        self.assert_round_trip(spreadsheets.CSV, include_files=True)

    def test_further_author_with_a_given_name_only(self):
        # Author rows have a blank Janeway ID, as in the old format: the
        # Author ID is what keeps a row with no surname as an author.
        self.second_author.first_name = "Plato"
        self.second_author.last_name = ""
        self.second_author.save()
        self.assert_round_trip(spreadsheets.CSV)

    def test_export_has_notes_and_drop_downs(self):
        export = self.export_job()
        book = openpyxl.load_workbook(export.result_path)
        self.assertEqual(book.sheetnames[:2], ["How to use", "Articles"])
        ws = book["Articles"]
        self.assertIn("Leave it blank to add a new article", ws["A1"].comment.text)
        self.assertTrue(ws.data_validations.dataValidation)
        self.assertEqual(ws["A2"].value, str(self.article.pk))

    def test_export_has_a_row_per_author_with_the_old_columns(self):
        export = self.export_job(spreadsheets.CSV)
        self.assertTrue(export.result_name.endswith(".csv"))
        with open(export.result_path, encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(
            [(row["Janeway ID"], row["Article title"], row["Author surname"]) for row in rows],
            [
                (str(self.article.pk), "The original title", "Darwin"),
                ("", "", "Wallace"),
            ],
        )
        self.assertEqual(rows[0]["File import identifier"], str(self.article.pk))
        self.assertEqual(rows[1]["File import identifier"], "")
        for header in ("Author is primary (Y/N)", "Article section", "Volume number",
                       "Issue pub date", "Journal code", "DOI (URL form)"):
            self.assertIn(header, rows[0])

    def test_export_starts_with_the_old_columns_in_their_order(self):
        export = self.export_job(spreadsheets.CSV)
        with open(export.result_path, encoding="utf-8-sig") as f:
            headers = next(csv.reader(f))
        self.assertEqual(headers[:len(OLD_HEADERS)], OLD_HEADERS)
        for extra in ("Author ID", "Author ROR", "Author country", "Total pages"):
            self.assertIn(extra, headers[len(OLD_HEADERS):])

    def test_reordered_columns_are_read_by_header(self):
        header = ["Article title", "Author surname", "Article section", "Janeway ID"]
        job = self.check(self.articles_csv(
            header, ["A paper", "Okafor", "Articles", ""], ["", "Ruiz", "", ""],
        ))
        self.assertTrue(job.can_apply, self.describe(job))
        fields = [c["field"] for c in job.items.get().changes]
        self.assertIn("New author: Ruiz", " ".join(fields))


class RunnerTests(BatchTestCase):
    def upload(self):
        return self.articles_csv(["Janeway ID", "Journal title override"], [str(self.article.pk), "Queued"])

    @override_settings(BATCH_JOB_BACKEND="cron")
    def test_cron_runner_claims_each_job_once(self):
        job = jobs.start_import(self.journal, self.editor, self.upload())
        self.assertEqual(job.state, Job.STATE_QUEUED)
        claimed = jobs.claim_next()
        self.assertEqual(claimed.pk, job.pk)
        self.assertIsNone(jobs.claim_next())
        jobs.run_claimed(claimed)
        job.refresh_from_db()
        self.assertEqual(job.status(), "Ready to apply")

    @override_settings(BATCH_JOB_BACKEND="cron")
    def test_cron_command_runs_queued_jobs(self):
        from django.core.management import call_command

        job = jobs.start_import(self.journal, self.editor, self.upload())
        call_command("batch_run_jobs")
        job.refresh_from_db()
        self.assertEqual(job.state, Job.STATE_DONE)

    @override_settings(BATCH_JOB_BACKEND="rq")
    def test_rq_worker_runs_the_job(self):
        import fakeredis
        import rq

        connection = fakeredis.FakeStrictRedis()
        queue = rq.Queue("janeway_batch", connection=connection)
        with mock.patch("plugins.batch.jobs.rq_queue", return_value=queue):
            with self.captureOnCommitCallbacks(execute=True):
                job = jobs.start_import(self.journal, self.editor, self.upload())
            self.assertEqual(len(queue), 1)
            rq.SimpleWorker([queue], connection=connection).work(burst=True)
        job.refresh_from_db()
        self.assertEqual(job.status(), "Ready to apply", self.describe(job))

    @override_settings(BATCH_JOB_BACKEND="rq")
    def test_queue_down_fails_with_a_clear_message(self):
        with mock.patch("plugins.batch.jobs.rq_queue", side_effect=ConnectionError("no redis")):
            with self.captureOnCommitCallbacks(execute=True):
                job = jobs.start_import(self.journal, self.editor, self.upload())
        job.refresh_from_db()
        self.assertEqual(job.state, Job.STATE_FAILED)
        self.assertIn("job queue isn't available", job.message)

    @override_settings(BATCH_JOB_BACKEND="cron")
    def test_stale_running_job_is_failed(self):
        job = jobs.start_import(self.journal, self.editor, self.upload())
        jobs.claim(job.pk)
        old = timezone.now() - timezone.timedelta(hours=1)
        os.utime(job.progress_path, (old.timestamp(), old.timestamp()))
        # Just claimed: its first beat may not have come yet.
        jobs.fail_stale_jobs()
        job.refresh_from_db()
        self.assertEqual(job.state, Job.STATE_RUNNING)
        Job.objects.filter(pk=job.pk).update(started=old)
        jobs.fail_stale_jobs()
        job.refresh_from_db()
        self.assertEqual(job.state, Job.STATE_FAILED)
        self.assertIn("stopped without finishing", job.message)


def reload_urls():
    import importlib
    import sys

    from django.urls import clear_url_caches

    clear_url_caches()
    for module in ("core.include_urls", "core.urls"):
        if module in sys.modules:
            importlib.reload(sys.modules[module])
    clear_url_caches()


@override_settings(URL_CONFIG="domain")
class ViewTests(BatchTestCase):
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

    def test_upload_check_apply_and_download(self):
        response = self.client.post(
            reverse("batch_import"),
            {"file": self.articles_csv(["Janeway ID", "Journal title override"], [str(self.article.pk), "Via the web"])},
            SERVER_NAME="testserver",
        )
        job = Job.objects.get()
        self.assertRedirects(response, reverse("batch_job", kwargs={"job_id": job.pk}), fetch_redirect_response=False)
        page = self.client.get(reverse("batch_job", kwargs={"job_id": job.pk}), SERVER_NAME="testserver")
        self.assertContains(page, "No problems.")
        self.assertContains(page, "Via the web")
        self.client.post(reverse("batch_job_apply", kwargs={"job_id": job.pk}), SERVER_NAME="testserver")
        job.refresh_from_db()
        self.assertTrue(job.is_applied)
        download = self.client.get(
            reverse("batch_job_download", kwargs={"job_id": job.pk, "which": "result"}),
            SERVER_NAME="testserver",
        )
        self.assertEqual(download.status_code, 200)

    def test_article_list_reloads_on_its_own_for_htmx(self):
        self.client.post(
            reverse("batch_import"),
            {"file": self.articles_csv(["Janeway ID", "Journal title override"], [str(self.article.pk), "Via htmx"])},
            SERVER_NAME="testserver",
        )
        url = reverse("batch_job", kwargs={"job_id": Job.objects.get().pk})
        page = self.client.get(url, SERVER_NAME="testserver")
        self.assertContains(page, 'id="batch-articles"')
        partial = self.client.get(
            url, {"show": "all"}, SERVER_NAME="testserver",
            HTTP_HX_REQUEST="true", HTTP_HX_TARGET="batch-articles",
        )
        self.assertContains(partial, 'id="batch-articles"')
        self.assertContains(partial, "Via htmx")
        self.assertNotContains(partial, "<html")

    def test_queue_is_for_staff_only(self):
        response = self.client.get(reverse("batch_queue"), SERVER_NAME="testserver")
        self.assertEqual(response.status_code, 403)

    def test_queue_shows_waiting_jobs_and_cancels_them(self):
        staff = helpers.create_user("staff@example.org", is_staff=True, is_active=True)
        self.client.force_login(staff)
        with override_settings(BATCH_JOB_BACKEND="cron"):
            waiting = jobs.start_import(
                self.journal, self.editor,
                self.articles_csv(["Janeway ID", "Journal title override"], [str(self.article.pk), "x"]),
            )
            page = self.client.get(reverse("batch_queue"), SERVER_NAME="testserver")
            self.assertContains(page, "Import #{}".format(waiting.pk))
            self.assertContains(page, "The cron runner doesn't seem to be running")
            jobs.record_runner_run()
            partial = self.client.get(reverse("batch_queue"), SERVER_NAME="testserver", HTTP_HX_REQUEST="true")
            self.assertNotContains(partial, "The cron runner doesn't seem to be running")
            self.assertNotContains(partial, "<html")
            self.client.post(
                reverse("batch_queue_cancel", kwargs={"job_id": waiting.pk}), SERVER_NAME="testserver",
            )
        waiting.refresh_from_db()
        self.assertEqual(waiting.state, Job.STATE_FAILED)
        self.assertEqual(waiting.message, jobs.CANCELLED_MESSAGE)

    def test_run_now_button_only_in_debug(self):
        staff = helpers.create_user("staff@example.org", is_staff=True, is_active=True)
        self.client.force_login(staff)
        with override_settings(BATCH_JOB_BACKEND="cron"):
            waiting = jobs.start_import(
                self.journal, self.editor,
                self.articles_csv(["Janeway ID", "Journal title override"], [str(self.article.pk), "Run now"]),
            )
            page = self.client.get(reverse("batch_queue"), SERVER_NAME="testserver")
            self.assertNotContains(page, "Run 1 waiting job now")
            refused = self.client.post(reverse("batch_queue_run"), SERVER_NAME="testserver")
            self.assertEqual(refused.status_code, 404)
            with override_settings(DEBUG=True), mock.patch("plugins.batch.jobs.start_runner_process") as start:
                page = self.client.get(reverse("batch_queue"), SERVER_NAME="testserver")
                self.assertContains(page, "Run 1 waiting job now")
                self.client.post(reverse("batch_queue_run"), SERVER_NAME="testserver")
        # The jobs run in a separate process, never in the request.
        start.assert_called_once_with()
        waiting.refresh_from_db()
        self.assertEqual(waiting.status(), "Waiting to be checked")

    def test_problems_page_and_marked_file(self):
        self.client.post(
            reverse("batch_import"),
            {"file": self.articles_csv(["Janeway ID", "Date accepted"], [str(self.article.pk), "3/4/22"])},
            SERVER_NAME="testserver",
        )
        job = Job.objects.get()
        page = self.client.get(reverse("batch_job", kwargs={"job_id": job.pk}), SERVER_NAME="testserver")
        # One row per article: the row is in its header, so a problem names only the column.
        self.assertContains(page, ">Date accepted:<")
        self.assertNotContains(page, "Apply:")
        # Listed once, on the Problems tab, not again in a table above it.
        self.assertNotContains(page, "problems-table")
        marked = self.client.get(
            reverse("batch_job_download", kwargs={"job_id": job.pk, "which": "problems"}),
            SERVER_NAME="testserver",
        )
        content = b"".join(marked.streaming_content).decode("utf-8-sig")
        self.assertIn("Problems", content.splitlines()[0])
        self.assertIn("YYYY-MM-DD", content)

    def test_jobs_are_private_to_their_journal(self):
        job = jobs.start_import(self.journal, self.editor, self.articles_csv(["Janeway ID"], [str(self.article.pk)]))
        self.client.force_login(self.other_editor)
        response = self.client.get(reverse("batch_job", kwargs={"job_id": job.pk}), SERVER_NAME="journal2.localhost")
        self.assertEqual(response.status_code, 404)
        # The status panel sends the page back to the start, as for a
        # discarded job, and shows nothing of the job.
        response = self.client.get(
            reverse("batch_job_status", kwargs={"job_id": job.pk}), SERVER_NAME="journal2.localhost",
        )
        self.assertEqual(response.content, b"")
        self.assertIn("HX-Redirect", response)

    def test_non_editors_are_kept_out(self):
        author = helpers.create_user("someone@example.org", ["author"], journal=self.journal)
        self.client.force_login(author)
        response = self.client.get(reverse("batch_index"), SERVER_NAME="testserver")
        self.assertIn(response.status_code, (302, 403))

    def test_template_download(self):
        response = self.client.get(reverse("batch_template", kwargs={"file_format": "xlsx"}), SERVER_NAME="testserver")
        self.assertEqual(response.status_code, 200)
        book = openpyxl.load_workbook(io.BytesIO(b"".join(response.streaming_content)))
        self.assertEqual(book["Articles"].max_row, 1)
        headers = [cell.value for cell in book["Articles"][1]]
        self.assertEqual(headers[:len(OLD_HEADERS)], OLD_HEADERS)


class ChunkedUploadTests(BatchTestCase):
    """The import page's uploader sends a file in pieces."""

    def setUp(self):
        super().setUp()
        from utils import models as utils_models

        from plugins.batch import plugin_settings

        plugin_settings.install()
        utils_models.Plugin.objects.filter(name="batch").update(enabled=True)
        reload_urls()
        self.client.force_login(self.editor)

    def post(self, name, data, **kwargs):
        return self.client.post(reverse(name, kwargs=kwargs), data, SERVER_NAME="testserver")

    def start(self, content, filename="sheet.csv", resume=""):
        response = self.post("batch_upload_start", {"filename": filename, "size": len(content), "resume": resume})
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def send(self, upload_id, offset, piece):
        return self.post(
            "batch_upload_chunk",
            {"offset": offset, "chunk": SimpleUploadedFile("blob", piece)},
            upload_id=upload_id,
        )

    def content(self):
        return "Janeway ID,Journal title override\n{},In pieces\n".format(self.article.pk).encode()

    def test_pieces_make_an_import_job(self):
        content = self.content()
        upload = self.start(content)
        self.assertEqual(upload["received"], 0)
        self.assertEqual(self.send(upload["id"], 0, content[:10]).json()["received"], 10)
        self.assertEqual(self.send(upload["id"], 10, content[10:]).json()["received"], len(content))
        finished = self.post("batch_upload_finish", {}, upload_id=upload["id"])
        job = Job.objects.get()
        self.assertEqual(finished.json()["url"], reverse("batch_job", kwargs={"job_id": job.pk}))
        self.assertEqual(job.original_filename, "sheet.csv")
        self.assertEqual(job.status(), "Ready to apply")
        again = self.post("batch_upload_finish", {}, upload_id=upload["id"])
        self.assertEqual(again.json()["url"], finished.json()["url"])
        self.assertEqual(Job.objects.count(), 1)

    def test_a_piece_at_the_wrong_place_gets_the_right_place(self):
        content = self.content()
        upload = self.start(content)
        self.send(upload["id"], 0, content[:10])
        response = self.send(upload["id"], 4, content[4:20])
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["received"], 10)

    def test_resume_picks_up_the_same_upload(self):
        content = self.content()
        upload = self.start(content)
        self.send(upload["id"], 0, content[:10])
        resumed = self.start(content, resume=upload["id"])
        self.assertEqual((resumed["id"], resumed["received"]), (upload["id"], 10))
        other = self.start(content, filename="other.csv", resume=upload["id"])
        self.assertNotEqual(other["id"], upload["id"])

    def test_finish_before_the_end_is_refused(self):
        content = self.content()
        upload = self.start(content)
        self.send(upload["id"], 0, content[:10])
        response = self.post("batch_upload_finish", {}, upload_id=upload["id"])
        self.assertEqual(response.status_code, 409)
        self.assertFalse(Job.objects.exists())

    def test_bad_files_are_refused_at_the_start(self):
        response = self.post("batch_upload_start", {"filename": "sheet.ods", "size": 10})
        self.assertEqual(response.status_code, 400)
        self.assertIn("Excel Workbook", response.json()["error"])
        with override_settings(BATCH_MAX_UPLOAD_MB=1):
            response = self.post("batch_upload_start", {"filename": "big.zip", "size": 2 * 1024 * 1024})
        self.assertIn("larger than the 1 MB", response.json()["error"])

    def test_someone_elses_upload_is_not_found(self):
        upload = self.start(self.content())
        # An editor of the same journal, so it's the upload's owner check
        # that refuses, not the journal's role check.
        colleague = helpers.create_editor(self.journal, email="colleague@example.org")
        self.client.force_login(colleague)
        response = self.client.post(
            reverse("batch_upload_chunk", kwargs={"upload_id": upload["id"]}),
            {"offset": 0, "chunk": SimpleUploadedFile("blob", b"x")},
            SERVER_NAME="testserver",
        )
        # Answered as for an upload that isn't there, so it says nothing of it.
        self.assertIn(response.status_code, (403, 404, 410))

    def test_abandoned_uploads_are_purged(self):
        from plugins.batch.models import ChunkedUpload

        content = self.content()
        upload = self.start(content)
        self.send(upload["id"], 0, content[:10])
        ChunkedUpload.objects.update(updated=timezone.now() - timezone.timedelta(days=3))
        path = ChunkedUpload.objects.get().path
        jobs.purge_old_files()
        self.assertFalse(ChunkedUpload.objects.exists())
        self.assertFalse(os.path.exists(path))


class FilesRootTests(BatchTestCase):
    def test_tests_never_touch_the_real_files_folder(self):
        from plugins.batch import conf

        self.assertTrue(conf.jobs_root().startswith(self.files_root))

    def test_a_missing_upload_says_so(self):
        job = self.check(self.articles_csv(["Janeway ID", "Rights"], [str(self.article.pk), "x"]))
        os.remove(job.upload_path)
        jobs.start_apply(job)
        job.refresh_from_db()
        self.assertEqual(job.state, Job.STATE_FAILED)
        self.assertIn("no longer on the server", job.message)


class AfterCommitTests(BatchTestCase):
    """Once the changes are committed, the job never claims nothing changed."""

    def upload(self):
        return self.articles_csv(["Janeway ID", "Rights"], [str(self.article.pk), "After commit"])

    def test_a_failure_after_commit_still_reports_applied(self):
        job = self.check(self.upload())
        with mock.patch("plugins.batch.jobs.write_result_file", side_effect=RuntimeError("disk full")):
            jobs.start_apply(job)
        job.refresh_from_db()
        self.article.refresh_from_db()
        self.assertEqual(self.article.rights, "After commit")
        self.assertEqual(job.state, Job.STATE_DONE)
        self.assertTrue(job.applied)
        self.assertEqual(job.message, jobs.APPLIED_THEN_FAILED_MESSAGE)

    def test_job_is_done_before_indexing_starts(self):
        job = self.check(self.upload())
        states = []

        def index(ids, progress=None):
            states.append(Job.objects.get(pk=job.pk).state)

        with mock.patch("plugins.batch.applier.index_full_text", side_effect=index):
            jobs.start_apply(job)
        self.assertEqual(states, [Job.STATE_DONE])

    def test_stale_job_after_commit_is_not_called_unchanged(self):
        job = self.check(self.upload())
        Job.objects.filter(pk=job.pk).update(
            step=Job.STEP_APPLY, state=Job.STATE_RUNNING, applied=timezone.now(),
            started=timezone.now() - timezone.timedelta(hours=2),
        )
        os.remove(job.progress_path)
        jobs.fail_stale_jobs()
        job.refresh_from_db()
        self.assertEqual(job.state, Job.STATE_DONE)
        self.assertEqual(job.message, jobs.APPLIED_THEN_FAILED_MESSAGE)

    def test_apply_reports_each_phase(self):
        job = self.check(self.upload())
        labels = []
        real = Job.set_progress

        def record(this, done, total, label=""):
            if not labels or labels[-1] != label:
                labels.append(label)
            return real(this, done, total, label)

        with mock.patch.object(Job, "set_progress", record):
            jobs.start_apply(job)
        self.assertEqual(
            labels,
            ["Waiting", "Starting", "Checking the file again", "Applying changes",
             "Preparing the file with Janeway IDs"],
        )


class SafetyTests(BatchTestCase):
    """Concurrency and crash safety."""

    def upload(self):
        return self.articles_csv(["Janeway ID", "Rights"], [str(self.article.pk), "Safety"])

    def test_second_apply_is_refused(self):
        job = self.check(self.upload())
        with override_settings(BATCH_JOB_BACKEND="cron"):
            self.assertTrue(jobs.start_apply(job))
            again = Job.objects.get(pk=job.pk)
            self.assertFalse(jobs.start_apply(again))
        job.refresh_from_db()
        self.assertEqual((job.step, job.state), (Job.STEP_APPLY, Job.STATE_QUEUED))

    def test_running_apply_is_never_requeued(self):
        job = self.check(self.upload())
        with override_settings(BATCH_JOB_BACKEND="cron"):
            jobs.start_apply(job)
            jobs.claim(job.pk)
            self.assertFalse(jobs.start_apply(Job.objects.get(pk=job.pk)))
        self.assertEqual(Job.objects.get(pk=job.pk).state, Job.STATE_RUNNING)

    def test_applied_is_recorded_in_the_same_transaction(self):
        job = self.check(self.upload())
        seen = []
        from plugins.batch import applier

        real = applier.apply

        def spy(*args, **kwargs):
            original = kwargs["before_commit"]

            def before_commit():
                # Recorded, then the transaction fails: if "applied" was
                # written in the same transaction as the changes, both go.
                original()
                seen.append(Job.objects.get(pk=job.pk).applied is not None)
                raise RuntimeError("fails after recording")

            kwargs["before_commit"] = before_commit
            return real(*args, **kwargs)

        before = submission_models.Article.objects.get(pk=self.article.pk).title
        with mock.patch.object(applier, "apply", spy):
            jobs.start_apply(job)
        self.assertEqual(seen, [True], "applied is written inside the transaction")
        job.refresh_from_db()
        self.assertIsNone(job.applied, "and rolled back with it")
        self.assertEqual(submission_models.Article.objects.get(pk=self.article.pk).title, before)

    def test_failed_apply_without_changes_can_be_retried(self):
        job = self.check(self.upload())
        with mock.patch("plugins.batch.applier.planner.build_plan", side_effect=RuntimeError("db down")):
            jobs.start_apply(job)
        job.refresh_from_db()
        self.assertEqual(job.state, Job.STATE_FAILED)
        self.assertIsNone(job.applied)
        self.assertTrue(job.can_apply)
        self.assertTrue(jobs.start_apply(job))
        job.refresh_from_db()
        self.assertTrue(job.is_applied)

    def test_job_deleted_while_running_is_not_recreated(self):
        job = self.check(self.upload())
        with override_settings(BATCH_JOB_BACKEND="cron"):
            jobs.start_apply(job)
        claimed = jobs.claim(job.pk)
        Job.objects.filter(pk=job.pk).delete()
        jobs.run_claimed(claimed)
        self.assertFalse(Job.objects.filter(pk=job.pk).exists())

    def test_heartbeat_keeps_a_waiting_job_alive(self):
        job = self.check(self.upload())
        old = timezone.now().timestamp() - 3600
        os.utime(job.progress_path, (old, old))
        with mock.patch.object(jobs.Heartbeat, "HEARTBEAT_SECONDS", 0.05):
            with jobs.Heartbeat(job):
                import time

                time.sleep(0.2)
        self.assertGreater(os.path.getmtime(job.progress_path), old + 60)

    def test_double_discard_is_not_a_404(self):
        job = self.check(self.articles_csv(["Janeway ID", "Rights"], ["999999", "x"]))
        from utils import models as utils_models

        from plugins.batch import plugin_settings

        plugin_settings.install()
        utils_models.Plugin.objects.filter(name="batch").update(enabled=True)
        reload_urls()
        self.client.force_login(self.editor)
        url = reverse("batch_job_discard", kwargs={"job_id": job.pk})
        self.client.post(url, SERVER_NAME="testserver")
        second = self.client.post(url, SERVER_NAME="testserver")
        self.assertEqual(second.status_code, 302)

    def test_purge_counts_from_when_the_job_finished(self):
        job = self.check(self.upload())
        Job.objects.filter(pk=job.pk).update(
            created=timezone.now() - timezone.timedelta(days=60), finished=timezone.now(),
        )
        jobs.purge_old_files()
        self.assertTrue(os.path.exists(Job.objects.get(pk=job.pk).upload_path))


class UploadHardeningTests(BatchTestCase):
    def setUp(self):
        super().setUp()
        from utils import models as utils_models

        from plugins.batch import plugin_settings

        plugin_settings.install()
        utils_models.Plugin.objects.filter(name="batch").update(enabled=True)
        reload_urls()
        self.client.force_login(self.editor)

    def post(self, name, data, **kwargs):
        return self.client.post(reverse(name, kwargs=kwargs), data, SERVER_NAME="testserver")

    def start(self, content, filename="sheet.csv"):
        return self.post("batch_upload_start", {"filename": filename, "size": len(content)}).json()

    def content(self):
        return "Janeway ID,Rights\n{},Pieces\n".format(self.article.pk).encode()

    def test_missing_pieces_restart_from_zero(self):
        from plugins.batch.models import ChunkedUpload

        content = self.content()
        upload = self.start(content)
        self.post("batch_upload_chunk", {"offset": 0, "chunk": SimpleUploadedFile("b", content[:10])}, upload_id=upload["id"])
        os.remove(ChunkedUpload.objects.get().path)
        response = self.post("batch_upload_chunk", {"offset": 10, "chunk": SimpleUploadedFile("b", content[10:])}, upload_id=upload["id"])
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["received"], 0)

    def test_finishing_a_used_upload_says_it_is_gone(self):
        content = self.content()
        upload = self.start(content)
        self.post("batch_upload_chunk", {"offset": 0, "chunk": SimpleUploadedFile("b", content)}, upload_id=upload["id"])
        self.post("batch_upload_finish", {}, upload_id=upload["id"])
        job = Job.objects.get()
        self.post("batch_job_discard", {}, job_id=job.pk)
        response = self.post("batch_upload_finish", {}, upload_id=upload["id"])
        self.assertEqual(response.status_code, 410)
        self.assertIn("Choose the file again", response.json()["error"])

    def test_old_unfinished_uploads_make_room(self):
        from plugins.batch.models import ChunkedUpload

        with override_settings(BATCH_MAX_UNFINISHED_UPLOADS=2):
            for n in range(4):
                self.start(self.content(), filename="sheet{}.csv".format(n))
        self.assertEqual(ChunkedUpload.objects.count(), 2)

    def test_long_and_odd_file_names_are_cleaned(self):
        name = "\u6f22" * 150 + "\x00.csv"
        upload = self.start(self.content(), filename=name)
        from plugins.batch.models import ChunkedUpload

        stored = ChunkedUpload.objects.get(pk=upload["id"]).filename
        self.assertTrue(stored.endswith(".csv"))
        self.assertNotIn("\x00", stored)
        self.assertLessEqual(len(stored), 200)
        job = jobs.new_import_job(self.journal, self.editor, stored)
        self.assertLessEqual(len(jobs.derived_name(job, "-with-ids.xlsx").encode("utf-8")), 255)

    def test_queue_links_ignore_the_current_journal_prefix(self):
        from django.urls import set_script_prefix

        from plugins.batch.views import job_url

        job = jobs.new_import_job(self.other_journal, self.other_editor, "x.csv")
        set_script_prefix("/{}/".format(self.journal.code))
        try:
            url = job_url(job)
        finally:
            set_script_prefix("/")
        self.assertNotIn("/{}/plugins".format(self.journal.code), url)


class RunnerLimitTests(BatchTestCase):
    def upload(self):
        return self.articles_csv(["Janeway ID", "Rights"], [str(self.article.pk), "Limit"])

    def test_cron_runners_stop_taking_jobs_at_the_limit(self):
        with override_settings(BATCH_JOB_BACKEND="cron", BATCH_MAX_RUNNING=1):
            first = jobs.start_import(self.journal, self.editor, self.upload())
            second = jobs.start_import(self.journal, self.editor, self.upload())
            self.assertEqual(jobs.claim_next().pk, first.pk)
            self.assertIsNone(jobs.claim_next())
        self.assertEqual(Job.objects.get(pk=second.pk).state, Job.STATE_QUEUED)

    def test_rq_jobs_lost_from_redis_are_queued_again(self):
        with override_settings(BATCH_JOB_BACKEND="cron"):
            job = jobs.start_import(self.journal, self.editor, self.upload())
        Job.objects.filter(pk=job.pk).update(queued=timezone.now() - timezone.timedelta(hours=1))
        with override_settings(BATCH_JOB_BACKEND="rq"), mock.patch("plugins.batch.jobs._enqueue_rq") as enqueue:
            jobs.housekeeping(force=True)
        enqueue.assert_called_once_with(job.pk, requeue=True)


class RoundTripEdgeTests(BatchTestCase):
    """Exporting and re-importing unchanged must change nothing."""

    def round_trip(self, file_format=spreadsheets.CSV):
        export = self.export_job(file_format)
        with open(export.result_path, "rb") as f:
            job = self.check(SimpleUploadedFile(export.result_name, f.read()))
        self.assertFalse(job.problem_count, self.describe(job))
        changed = [c for item in job.items.all() for c in item.changes]
        self.assertEqual(changed, [])

    def test_escaped_characters_are_not_a_change(self):
        self.check_and_apply(self.articles_csv(
            ["Janeway ID", "Article title", "Rights"], [str(self.article.pk), "A & B < C", "x & y"],
        ))
        again = self.check(self.articles_csv(
            ["Janeway ID", "Article title", "Rights"], [str(self.article.pk), "A & B < C", "x & y"],
        ))
        self.assertEqual(again.status(), "Nothing to change", self.describe(again))
        self.round_trip()

    def test_keyword_with_a_comma(self):
        keyword = submission_models.Keyword.objects.create(word="Smith, John")
        submission_models.KeywordArticle.objects.create(article=self.article, keyword=keyword, order=3)
        self.round_trip()
        self.round_trip(spreadsheets.XLSX)

    def test_corresponding_author_not_linked_to_an_author(self):
        stranger = helpers.create_user("stranger@example.org")
        submission_models.Article.objects.filter(pk=self.article.pk).update(correspondence_author=stranger)
        self.round_trip()

    def test_custom_fields_sharing_a_name(self):
        twin = submission_models.Field.objects.create(
            journal=self.journal, name="Funding statement", kind="text", order=2, help_text="",
        )
        submission_models.FieldAnswer.objects.create(field=twin, article=self.article, answer="Twin")
        from plugins.batch import schema

        headers = [c.header for c in schema.columns(self.journal) if c.custom_field]
        self.assertEqual(len(headers), len(set(headers)))
        self.round_trip()


class CheckTimeTests(BatchTestCase):
    """Things that used to pass the check and fail at apply."""

    def test_too_long_is_a_problem(self):
        job = self.check(self.articles_csv(
            ["Janeway ID", "Page numbers (custom)"], [str(self.article.pk), "x" * 40],
        ))
        self.assertIn("can be at most 32", self.problems(job)[0])

    def test_too_large_a_number(self):
        job = self.check(self.articles_csv(["Janeway ID", "First page"], [str(self.article.pk), "99999999999"]))
        self.assertIn("too large", self.problems(job)[0])
        job = self.check(self.articles_csv(["Janeway ID", "First page"], [str(self.article.pk), "1e20"]))
        self.assertIn("whole number", self.problems(job)[0])

    def test_excel_errors_and_unsaved_formulas(self):
        book = openpyxl.Workbook()
        ws = book.active
        ws.title = "Articles"
        ws.append(["Janeway ID", "Article title", "First page"])
        ws.append([self.article.pk, "#N/A", "=1+1"])
        buffer = io.BytesIO()
        book.save(buffer)
        job = self.check(SimpleUploadedFile("errors.xlsx", buffer.getvalue()))
        # An error cell is read as blank (leave as it is), with a warning;
        # an unsaved formula stops the import.
        self.assertIn("Excel error (#N/A)", " ".join(w["message"] for w in job.summary["file_warnings"]))
        self.assertIn("formula whose result wasn't saved", " ".join(self.problems(job)))

    def test_published_article_keeps_its_date(self):
        submission_models.Article.objects.filter(pk=self.article.pk).update(
            stage=submission_models.STAGE_PUBLISHED, date_published=timezone.now(),
        )
        job = self.check(self.articles_csv(["Janeway ID", "Date published"], [str(self.article.pk), "[clear]"]))
        self.assertIn("needs a Date published", self.problems(job)[0])

    def test_html_galley_must_be_utf8(self):
        data = xlsx_bytes({"Articles": [["Janeway ID", "HTML galley"], [self.article.pk, "a.html"]]})
        upload = zip_bytes({"s.xlsx": data, "a.html": "<p>Café</p>".encode("cp1252")})
        job = self.check(SimpleUploadedFile("b.zip", upload))
        self.assertIn("isn't saved as UTF-8", self.problems(job)[0])

    def test_existing_author_must_keep_a_name(self):
        job = self.check(self.articles_csv(
            ["Janeway ID", "Author ID", "Author given name", "Author surname"],
            [str(self.article.pk), str(self.first_author.pk), "[clear]", "[clear]"],
            [str(self.article.pk), str(self.second_author.pk), "", ""],
        ))
        self.assertIn("would have no name", " ".join(self.problems(job)))


class ParsingTests(BatchTestCase):
    def test_values(self):
        from plugins.batch import values

        self.assertEqual(values.parse_doi("doi: 10.1234/abc"), "10.1234/abc")
        self.assertEqual(values.parse_doi("doi.org/10.1234/abc"), "10.1234/abc")
        self.assertEqual(values.parse_orcid("https://ORCID.org/0000-0002-1825-0097"), "0000-0002-1825-0097")
        with self.assertRaises(values.Invalid):
            values.parse_orcid("0000-0002-1825-0098")
        self.assertEqual(values.parse_int("1,000", "First page"), 1000)
        self.assertEqual(values.parse_key("12.0"), 12)
        self.assertEqual(values.parse_date("2024/03/01").date().isoformat(), "2024-03-01")
        self.assertEqual(values.split_keywords('history, "Smith, John"'), ["history", "Smith, John"])
        self.assertEqual(values.join_keywords(["history", "Smith, John"]), 'history, "Smith, John"')

    def test_issue_number_ignores_leading_zeros(self):
        job = self.check(self.articles_csv(
            ["Janeway ID", "Volume number", "Issue number"], [str(self.article.pk), "3", "02"],
        ))
        self.assertEqual(job.status(), "Nothing to change", self.describe(job))

    def test_two_articles_can_swap_dois(self):
        other = helpers.create_article(self.journal, title="Other")
        id_models.Identifier.objects.create(article=other, id_type="doi", identifier="10.1234/other.2")
        job = self.check(self.articles_csv(
            ["Janeway ID", "DOI"],
            [str(self.article.pk), "10.1234/other.2"],
            [str(other.pk), "10.1234/orig.1"],
        ))
        self.assertFalse(job.problem_count, self.describe(job))


class ZipLayoutTests(BatchTestCase):
    def test_sheet_in_a_folder_with_paths_from_the_top(self):
        data = xlsx_bytes({"Articles": [["Janeway ID", "PDF galley"], [self.article.pk, "files/a.pdf"]]})
        upload = zip_bytes({"batch/sheet.xlsx": data, "files/a.pdf": b"%PDF-1.4 x", "._sheet.xlsx": b"junk"})
        job = self.check(SimpleUploadedFile("b.zip", upload))
        self.assertFalse(job.problem_count, self.describe(job))

    def test_image_folder_takes_only_images(self):
        data = xlsx_bytes({"Articles": [
            ["Janeway ID", "XML galley", "Galley images"], [self.article.pk, "f/a.xml", "f/"],
        ]})
        upload = zip_bytes({"s.xlsx": data, "f/a.xml": b"<article/>", "f/fig1.png": b"PNG", "f/notes.txt": b"x"})
        job = self.check(SimpleUploadedFile("b.zip", upload))
        images = [c for c in job.items.get().changes if c["field"] == "Galley images"]
        self.assertEqual(images[0]["new"], "add fig1.png")


class PageTests(BatchTestCase):
    def setUp(self):
        super().setUp()
        from utils import models as utils_models

        from plugins.batch import plugin_settings

        plugin_settings.install()
        utils_models.Plugin.objects.filter(name="batch").update(enabled=True)
        reload_urls()
        self.client.force_login(self.editor)

    def get(self, name, **kwargs):
        return self.client.get(reverse(name, kwargs=kwargs), SERVER_NAME="testserver")

    def test_export_radios_are_grouped(self):
        page = self.get("batch_export")
        self.assertContains(page, "<legend>Which articles</legend>", html=False)
        self.assertContains(page, "<legend>Format</legend>", html=False)
        self.assertContains(page, "data-once")

    def test_new_article_preview_has_two_columns_and_row_headers(self):
        job = self.check(self.articles_csv(
            ["Janeway ID", "Article title", "Article section"], ["new-1", "Fresh", "Articles"],
        ))
        page = self.get("batch_job", job_id=job.pk)
        self.assertContains(page, '<th scope="col">Value</th>', html=False)
        self.assertNotContains(page, ">Current<")
        self.assertContains(page, '<th scope="row">Article title</th>', html=False)
        self.assertContains(page, 'scope="rowgroup"')
        self.assertIn("HX-Target", page["Vary"])

    def test_new_article_with_a_problem_still_has_two_columns(self):
        job = self.check(self.articles_csv(["Janeway ID", "Article section"], ["new-1", "Articles"]))
        page = self.client.get(
            reverse("batch_job", kwargs={"job_id": job.pk}), {"show": "all"}, SERVER_NAME="testserver",
        )
        self.assertContains(page, '<th scope="col">Value</th>', html=False)

    def test_unknown_section_is_created_once_with_a_warning(self):
        from submission import models as submission_models

        job = self.check(self.articles_csv(
            ["Janeway ID", "Article title", "Article section"],
            ["", "First plenary", "1 Plenaries"],
            ["", "Second plenary", " 1  plenaries "],
        ))
        self.assertTrue(job.can_apply, self.describe(job))
        self.assertEqual(job.summary["file_warnings"], [])
        for item in job.items.all():
            # Each row's warning names the section as that row spells it.
            self.assertEqual(
                [w["message"].lower() for w in item.warnings],
                [
                    'the section "1 plenaries" isn\'t in the journal, so applying will create it.',
                    "this new article has no authors. fill in the author columns on its row, and add a "
                    "row below for each further author.",
                ],
            )
        fields = {c["field"]: c["new"] for item in job.items.all() for c in item.changes}
        self.assertEqual(fields["Article section"], "1 Plenaries (new section)")
        self.assertFalse(submission_models.Section.objects.filter(journal=self.journal, name="1 Plenaries").exists())
        page = self.client.get(
            reverse("batch_job", kwargs={"job_id": job.pk}), {"show": "warnings"}, SERVER_NAME="testserver",
        )
        self.assertContains(page, "Warnings (2)")
        self.assertNotContains(page, "Warnings about the file")
        self.assertNotContains(page, "these don't stop the import")
        jobs.start_apply(job)
        job.refresh_from_db()
        self.assertTrue(job.is_applied, self.describe(job))
        sections = submission_models.Section.objects.filter(journal=self.journal, name="1 Plenaries")
        self.assertEqual(sections.count(), 1)
        self.assertEqual(
            {item.article.section_id for item in job.items.all()}, {sections.get().pk},
        )

    def test_existing_article_moves_to_a_new_section(self):
        job = self.check_and_apply(self.articles_csv(
            ["Janeway ID", "Article section"], [str(self.article.pk), "Book reviews"],
        ))
        self.assertTrue(job.is_applied, self.describe(job))
        self.article.refresh_from_db()
        self.assertEqual(self.article.section.name, "Book reviews")

    def test_problems_with_the_file_are_listed_above_the_articles(self):
        job = self.check(self.articles_csv(
            ["Janeway ID", "Journal code", "Journal title override"], [str(self.article.pk), "nope", "x"],
        ))
        page = self.get("batch_job", job_id=job.pk)
        self.assertContains(page, "Problems with the file")
        self.assertContains(page, "uploading the file to the right journal")

    def test_problems_tab_shows_only_the_problems(self):
        job = self.check(self.articles_csv(
            ["Janeway ID", "Article title", "Article abstract", "Author surname", "Author email"],
            ["", "", "An abstract that isn't the problem", "Okafor", "not an email"],
        ))
        self.assertTrue(job.problem_count, self.describe(job))
        page = self.get("batch_job", job_id=job.pk)
        self.assertContains(page, "no article above it")
        self.assertNotContains(page, "An abstract that isn't the problem")
        self.assertNotContains(page, 'class="changes"', html=False)

    def test_warnings_tab_shows_only_the_warnings(self):
        job = self.check(self.articles_csv(
            ["Janeway ID", "Article title", "Article section", "Article abstract", "Author surname", "Author email"],
            ["", "A paper", "Articles", "An abstract", "Okafor", "not an email"],
        ))
        page = self.client.get(
            reverse("batch_job", kwargs={"job_id": job.pk}), {"show": "warnings"}, SERVER_NAME="testserver",
        )
        self.assertContains(page, "Warnings (1)")
        self.assertContains(page, "left out.")
        self.assertNotContains(page, "An abstract")
        self.assertNotContains(page, 'class="changes"', html=False)
        everything = self.client.get(
            reverse("batch_job", kwargs={"job_id": job.pk}), {"show": "all"}, SERVER_NAME="testserver",
        )
        self.assertContains(everything, "An abstract")

    def test_applied_badges_are_past_tense(self):
        job = self.check_and_apply(self.articles_csv(["Janeway ID", "Rights"], [str(self.article.pk), "Badge"]))
        page = self.client.get(
            reverse("batch_job", kwargs={"job_id": job.pk}), {"show": "all"}, SERVER_NAME="testserver",
        )
        self.assertContains(page, ">Updated<")

    def test_failed_apply_offers_a_retry(self):
        job = self.check(self.articles_csv(["Janeway ID", "Rights"], [str(self.article.pk), "Retry"]))
        with mock.patch("plugins.batch.applier.planner.build_plan", side_effect=RuntimeError("db down")):
            jobs.start_apply(job)
        page = self.get("batch_job", job_id=job.pk)
        self.assertContains(page, "Try applying again")
        self.assertContains(page, "Discard")

    def test_status_panel_announces_through_a_lasting_live_region(self):
        with override_settings(BATCH_JOB_BACKEND="cron"):
            job = jobs.start_import(
                self.journal, self.editor,
                self.articles_csv(["Janeway ID", "Rights"], [str(self.article.pk), "Live"]),
            )
        page = self.get("batch_job", job_id=job.pk)
        self.assertContains(page, 'id="batch-status-live"')
        self.assertContains(page, 'data-announce="Waiting to be checked."')
        panel = self.get("batch_job_status", job_id=job.pk)
        self.assertNotContains(panel, "aria-live")

    def test_long_values_are_not_cut_short(self):
        long_text = "x" * 600 + " the end"
        job = self.check(self.articles_csv(["Janeway ID", "Article abstract"], [str(self.article.pk), long_text]))
        page = self.get("batch_job", job_id=job.pk)
        self.assertContains(page, "the end")


class RORTests(BatchTestCase):
    """Affiliations can be given as ROR IDs, matched in Janeway's ROR data."""

    def setUp(self):
        super().setUp()
        country = core_models.Country.objects.filter(code="GB").first() or core_models.Country.objects.create(
            code="GB", name="United Kingdom",
        )
        self.org = core_models.Organization.objects.create(ror_id="013meh722")
        core_models.OrganizationName.objects.create(value="University of Cambridge", ror_display_for=self.org)
        location = core_models.Location.objects.create(name="Cambridge", country=country)
        self.org.locations.add(location)

    def authors(self, *extra_rows, ror="https://ror.org/013meh722", institution=""):
        return self.articles_csv(
            ["Janeway ID", "Author ID", "Author institution", "Author ROR", "Author department"],
            [str(self.article.pk), str(self.first_author.pk), institution, ror, "Botany"],
            [str(self.article.pk), str(self.second_author.pk), "", "", ""],
            *extra_rows,
        )

    def test_ror_sets_the_affiliation(self):
        job = self.check_and_apply(self.authors())
        changes = [c["field"] for c in job.items.get().changes]
        self.assertIn("Charles Darwin: ROR", changes)
        self.first_author.refresh_from_db()
        primary = self.first_author.primary_affiliation()
        self.assertEqual(primary.organization, self.org)
        self.assertEqual(primary.department, "Botany")
        self.assertEqual(primary.organization.country.code, "GB")

    def test_unknown_ror_is_a_problem(self):
        job = self.check(self.authors(ror="02mhbdp94"))
        self.assertIn("isn't in Janeway's ROR data", self.problems(job)[0])

    def test_bad_ror_is_a_problem(self):
        job = self.check(self.authors(ror="not-a-ror"))
        self.assertIn("isn't a ROR ID", self.problems(job)[0])

    def test_institution_that_disagrees_is_a_warning(self):
        job = self.check(self.authors(institution="Oxford"))
        warnings = [w["message"] for w in job.items.get().warnings]
        self.assertTrue(any("The ROR is used" in w for w in warnings), warnings)

    def test_ror_round_trips(self):
        self.check_and_apply(self.authors())
        export = self.export_job(spreadsheets.CSV)
        with open(export.result_path, encoding="utf-8-sig") as f:
            self.assertIn("https://ror.org/013meh722", f.read())
        with open(export.result_path, "rb") as f:
            job = self.check(SimpleUploadedFile(export.result_name, f.read()))
        self.assertEqual(job.status(), "Nothing to change", self.describe(job))

    def test_new_author_with_ror(self):
        job = self.check_and_apply(self.articles_csv(
            ["Janeway ID", "Article title", "Article section", "Author surname", "Author ROR"],
            ["new-1", "With ROR", "Articles", "Newton", "013meh722"],
        ))
        article = job.items.get().article
        author = article.frozen_authors().get()
        self.assertEqual(author.primary_affiliation().organization, self.org)


@override_settings(URL_CONFIG="domain")
class SecondReviewTests(BatchTestCase):
    """Fixes from the second review pass."""

    def round_trip(self, file_format=spreadsheets.CSV):
        export = self.export_job(file_format)
        with open(export.result_path, "rb") as f:
            job = self.check(SimpleUploadedFile(export.result_name, f.read()))
        changed = [(item.key, item.changes) for item in job.items.exclude(action=JobItem.ACTION_UNCHANGED)]
        self.assertEqual(changed, [], self.describe(job))
        return export

    def export_rows(self):
        export = self.export_job(spreadsheets.CSV)
        with open(export.result_path, encoding="utf-8-sig") as f:
            return list(csv.DictReader(f))

    # Exports

    def test_formulas_are_exported_as_text(self):
        self.article.title = "=HYPERLINK(\"http://example.org\")"
        self.article.save()
        export = self.export_job(spreadsheets.XLSX)
        ws = openpyxl.load_workbook(export.result_path)["Articles"]
        titles = [cell for cell in ws[2] if cell.value == self.article.title]
        self.assertEqual([cell.data_type for cell in titles], ["s"])
        rows = self.export_rows()
        self.assertEqual(rows[0]["Article title"], "'" + self.article.title)
        self.round_trip(spreadsheets.CSV)
        self.round_trip(spreadsheets.XLSX)

    def test_account_email_orcid_and_biography_are_exported(self):
        submission_models.FrozenAuthor.objects.filter(pk=self.first_author.pk).update(frozen_email="")
        self.author_account.orcid = "0000-0002-1825-0097"
        self.author_account.biography = "Naturalist."
        self.author_account.save()
        row = self.export_rows()[0]
        self.assertEqual(row["Author email"], "darwin@example.org")
        self.assertEqual(row["Author ORCID"], "0000-0002-1825-0097")
        self.assertEqual(row["Author biography"], "Naturalist.")
        self.round_trip()

    def test_clearing_an_account_value_is_a_warning(self):
        submission_models.FrozenAuthor.objects.filter(pk=self.first_author.pk).update(frozen_email="")
        job = self.check(self.articles_csv(
            ["Janeway ID", "Author ID", "Author email"],
            [str(self.article.pk), str(self.first_author.pk), "[clear]"],
            [str(self.article.pk), str(self.second_author.pk), ""],
        ))
        item = job.items.get()
        self.assertEqual(item.changes, [])
        self.assertTrue(any("Janeway account" in w["message"] for w in item.warnings))

    def test_keywords_follow_their_order(self):
        submission_models.KeywordArticle.objects.filter(
            article=self.article, keyword__word="history",
        ).update(order=5)
        self.assertEqual(self.export_rows()[0]["Keywords"], "science, history")
        self.round_trip()

    def test_keywords_with_line_breaks(self):
        from plugins.batch import values

        words = ["a\nb", "c, d", "e"]
        self.assertEqual(values.split_keywords(values.join_keywords(words)), words)
        self.assertEqual(values.split_keywords("one\ntwo, three"), ["one", "two", "three"])

    def test_deleted_custom_field_answers_are_exported(self):
        # Janeway 1.8 doesn't keep a deleted field's name on its answers.
        submission_models.FieldAnswer.objects.create(field=None, article=self.article, answer="Kept")
        self.assertEqual(self.export_rows()[0]["Answers to deleted custom fields"], "Deleted field: Kept")
        self.round_trip()

    # Affiliations

    def test_clearing_a_department(self):
        data = self.articles_csv(
            ["Janeway ID", "Author ID", "Author department"],
            [str(self.article.pk), str(self.first_author.pk), "[clear]"],
            [str(self.article.pk), str(self.second_author.pk), ""],
        )
        self.check_and_apply(data)
        primary = self.first_author.primary_affiliation()
        self.assertEqual(primary.department, "")
        self.assertEqual(str(primary.organization), "University of Cambridge")
        self.assertEqual(self.first_author.affiliations.count(), 1)
        self.round_trip()

    def test_setting_and_clearing_a_country(self):
        core_models.Country.objects.get_or_create(code="GB", defaults={"name": "United Kingdom"})
        header = ["Janeway ID", "Author ID", "Author country"]
        other = [str(self.article.pk), str(self.second_author.pk), ""]
        self.check_and_apply(self.articles_csv(header, [str(self.article.pk), str(self.first_author.pk), "GB"], other))
        self.assertEqual(self.first_author.primary_affiliation().organization.country.code, "GB")
        self.check_and_apply(self.articles_csv(header, [str(self.article.pk), str(self.first_author.pk), "[clear]"], other))
        self.assertIsNone(self.first_author.primary_affiliation().organization.country)
        self.round_trip()

    def ror_link(self):
        country, _ = core_models.Country.objects.get_or_create(code="GB", defaults={"name": "United Kingdom"})
        org = core_models.Organization.objects.create(ror_id="013meh722")
        core_models.OrganizationName.objects.create(value="Cambridge (ROR)", ror_display_for=org)
        org.locations.add(core_models.Location.objects.create(name="Cambridge", country=country))
        affiliation = self.first_author.primary_affiliation()
        affiliation.organization = org
        affiliation.save()
        return org

    def test_department_change_keeps_the_ror_link(self):
        org = self.ror_link()
        self.check_and_apply(self.articles_csv(
            ["Janeway ID", "Author ID", "Author department"],
            [str(self.article.pk), str(self.first_author.pk), "Zoology"],
            [str(self.article.pk), str(self.second_author.pk), ""],
        ))
        primary = self.first_author.primary_affiliation()
        self.assertEqual(primary.organization, org)
        self.assertEqual(primary.department, "Zoology")
        self.assertEqual(self.first_author.affiliations.count(), 1)

    def test_country_of_a_ror_organisation_is_not_changed(self):
        self.ror_link()
        core_models.Country.objects.get_or_create(code="FR", defaults={"name": "France"})
        job = self.check(self.articles_csv(
            ["Janeway ID", "Author ID", "Author country"],
            [str(self.article.pk), str(self.first_author.pk), "FR"],
            [str(self.article.pk), str(self.second_author.pk), ""],
        ))
        item = job.items.get()
        self.assertEqual(item.changes, [])
        self.assertTrue(any("ROR record" in w["message"] for w in item.warnings))

    def test_unflagged_affiliation_is_updated_not_duplicated(self):
        org = self.ror_link()
        core_models.ControlledAffiliation.objects.filter(frozen_author=self.first_author).update(is_primary=False)
        self.check_and_apply(self.articles_csv(
            ["Janeway ID", "Author ID", "Author ROR", "Author department"],
            [str(self.article.pk), str(self.first_author.pk), "013meh722", "Zoology"],
            [str(self.article.pk), str(self.second_author.pk), "", ""],
        ))
        self.assertEqual(self.first_author.affiliations.count(), 1)
        self.assertEqual(self.first_author.primary_affiliation().organization, org)

    def test_ror_checksum(self):
        job = self.check(self.articles_csv(
            ["Janeway ID", "Author ID", "Author ROR"],
            [str(self.article.pk), str(self.first_author.pk), "013meh723"],
            [str(self.article.pk), str(self.second_author.pk), ""],
        ))
        self.assertIn("isn't a valid ROR ID", self.problems(job)[0])

    def test_withdrawn_ror_is_a_warning(self):
        org = self.ror_link()
        org.ror_status = "withdrawn"
        org.save()
        job = self.check(self.articles_csv(
            ["Janeway ID", "Author ID", "Author ROR"],
            [str(self.article.pk), str(self.second_author.pk), "013meh722"],
            [str(self.article.pk), str(self.first_author.pk), ""],
        ))
        warnings = [w["message"] for w in job.items.get().warnings]
        self.assertTrue(any("withdrawn" in w for w in warnings), warnings)

    # Authors without IDs

    def test_authors_without_ids_are_matched(self):
        job = self.check_and_apply(self.articles_csv(
            ["Janeway ID", "Author given name", "Author surname", "Author email"],
            [str(self.article.pk), "Charles", "Darwin", "darwin@example.org"],
            [str(self.article.pk), "Alfred Russel", "Wallace", "wallace@example.org"],
        ))
        fields = [c["field"] for c in job.items.get().changes]
        self.assertNotIn("Remove author", fields)
        self.assertEqual(fields, ["Alfred Wallace: Given name"])
        ids = list(self.article.frozen_authors().order_by("order").values_list("pk", flat=True))
        self.assertEqual(ids, [self.first_author.pk, self.second_author.pk])

    def test_removal_without_ids_is_a_warning(self):
        job = self.check(self.articles_csv(
            ["Janeway ID", "Author given name", "Author surname"],
            [str(self.article.pk), "Charles", "Darwin"],
        ))
        item = job.items.get()
        self.assertIn("Remove author", [c["field"] for c in item.changes])
        self.assertTrue(any("will be removed" in w["message"] for w in item.warnings))

    # New articles and issues

    def test_new_article_has_no_submission_date(self):
        job = self.check_and_apply(self.articles_csv(
            ["Janeway ID", "Article title", "Article section", "Author surname"],
            ["new-1", "Back content", "Articles", "Newton"],
        ))
        self.assertIsNone(job.items.get().article.date_submitted)

    def test_collections_are_not_issues(self):
        from journal import models as journal_models

        collection_type, _ = journal_models.IssueType.objects.get_or_create(journal=self.journal, code="collection")
        journal_models.Issue.objects.create(
            journal=self.journal, volume=9, issue="9", issue_type=collection_type,
            date=timezone.now(),
        )
        job = self.check(self.articles_csv(
            ["Janeway ID", "Volume number", "Issue number"],
            [str(self.article.pk), "9", "9"],
        ))
        change = [c for c in job.items.get().changes if c["field"] == "Issue number"][0]
        self.assertIn("new issue", change["new"])

    def test_new_issue_made_meanwhile_is_reused(self):
        from journal import models as journal_models

        job = self.check(self.articles_csv(
            ["Janeway ID", "Volume number", "Issue number"],
            [str(self.article.pk), "7", "1"],
        ))
        made = journal_models.Issue.objects.create(
            journal=self.journal, volume=7, issue="1", date=timezone.now(),
            issue_type=journal_models.IssueType.objects.get(journal=self.journal, code="issue"),
        )
        jobs.start_apply(job)
        job.refresh_from_db()
        self.article.refresh_from_db()
        if job.is_applied:
            self.assertEqual(self.article.primary_issue, made)
        self.assertEqual(journal_models.Issue.objects.filter(journal=self.journal, volume=7).count(), 1)

    # Smaller fixes

    def test_long_new_label_is_a_problem(self):
        job = self.check(self.articles_csv(
            ["Janeway ID", "Article title"], ["new-" + "x" * 120, "Long"],
        ))
        self.assertTrue(any("at most 100" in p for p in self.problems(job)), self.problems(job))

    def test_galley_images_must_be_images(self):
        data = zip_bytes({
            "sheet.csv": "Janeway ID,HTML galley,Galley images\n{},a.html,notes.txt\n".format(self.article.pk).encode(),
            "a.html": b"<html><body>Hi</body></html>",
            "notes.txt": b"not an image",
        })
        job = self.check(SimpleUploadedFile("batch.zip", data))
        self.assertTrue(any("isn't an image" in p for p in self.problems(job)), self.problems(job))

    def test_select_answer_is_stored_as_the_choice(self):
        self.custom_field.kind = "select"
        self.custom_field.choices = "Yes|No"
        self.custom_field.save()
        self.check_and_apply(self.articles_csv(["Janeway ID", "Funding statement"], [str(self.article.pk), "yes"]))
        answer = submission_models.FieldAnswer.objects.get(field=self.custom_field, article=self.article)
        self.assertEqual(answer.answer, "Yes")

    def test_unicode_digits_in_export_ids(self):
        from plugins.batch import forms

        form = forms.ExportForm({"scope": "ids", "ids": "12 ²", "format": "xlsx"}, journal=self.journal)
        self.assertFalse(form.is_valid())
        self.assertIn("ids", form.errors)

    def test_export_filters_by_stage(self):
        from plugins.batch import exporter, forms
        from submission import models as submission_models

        other = submission_models.Article.objects.create(
            journal=self.journal, title="In typesetting", stage=submission_models.STAGE_TYPESETTING,
        )
        choices = dict(exporter.stage_choices(self.journal))
        self.assertIn(submission_models.STAGE_TYPESETTING, choices)
        form = forms.ExportForm(
            {"scope": "all", "stage": submission_models.STAGE_TYPESETTING, "format": "xlsx"}, journal=self.journal,
        )
        self.assertTrue(form.is_valid(), form.errors)
        articles = list(exporter.select_articles(self.journal, form.job_options()))
        self.assertEqual(articles, [other])

    def test_save_result_keeps_applied(self):
        job = self.check(self.articles_csv(["Janeway ID", "Article title"], [str(self.article.pk), "Changed"]))
        stale_copy = Job.objects.get(pk=job.pk)
        jobs.start_apply(job)
        job.refresh_from_db()
        self.assertIsNotNone(job.applied)
        stale_copy.message = "later"
        jobs.save_result(stale_copy)
        job.refresh_from_db()
        self.assertIsNotNone(job.applied)

    def test_discard_refuses_a_running_job(self):
        job = self.check(self.articles_csv(["Janeway ID", "Article title"], [str(self.article.pk), "Changed"]))
        Job.objects.filter(pk=job.pk).update(state=Job.STATE_RUNNING)
        from utils import models as utils_models

        from plugins.batch import plugin_settings

        plugin_settings.install()
        utils_models.Plugin.objects.filter(name="batch").update(enabled=True)
        reload_urls()
        self.client.force_login(self.editor)
        url = reverse("batch_job_discard", kwargs={"job_id": job.pk})
        self.client.post(url, SERVER_NAME="testserver")
        self.assertTrue(Job.objects.filter(pk=job.pk).exists())


@override_settings(URL_CONFIG="domain")
class ServerFileTests(BatchTestCase):
    """Superusers can import a file already in BATCH_SERVER_FOLDER."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        from utils import models as utils_models

        from plugins.batch import plugin_settings

        plugin_settings.install()
        utils_models.Plugin.objects.filter(name="batch").update(enabled=True)
        cls.superuser = helpers.create_user("root@example.org", ["editor"], journal=cls.journal)
        cls.superuser.is_superuser = True
        cls.superuser.is_staff = True
        cls.superuser.is_active = True
        cls.superuser.save()

    def setUp(self):
        super().setUp()
        reload_urls()
        self.folder = os.path.join(self.files_root, "server")
        os.makedirs(os.path.join(self.folder, "spring"))
        self.source = os.path.join(self.folder, "spring", "big.csv")
        with open(self.source, "w", encoding="utf-8") as f:
            f.write("Janeway ID,Rights\n{},From the server\n".format(self.article.pk))

    def post(self, path, user=None):
        self.client.force_login(user or self.superuser)
        return self.client.post(reverse("batch_import_server"), {"path": path}, SERVER_NAME="testserver")

    def test_superuser_imports_a_server_file(self):
        response = self.post("spring/big.csv")
        job = Job.objects.get(original_filename="big.csv")
        self.assertRedirects(response, reverse("batch_job", kwargs={"job_id": job.pk}), fetch_redirect_response=False)
        self.assertTrue(job.can_apply, self.describe(job))
        self.assertEqual(job.items.get().changes[0]["new"], "From the server")
        self.assertTrue(os.path.exists(self.source))
        self.assertNotEqual(os.path.realpath(job.upload_path), os.path.realpath(self.source))

    def test_editors_cannot(self):
        self.assertEqual(self.post("spring/big.csv", user=self.editor).status_code, 403)
        self.assertFalse(Job.objects.filter(original_filename="big.csv").exists())

    def test_only_the_server_folder(self):
        outside = os.path.join(self.files_root, "secret.csv")
        with open(outside, "w") as f:
            f.write("x")
        os.symlink(outside, os.path.join(self.folder, "link.csv"))
        for path in ("../secret.csv", outside, "link.csv", "spring", "nope.csv"):
            response = self.post(path)
            self.assertEqual(response.status_code, 200, path)
            self.assertTrue(response.context["server_form"].errors, path)
        self.assertFalse(Job.objects.exists())

    def test_import_page_shows_it_to_superusers_only(self):
        self.client.force_login(self.superuser)
        page = self.client.get(reverse("batch_import"), SERVER_NAME="testserver")
        self.assertContains(page, "Import a file from the server")
        self.assertContains(page, "spring/big.csv")
        self.client.force_login(self.editor)
        page = self.client.get(reverse("batch_import"), SERVER_NAME="testserver")
        self.assertNotContains(page, "Import a file from the server")

    def test_file_gone_before_the_job_runs(self):
        with override_settings(BATCH_JOB_BACKEND="cron"):
            self.post("spring/big.csv")
        os.remove(self.source)
        job = Job.objects.get(original_filename="big.csv")
        jobs.run_queue(max_seconds=5)
        job.refresh_from_db()
        self.assertEqual(job.state, Job.STATE_FAILED)
        self.assertIn("no longer in the server folder", job.message)


class SeveralSpreadsheetTests(BatchTestCase):
    """A zip may hold several spreadsheets, e.g. one per year's folder."""

    def year(self, year, extra=""):
        return (
            "Janeway ID,Article title,Article section,Author surname,PDF galley\n"
            "new-1,Paper of {0},Articles,Smith,files/new-1/article.pdf\n"
            "new-2,Second of {0},Articles,Jones,\n{1}".format(year, extra)
        ).encode()

    def zip_of_years(self, **extra):
        return SimpleUploadedFile("archives.zip", zip_bytes({
            "archives/1974/meta-1974.csv": self.year(1974, extra.get("y1974", "")),
            "archives/1974/files/new-1/article.pdf": b"%PDF-1.4 1974",
            "archives/1982/meta-1982.csv": self.year(1982, extra.get("y1982", "")),
            "archives/1982/files/new-1/article.pdf": b"%PDF-1.4 1982",
        }))

    def test_each_spreadsheet_is_read_with_its_own_files(self):
        job = self.check_and_apply(self.zip_of_years())
        keys = sorted(job.items.values_list("key", flat=True))
        self.assertEqual(keys, ["new-1974-1", "new-1974-2", "new-1982-1", "new-1982-2"])
        for year in (1974, 1982):
            article = job.items.get(key="new-{}-1".format(year)).article
            self.assertEqual(article.title, "Paper of {}".format(year))
            galley = article.galley_set.get()
            with open(galley.file.self_article_path(), "rb") as f:
                self.assertEqual(f.read(), "%PDF-1.4 {}".format(year).encode())

    def test_problems_say_which_file_and_row(self):
        job = self.check(self.zip_of_years(y1982="new-3,,Nowhere,,\n"))
        item = job.items.get(key="new-1982-3")
        entry = item.problems[0]
        self.assertEqual((entry["file"], entry["file_row"]), ("archives/1982/meta-1982.csv", 4))
        self.assertEqual(item.rows, {"Articles": [4], "file": "archives/1982/meta-1982.csv"})

    def test_a_new_file_never_continues_the_last_article(self):
        data = zip_bytes({
            "a.csv": "Janeway ID,Article title,Author surname\nnew-1,One,Smith\n".encode(),
            "b.csv": "Janeway ID,Article title,Author surname\n,,Jones\n".encode(),
        })
        job = self.check(SimpleUploadedFile("two.zip", data))
        self.assertTrue(any("no Janeway ID" in p for p in self.problems(job)), self.problems(job))

    def test_labels_are_left_alone_when_they_dont_clash(self):
        data = zip_bytes({
            "a.csv": "Janeway ID,Article title,Article section\nnew-1,One,Articles\n".encode(),
            "b.csv": "Janeway ID,Article title,Article section\nnew-2,Two,Articles\n".encode(),
        })
        job = self.check(SimpleUploadedFile("two.zip", data))
        self.assertEqual(sorted(job.items.values_list("key", flat=True)), ["new-1", "new-2"])

    def test_file_labels(self):
        self.assertEqual(
            spreadsheets.file_labels(["x/proceedings-meta-1974.csv", "y/proceedings-meta-1982.csv"]),
            {"x/proceedings-meta-1974.csv": "1974", "y/proceedings-meta-1982.csv": "1982"},
        )
        self.assertEqual(
            spreadsheets.file_labels(["a/data.csv", "b/data.csv"]),
            {"a/data.csv": "file1", "b/data.csv": "file2"},
        )


class SampleZipTests(BatchTestCase):
    def test_sample_zip_checks_cleanly(self):
        from plugins.batch import samples

        for code, name in (("GB", "United Kingdom"), ("ES", "Spain"), ("JP", "Japan"), ("ZA", "South Africa")):
            core_models.Country.objects.get_or_create(code=code, defaults={"name": name})
        path = os.path.join(self.files_root, "sample.zip")
        samples.write_sample_zip(self.journal, path)
        with open(path, "rb") as f:
            job = self.check(SimpleUploadedFile("sample.zip", f.read()))
        self.assertTrue(job.can_apply, self.describe(job))
        self.assertEqual(job.summary["create"], 3)
        jobs.start_apply(job)
        job.refresh_from_db()
        types = sorted(
            galley.type for item in job.items.all() for galley in item.article.galley_set.all()
        )
        self.assertEqual(types, ["html", "pdf", "xml"])
        xml = job.items.get(key="new-2").article.galley_set.get()
        self.assertEqual(xml.images.count(), 2)


# The old imports plugin's metadata template, in its order.
OLD_HEADERS = (
    "Janeway ID,Article title,Article abstract,Keywords,Rights,Licence,Language,"
    "Peer reviewed (Y/N),Author salutation,Author given name,Author middle name,"
    "Author surname,Author suffix,Author email,Author ORCID,Author institution,"
    "Author department,Author biography,Author is primary (Y/N),"
    "Author is corporate (Y/N),DOI,DOI (URL form),Date accepted,Date published,"
    "Article number,First page,Last page,Page numbers (custom),Competing interests,"
    "Article section,Stage,File import identifier,Journal code,"
    "Journal title override,ISSN override,Volume number,Issue number,Issue title,"
    "Issue pub date,PDF URI"
).split(",")


OLD_FORMAT = (
    "Janeway ID,Article title,Article section,Peer reviewed (Y/N),Author given name,"
    "Author surname,Author email,Author is primary (Y/N),Rights,PDF URI\n"
    ",First paper,Articles,Y,Ada,Okafor,ada@example.net,Y,,First paper\n"
    ",,,Y,Tomás,Ruiz,,N,,\n"
    ",,,Y,,,,Y,,\n"
    ",,,Y,,,,Y,,\n"
    ",Second paper,Articles,Y,Mei,Chen,,N,,files/second.pdf\n"
    "{pk},,,,,,,,Updated rights,\n"
)


class OldFormatTests(BatchTestCase):
    """Files made for the old imports plugin: the only format read."""

    def zip(self):
        return SimpleUploadedFile("old.zip", zip_bytes({
            "old.csv": OLD_FORMAT.format(pk=self.article.pk).encode(),
            "First paper.pdf": b"%PDF-1.4 first",
            "files/second.pdf": b"%PDF-1.4 second",
        }))

    def test_old_format_is_read_with_the_old_rules(self):
        job = jobs.start_import(self.journal, self.editor, self.zip())
        job.refresh_from_db()
        self.assertTrue(job.can_apply, self.describe(job))
        self.assertEqual((job.summary["create"], job.summary["update"]), (2, 1))
        first = job.items.get(key="new-1")
        fields = [c["field"] for c in first.changes]
        self.assertIn("New author: Ada Okafor", fields)
        self.assertIn("New author: Tomás Ruiz", fields)
        self.assertIn("PDF galley", fields)
        self.assertTrue(any("corresponding author" in w["message"] for w in first.warnings))
        jobs.start_apply(job)
        job.refresh_from_db()
        self.assertTrue(job.is_applied, self.describe(job))
        second = job.items.get(key="new-2").article
        with open(second.galley_set.get().file.self_article_path(), "rb") as f:
            self.assertEqual(f.read(), b"%PDF-1.4 second")
        self.article.refresh_from_db()
        self.assertEqual(self.article.rights, "Updated rights")

    def test_missing_pdf_is_a_problem(self):
        data = OLD_FORMAT.format(pk=self.article.pk).replace("files/second.pdf", "nowhere")
        job = jobs.start_import(self.journal, self.editor, SimpleUploadedFile("old.zip", zip_bytes({
            "old.csv": data.encode(), "First paper.pdf": b"%PDF-1.4 first",
        })))
        job.refresh_from_db()
        self.assertTrue(any("nowhere.pdf isn't in the zip" in p for p in self.problems(job)), self.problems(job))

    def test_chunked_upload_reads_the_old_format(self):
        from utils import models as utils_models

        from plugins.batch import plugin_settings

        plugin_settings.install()
        utils_models.Plugin.objects.filter(name="batch").update(enabled=True)
        reload_urls()
        self.client.force_login(self.editor)
        content = OLD_FORMAT.format(pk=self.article.pk).encode()

        def post(name, data, **kwargs):
            return self.client.post(reverse(name, kwargs=kwargs), data, SERVER_NAME="testserver")

        upload = post("batch_upload_start", {"filename": "old.csv", "size": len(content)}).json()
        post("batch_upload_chunk", {"offset": 0, "chunk": SimpleUploadedFile("blob", content)}, upload_id=upload["id"])
        post("batch_upload_finish", {}, upload_id=upload["id"])
        job = Job.objects.get()
        # A CSV on its own can't hold the PDFs, but its rows were read the
        # old way: two new articles and an update.
        self.assertEqual(sorted(job.items.values_list("key", flat=True)), sorted(["new-1", "new-2", str(self.article.pk)]))


class OldFormatReviewTests(BatchTestCase):
    """Old-format fixes from the full review."""

    def check_old(self, text, name="old.csv", members=None):
        if members is not None:
            upload = SimpleUploadedFile(name, zip_bytes(dict(members, **{"old.csv": text.encode()})))
        else:
            upload = SimpleUploadedFile(name, text.encode())
        job = jobs.start_import(self.journal, self.editor, upload)
        job.refresh_from_db()
        return job

    def test_excel_error_in_janeway_id_is_still_a_problem(self):
        job = self.check_old(
            "Janeway ID,Article title,Article section\n"
            "#REF!,A paper,Articles\n"
        )
        self.assertFalse(job.can_apply)
        self.assertEqual(job.summary["create"], 0)
        self.assertTrue(any("Excel shows an error" in p for p in self.problems(job)), self.problems(job))

    def test_excel_error_only_rows_are_skipped(self):
        job = self.check_old(
            "Janeway ID,Article title,Article section\n"
            ",A paper,Articles\n"
            "#REF!,#REF!,\n"
        )
        self.assertTrue(job.can_apply, self.describe(job))

    def test_author_row_with_article_data_is_a_problem(self):
        job = self.check_old(
            "Janeway ID,Article title,Article abstract,Article section,Author surname\n"
            ",A paper,,Articles,Okafor\n"
            ",,An abstract for a paper whose title was left out,,Ruiz\n"
        )
        self.assertFalse(job.can_apply)
        self.assertTrue(any("can only hold an author" in p for p in self.problems(job)), self.problems(job))

    def test_filled_down_values_on_author_rows_are_fine(self):
        job = self.check_old(
            "Janeway ID,Article title,Article section,Author surname\n"
            ",A paper,Articles,Okafor\n"
            ",,Articles,Ruiz\n"
        )
        self.assertTrue(job.can_apply, self.describe(job))
        fields = [c["field"] for c in job.items.get().changes]
        self.assertIn("New author: Ruiz", " ".join(fields))

    def test_corporate_author_rows_are_authors(self):
        job = self.check_old(
            "Janeway ID,Article title,Article section,Author surname,Author is corporate (Y/N),Author institution\n"
            ",A paper,Articles,Okafor,,\n"
            ",,,,Yes,The Consortium\n"
        )
        self.assertTrue(job.can_apply, self.describe(job))
        fields = " ".join(c["field"] for c in job.items.get().changes)
        self.assertIn("The Consortium", fields)

    def test_skipped_rows_are_reported(self):
        job = self.check_old(
            "Janeway ID,Article title,Article section,Author given name,Author surname\n"
            ",A paper,Articles,Ada,Okafor\n"
            ",,,Tomás,\n"
        )
        messages = [w["message"] for w in job.summary["file_warnings"]]
        self.assertTrue(any("1 row had no Janeway ID" in m and "row 3" in m for m in messages), messages)

    def test_janeway_id_column_can_be_left_out(self):
        job = self.check_old("Article title,Article section\nA paper,Articles\n")
        self.assertTrue(job.can_apply, self.describe(job))
        self.assertEqual(job.summary["create"], 1)

    def test_windows_pdf_uri_is_found(self):
        job = self.check_old(
            "Article title,Article section,PDF URI\n"
            "A paper,Articles,C:\\Users\\ed\\pdfs\\paper12.pdf\n",
            name="old.zip", members={"paper12.pdf": b"%PDF-1.4 x"},
        )
        self.assertTrue(job.can_apply, self.describe(job))
        self.assertIn("PDF galley", [c["field"] for c in job.items.get().changes])

    def test_pdf_uri_without_a_zip_is_ignored_with_a_warning(self):
        job = self.check_old("Article title,Article section,PDF URI\nA paper,Articles,https://example.org/x.pdf\n")
        self.assertTrue(job.can_apply, self.describe(job))
        messages = [w["message"] for w in job.summary["file_warnings"]]
        self.assertTrue(any("PDF URI" in m for m in messages), messages)

    def test_problems_file_is_the_uploaded_sheet(self):
        job = self.check_old(
            "Janeway ID,Article title,Article section,PDF URI\n"
            ",A paper,Articles,first\n"
            ",,,\n"
            "filler,,,\n"
            ",Another,Nowhere section,second\n",
            name="old.zip", members={"first.pdf": b"%PDF-1.4 x", "second.pdf": b"%PDF-1.4 y"},
        )
        name = job.options.get("problems_file")
        self.assertTrue(name, self.describe(job))
        with open(job.path(name), encoding="utf-8-sig") as f:
            rows = list(csv.reader(f))
        self.assertIn("PDF URI", rows[0])
        self.assertNotIn("PDF galley", rows[0])
        uri = rows[0].index("PDF URI")
        # The blank row is an empty line, keeping the rows below in place.
        self.assertEqual(rows[2], [])
        self.assertEqual([row[uri] if row else "" for row in rows[1:5]], ["first", "", "", "second"])
        self.assertEqual(rows[3][0], "filler")
        self.assertEqual(rows[1][0], "")

    def test_excel_error_kind_is_kept_when_the_file_name_has_brackets(self):
        text = "Article title,Article section,Author surname,Author email\nA paper,Articles,Okafor,#REF!\n"
        upload = SimpleUploadedFile("old.zip", zip_bytes({
            "Proceedings (2019).csv": text.encode(), "Proceedings (2020).csv": text.encode(),
        }))
        job = jobs.start_import(self.journal, self.editor, upload)
        job.refresh_from_db()
        messages = [w["message"] for w in job.summary["file_warnings"] if "Excel error" in w["message"]]
        self.assertTrue(messages)
        self.assertTrue(all("(#REF!)" in m for m in messages), messages)

    def test_upload_start_for_a_finished_upload_shows_its_job(self):
        from utils import models as utils_models

        from plugins.batch import plugin_settings

        plugin_settings.install()
        utils_models.Plugin.objects.filter(name="batch").update(enabled=True)
        reload_urls()
        self.client.force_login(self.editor)
        content = OLD_FORMAT.format(pk=self.article.pk).encode()

        def post(name, data, **kwargs):
            return self.client.post(reverse(name, kwargs=kwargs), data, SERVER_NAME="testserver")

        upload = post("batch_upload_start", {"filename": "old.csv", "size": len(content)}).json()
        post("batch_upload_chunk", {"offset": 0, "chunk": SimpleUploadedFile("blob", content)}, upload_id=upload["id"])
        post("batch_upload_finish", {}, upload_id=upload["id"])
        same = post("batch_upload_start", {
            "filename": "old.csv", "size": len(content), "resume": upload["id"],
        }).json()
        self.assertIn("url", same)
        self.assertEqual(same["url"], reverse("batch_job", kwargs={"job_id": Job.objects.get().pk}))


class FormulaLeftoverTests(BatchTestCase):
    """Old-tool sheets carry broken formulas; the import reads past them."""

    def check_old(self, text):
        job = jobs.start_import(self.journal, self.editor, SimpleUploadedFile("old.csv", text.encode()))
        job.refresh_from_db()
        return job

    def test_excel_errors_are_read_as_blank(self):
        job = self.check_old(
            "Janeway ID,Article title,Article section,Author given name,Author surname,Author email,Author is primary (Y/N)\n"
            ",A paper,Articles,#REF!,,#REF!,Y\n"
            ",,,#VALUE!,,#VALUE!,Y\n"
            ",Another,Articles,Ada,Okafor,Ada Okafor@journal.com,N\n"
        )
        self.assertTrue(job.can_apply, self.describe(job))
        self.assertEqual(job.summary["create"], 2)
        messages = [w["message"] for w in job.summary["file_warnings"]]
        self.assertTrue(any("showed an Excel error" in m for m in messages), messages)
        self.assertTrue(any("no author name" in m for m in messages), messages)
        another = job.items.get(key="new-2")
        self.assertTrue(any("left out" in w["message"] for w in another.warnings))

    def test_excel_errors_still_stop_the_new_format(self):
        job = jobs.start_import(self.journal, self.editor, self.articles_csv(
            ["Janeway ID", "Rights"], [str(self.article.pk), "#REF!"],
        ))
        job.refresh_from_db()
        self.assertFalse(job.can_apply)


class FullReviewTests(BatchTestCase):
    """Fixes from the full review of the plugin."""

    def round_trip(self, file_format=spreadsheets.CSV):
        export = self.export_job(file_format)
        with open(export.result_path, "rb") as f:
            job = self.check(SimpleUploadedFile(export.result_name, f.read()))
        self.assertFalse(job.problem_count, self.describe(job))
        changed = [(item.key, item.changes) for item in job.items.exclude(action=JobItem.ACTION_UNCHANGED)]
        self.assertEqual(changed, [], self.describe(job))

    def test_corresponding_author_moves_whatever_the_row_order(self):
        wallace = helpers.create_user("wallace@example.org", ["author"], journal=self.journal)
        self.second_author.author = wallace
        self.second_author.save()
        header = ["Janeway ID", "Author ID", "Author is primary (Y/N)"]
        self.check_and_apply(self.articles_csv(
            header,
            [str(self.article.pk), str(self.second_author.pk), "Y"],
            ["", str(self.first_author.pk), "N"],
        ))
        self.article.refresh_from_db()
        self.assertEqual(self.article.correspondence_author, wallace)

    def test_n_on_the_corresponding_author_alone_still_clears_it(self):
        header = ["Janeway ID", "Author ID", "Author is primary (Y/N)"]
        self.check_and_apply(self.articles_csv(
            header,
            [str(self.article.pk), str(self.first_author.pk), "N"],
            ["", str(self.second_author.pk), ""],
        ))
        self.article.refresh_from_db()
        self.assertIsNone(self.article.correspondence_author)

    def test_changing_a_country_leaves_a_shared_organisation_alone(self):
        core_models.Country.objects.get_or_create(code="FR", defaults={"name": "France"})
        organization = self.first_author.primary_affiliation().organization
        elsewhere = helpers.create_frozen_author(
            self.other_article, first_name="Charles", last_name="Darwin",
            frozen_email="darwin@example.org", frozen_orcid="", name_suffix="", order=1,
        )
        core_models.ControlledAffiliation.objects.create(
            frozen_author=elsewhere, organization=organization, is_primary=True,
        )
        self.check_and_apply(self.articles_csv(
            ["Janeway ID", "Author ID", "Author country"],
            [str(self.article.pk), str(self.first_author.pk), "FR"],
            ["", str(self.second_author.pk), ""],
        ))
        mine = self.first_author.primary_affiliation().organization
        self.assertEqual(mine.country.code, "FR")
        self.assertEqual(str(mine), "University of Cambridge")
        self.assertNotEqual(mine.pk, organization.pk)
        organization.refresh_from_db()
        self.assertIsNone(organization.country)
        self.round_trip()

    def test_department_change_doesnt_touch_the_organisation(self):
        organization = self.first_author.primary_affiliation().organization
        self.check_and_apply(self.articles_csv(
            ["Janeway ID", "Author ID", "Author department"],
            [str(self.article.pk), str(self.first_author.pk), "Zoology"],
            ["", str(self.second_author.pk), ""],
        ))
        affiliation = self.first_author.primary_affiliation()
        self.assertEqual((affiliation.organization_id, affiliation.department), (organization.pk, "Zoology"))

    def test_same_new_article_applied_twice_stops_the_second(self):
        def upload():
            return self.articles_csv(
                ["Janeway ID", "Article title", "Article section", "Author surname"],
                ["new-1", "A brand new article", "Articles", "Smith"],
            )
        first, second = self.check(upload()), self.check(upload())
        jobs.start_apply(first)
        jobs.start_apply(second)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertTrue(first.is_applied, self.describe(first))
        self.assertFalse(second.is_applied)
        self.assertIn("edited in Janeway", second.message)
        self.assertEqual(submission_models.Article.objects.filter(
            journal=self.journal, title="A brand new article").count(), 1)

    def test_same_title_twice_in_one_file_warns_about_each(self):
        job = self.check(self.articles_csv(
            ["Janeway ID", "Article title", "Article section"],
            ["new-1", "Twins", "Articles"],
            ["new-2", "Twins", "Articles"],
        ))
        for key in ("new-1", "new-2"):
            warnings = [w["message"] for w in job.items.get(key=key).warnings]
            self.assertTrue(any("same title" in w for w in warnings), warnings)

    def test_an_author_listed_twice_is_a_problem(self):
        job = self.check(self.articles_csv(
            ["Janeway ID", "Author ID", "Author surname", "Author email"],
            [str(self.article.pk), str(self.first_author.pk), "", ""],
            ["", "", "Darwin", "darwin@example.org"],
            ["", str(self.second_author.pk), "", ""],
        ))
        self.assertFalse(job.can_apply)
        self.assertTrue(any("listed twice" in p for p in self.problems(job)), self.problems(job))

    def test_two_new_rows_with_one_email_are_a_problem(self):
        job = self.check(self.articles_csv(
            ["Janeway ID", "Article title", "Article section", "Author surname", "Author email"],
            ["new-1", "Paper", "Articles", "Okafor", "ada@example.net"],
            ["", "", "", "Okafor", "Ada@example.net"],
        ))
        self.assertTrue(any("listed twice" in p for p in self.problems(job)), self.problems(job))

    def test_a_run_that_lost_its_job_doesnt_commit(self):
        from plugins.batch import applier

        job = self.check(self.articles_csv(
            ["Janeway ID", "Article title", "Article section"], ["new-1", "Lost run", "Articles"],
        ))
        original = applier.apply

        def failed_meanwhile(*args, **kwargs):
            # The sweep fails the job as stuck while it runs.
            Job.objects.filter(pk=job.pk).update(state=Job.STATE_FAILED)
            return original(*args, **kwargs)

        with mock.patch.object(applier, "apply", failed_meanwhile):
            jobs.start_apply(job)
        job.refresh_from_db()
        self.assertIsNone(job.applied)
        self.assertEqual(job.state, Job.STATE_FAILED)
        self.assertFalse(submission_models.Article.objects.filter(title="Lost run").exists())

    def test_spreadsheet_that_unpacks_too_big_is_refused(self):
        buffer = io.BytesIO()
        book = openpyxl.Workbook()
        book.active.title = "Articles"
        book.active.append(["Janeway ID", "Rights"])
        book.active.append([str(self.article.pk), "x" * 3000])
        book.save(buffer)
        with override_settings(BATCH_MAX_SHEET_MB=0):
            job = self.check(SimpleUploadedFile("big.xlsx", buffer.getvalue()))
        self.assertTrue(any("too big to read" in p for p in self.problems(job)), self.problems(job))

    def test_formula_headers_and_problem_text_are_escaped(self):
        self.assertEqual(spreadsheets.csv_escape("'=1+1"), "''=1+1")
        self.assertEqual(spreadsheets.csv_unescape(spreadsheets.csv_escape("'=1+1")), "'=1+1")
        out = io.StringIO()
        spreadsheets.write_csv(out, ["=HYPERLINK(1)"], [["a"]], problems={2: {"": "=bad"}})
        lines = out.getvalue().splitlines()
        self.assertTrue(lines[0].startswith("'=HYPERLINK"), lines)
        self.assertTrue(lines[1].endswith("'=bad"), lines)
        path = os.path.join(tempfile.mkdtemp(dir=self.files_root), "x.xlsx")
        spreadsheets.write_xlsx(path, {"Articles": (["=HYPERLINK(1)"], [["a"]])})
        cell = openpyxl.load_workbook(path)["Articles"]["A1"]
        self.assertEqual((cell.data_type, cell.value), ("s", "=HYPERLINK(1)"))

    def test_keywords_differing_only_in_case_link_once(self):
        job = self.check(self.articles_csv(["Janeway ID", "Keywords"], [str(self.article.pk), "Zebra, zebra"]))
        self.assertTrue(job.can_apply, self.describe(job))
        existing = submission_models.Keyword.objects.create(word="zebra")
        real_filter = submission_models.Keyword.objects.filter

        def case_blind(**kwargs):
            # As on MySQL's usual collation: both spellings find one keyword.
            if set(kwargs) == {"word"} and kwargs["word"].lower() == "zebra":
                return real_filter(pk=existing.pk)
            return real_filter(**kwargs)

        with mock.patch.object(submission_models.Keyword.objects, "filter", side_effect=case_blind):
            jobs.start_apply(job)
        job.refresh_from_db()
        self.assertTrue(job.is_applied, self.describe(job))
        self.assertEqual(
            list(submission_models.KeywordArticle.objects.filter(article=self.article).values_list("keyword__word", flat=True)),
            ["zebra"],
        )

    def test_unknown_language_exports_and_reimports_unchanged(self):
        submission_models.Article.objects.filter(pk=self.article.pk).update(language="zzz")
        self.round_trip()

    def test_collection_primary_issue_isnt_the_issue(self):
        from journal import models as journal_models

        collection_type, _ = journal_models.IssueType.objects.get_or_create(
            journal=self.journal, code="collection", defaults={"pretty_name": "Collection"},
        )
        collection = journal_models.Issue.objects.create(
            journal=self.journal, issue_type=collection_type, volume=0, issue="0", issue_title="Best of",
        )
        collection.articles.add(self.article)
        submission_models.Article.objects.filter(pk=self.article.pk).update(primary_issue=collection)
        # Its regular issue (3/2) is the one shown, so this is no change.
        job = self.check(self.articles_csv(
            ["Janeway ID", "Volume number", "Issue number"], [str(self.article.pk), "3", "2"],
        ))
        self.assertEqual(job.status(), "Nothing to change", self.describe(job))
        # Moving it to another issue leaves it in the collection.
        self.check_and_apply(self.articles_csv(
            ["Janeway ID", "Volume number", "Issue number"], [str(self.article.pk), "4", "1"],
        ))
        self.assertIn(self.article, collection.articles.all())
        self.assertNotIn(self.article, self.issue.articles.all())

    def test_server_file_swapped_for_a_link_is_refused(self):
        folder = tempfile.mkdtemp(dir=self.files_root)
        outside = tempfile.mkdtemp(dir=self.files_root)
        with open(os.path.join(outside, "a.csv"), "w") as f:
            f.write("Janeway ID,Rights\n{},x\n".format(self.article.pk))
        os.mkdir(os.path.join(folder, "in"))
        with open(os.path.join(folder, "in", "a.csv"), "w") as f:
            f.write("Janeway ID,Rights\n{},x\n".format(self.article.pk))
        with override_settings(BATCH_SERVER_FOLDER=folder, BATCH_JOB_BACKEND="cron"):
            job = jobs.start_server_import(self.journal, self.editor, os.path.realpath(os.path.join(folder, "in", "a.csv")))
            shutil.rmtree(os.path.join(folder, "in"))
            os.symlink(outside, os.path.join(folder, "in"))
            with self.assertRaises(jobs.ServerFileMissing):
                jobs.copy_server_file(job)


class FarRowTests(BatchTestCase):
    """A value left far below the last article."""

    def stray_xlsx(self, row=200000):
        import openpyxl

        book = openpyxl.Workbook()
        ws = book.active
        ws.title = "Articles"
        ws.append(["Janeway ID", "Article title", "Rights"])
        ws.append([str(self.article.pk), "", "New rights"])
        ws.append(["999999", "", ""])
        ws.cell(row=row, column=3, value="stray")
        buffer = io.BytesIO()
        book.save(buffer)
        return SimpleUploadedFile("articles.xlsx", buffer.getvalue())

    def test_problems_file_keeps_row_numbers_without_filling_the_gap(self):
        import openpyxl

        job = self.check(self.stray_xlsx())
        name = job.options.get("problems_file")
        self.assertTrue(name, self.describe(job))
        path = job.path(name)
        # Full empty rows down to row 200,000 would be many megabytes.
        self.assertLess(os.path.getsize(path), 200 * 1024)
        book = openpyxl.load_workbook(path)
        ws = book["Articles"]
        self.assertEqual(ws.cell(row=3, column=1).value, "999999")
        self.assertTrue(ws.cell(row=3, column=4).value)  # Problems
        self.assertEqual(ws.cell(row=200000, column=3).value, "stray")
        self.assertIsNone(ws.cell(row=100000, column=1).value)

    def test_csv_problems_file_has_empty_lines_for_the_gap(self):
        text = "Janeway ID,Rights\n999999,x\n" + "\n" * 3000 + ",stray\n"
        job = self.check(csv_upload("articles.csv", text))
        name = job.options.get("problems_file")
        self.assertTrue(name, self.describe(job))
        with open(job.path(name), encoding="utf-8-sig") as f:
            rows = list(csv.reader(f))
        self.assertEqual(rows[1][0], "999999")
        self.assertEqual(rows[2], [])
        self.assertEqual(rows[3002][1], "stray")

    def test_far_row_is_a_warning(self):
        job = self.check(self.stray_xlsx())
        messages = [w["message"] for w in job.summary["file_warnings"]]
        self.assertTrue(any("Rows 4 to 199,999 are empty" in m and "row 200,000" in m for m in messages), messages)

    def test_no_warning_for_an_ordinary_sheet(self):
        job = self.check(self.articles_csv(
            ["Janeway ID", "Rights"], [str(self.article.pk), "New rights"],
        ))
        self.assertFalse(job.summary.get("file_warnings"), self.describe(job))

    def test_far_row_in_one_of_several_files_names_the_file(self):
        upload = SimpleUploadedFile("several.zip", zip_bytes({
            "a.csv": "Janeway ID,Rights\n{},x\n".format(self.article.pk).encode(),
            "b.csv": ("Janeway ID,Rights\n{},y\n".format(self.article.pk) + "\n" * 1500 + ",stray\n").encode(),
        }))
        job = self.check(upload)
        messages = [w["message"] for w in job.summary["file_warnings"]]
        self.assertTrue(any(m.startswith("b.csv: Rows 3 to 1,502") for m in messages), messages)


class PreparingTests(BatchTestCase):
    """Jobs are only queued once their file is in place."""

    def old_preparing_job(self, with_file):
        job = jobs.new_import_job(self.journal, self.editor, "articles.csv")
        if with_file:
            with open(job.upload_path, "w") as f:
                f.write("Janeway ID,Rights\n{},Recovered\n".format(self.article.pk))
        Job.objects.filter(pk=job.pk).update(created=timezone.now() - timezone.timedelta(hours=1))
        return job

    def test_new_import_job_isnt_claimable(self):
        job = jobs.new_import_job(self.journal, self.editor, "articles.csv")
        self.assertEqual(job.state, Job.STATE_PREPARING)
        self.assertEqual(job.status(), "Receiving the file")
        self.assertTrue(job.is_active)
        with override_settings(BATCH_JOB_BACKEND="cron"):
            self.assertFalse(jobs.claim(job.pk))

    def test_enqueue_twice_runs_once(self):
        job = jobs.new_import_job(self.journal, self.editor, "articles.csv")
        with open(job.upload_path, "w") as f:
            f.write("Janeway ID,Rights\n{},x\n".format(self.article.pk))
        with override_settings(BATCH_JOB_BACKEND="cron"):
            jobs.enqueue(job)
            queued = job.queued
            self.assertEqual(job.state, Job.STATE_QUEUED)
            jobs.enqueue(job)
        job.refresh_from_db()
        self.assertEqual(job.state, Job.STATE_QUEUED)
        self.assertEqual(job.queued, queued)

    def test_left_preparing_with_its_file_is_queued(self):
        job = self.old_preparing_job(with_file=True)
        with override_settings(BATCH_JOB_BACKEND="cron"):
            jobs.recover_preparing_jobs()
        job.refresh_from_db()
        self.assertEqual(job.state, Job.STATE_QUEUED)

    def test_left_preparing_without_its_file_fails(self):
        job = self.old_preparing_job(with_file=False)
        with override_settings(BATCH_JOB_BACKEND="cron"):
            jobs.recover_preparing_jobs()
        job.refresh_from_db()
        self.assertEqual(job.state, Job.STATE_FAILED)
        self.assertEqual(job.message, jobs.PREPARING_LOST_MESSAGE)

    def test_recent_preparing_job_is_left_alone(self):
        job = jobs.new_import_job(self.journal, self.editor, "articles.csv")
        jobs.recover_preparing_jobs()
        job.refresh_from_db()
        self.assertEqual(job.state, Job.STATE_PREPARING)

    def test_zip_is_opened_once(self):
        upload = SimpleUploadedFile("a.zip", zip_bytes({
            "articles.csv": "Janeway ID,PDF galley\n{},a.pdf\n".format(self.article.pk).encode(),
            "a.pdf": b"%PDF-1.4 a",
        }))
        path = os.path.join(self.files_root, "a.zip")
        with open(path, "wb") as f:
            f.write(upload.read())
        workbook = spreadsheets.read_upload(path, "a.zip")
        with mock.patch("zipfile.ZipFile", wraps=zipfile.ZipFile) as opened:
            for _ in range(3):
                workbook.member_size("a.pdf")
                b"".join(workbook.member_chunks("a.pdf"))
            self.assertEqual(opened.call_count, 1)
        workbook.close()
