"""Batch changes: choosing articles, each kind of change, the job that makes
it, and the pages."""

import re
from unittest import mock

from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from submission import models as submission_models
from utils import models as utils_models
from utils.testing import helpers

from plugins.batch import bulk, forms, jobs, planner
from plugins.batch.models import Job, JobItem
from plugins.batch.tests.test_batch import BatchTestCase
from plugins.batch.tests.test_round2_jobs import PageTestCase


class BulkTestCase(BatchTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.unpublished = helpers.create_article(
            cls.journal, title="A review in progress", section=cls.reviews,
            stage=submission_models.STAGE_UNDER_REVIEW,
        )
        cls.draft = helpers.create_article(
            cls.journal, title="A draft", stage=submission_models.STAGE_UNSUBMITTED,
        )
        cls.next_issue = helpers.create_issue(cls.journal, vol=4, number=1)

    def run_change(self, action, ids=None, **action_options):
        """Start a batch change as the pages would, and run it (inline)."""
        ids = ids if ids is not None else [self.article.pk, self.unpublished.pk]
        options = bulk.job_options(bulk.ACTIONS[action], self.journal, action_options, ids)
        job = jobs.start_bulk(self.journal, self.editor, options)
        job.refresh_from_db()
        return job

    def item(self, job, article):
        return job.items.get(key=str(article.pk))

    def fresh(self, article):
        return submission_models.Article.objects.get(pk=article.pk)


class SelectionTests(BulkTestCase):
    def select(self, **filters):
        return list(bulk.select_articles(self.journal, filters).values_list("pk", flat=True))

    def test_no_filters_is_every_submitted_article_of_this_journal(self):
        found = self.select()
        self.assertIn(self.article.pk, found)
        self.assertIn(self.unpublished.pk, found)
        self.assertNotIn(self.draft.pk, found)
        self.assertNotIn(self.other_article.pk, found)

    def test_title(self):
        self.assertEqual(self.select(q="ORIGINAL"), [self.article.pk])

    def test_author_by_name_email_and_orcid(self):
        self.assertEqual(self.select(author="charles darwin"), [self.article.pk])
        self.assertEqual(self.select(author="WALLACE@example.org"), [self.article.pk])
        self.first_author.frozen_orcid = "0000-0002-1825-0097"
        self.first_author.save()
        self.assertEqual(self.select(author="https://orcid.org/0000-0002-1825-0097"), [self.article.pk])
        self.assertEqual(self.select(author="Nobody"), [])

    def test_keyword_ignores_case(self):
        self.assertEqual(self.select(keyword="History"), [self.article.pk])

    def test_ids_stage_section_and_issue(self):
        self.assertEqual(self.select(id_list=[self.unpublished.pk, self.other_article.pk]), [self.unpublished.pk])
        self.assertEqual(self.select(stage=submission_models.STAGE_UNDER_REVIEW), [self.unpublished.pk])
        self.assertEqual(self.select(section=self.reviews), [self.unpublished.pk])
        self.assertEqual(self.select(issue=self.issue), [self.article.pk])

    def test_chosen_ids_drop_drafts_and_other_journals(self):
        self.assertEqual(
            bulk.chosen_ids(self.journal, [self.unpublished.pk, self.draft.pk, self.other_article.pk, self.article.pk]),
            sorted([self.article.pk, self.unpublished.pk]),
        )

    def test_stage_counts_count_every_article(self):
        helpers.create_article(self.journal, title="Another", stage=submission_models.STAGE_PUBLISHED)
        from plugins.batch import exporter

        self.assertIn(("Published", "Published (2)"), exporter.stage_choices(self.journal))

    def test_parse_ids(self):
        self.assertEqual(forms.parse_ids("12, 15 30;x ²"), ([12, 15, 30], ["x", "²"]))
        self.assertEqual(forms.parse_ids("99999999999"), ([], ["99999999999"]))


class ActionTests(BulkTestCase):
    def test_section(self):
        job = self.run_change("section", section=self.reviews.pk, section_name="Reviews")
        self.assertEqual(self.fresh(self.article).section, self.reviews)
        self.assertEqual(self.item(job, self.article).changes[0]["old"], "Articles")
        self.assertEqual(self.item(job, self.unpublished).action, JobItem.ACTION_UNCHANGED)
        self.assertEqual(job.summary["update"], 1)
        self.assertEqual(job.summary["unchanged"], 1)

    def test_licence(self):
        other = submission_models.Licence.objects.create(
            journal=self.journal, name="CC0", short_name="CC0", url="https://creativecommons.org/publicdomain/zero/1.0/",
        )
        self.run_change("licence", licence=other.pk, licence_name="CC0")
        self.assertEqual(self.fresh(self.article).license, other)
        self.assertEqual(self.fresh(self.unpublished).license, other)

    def test_issue_move_takes_the_article_out_of_its_other_issues(self):
        from journal import models as journal_models

        collection = helpers.create_issue(self.journal, vol=0, number=0, articles=[self.article])
        collection.issue_type = journal_models.IssueType.objects.get_or_create(
            journal=self.journal, code="collection", defaults={"pretty_name": "Collection"},
        )[0]
        collection.save()
        self.run_change("issue", ids=[self.article.pk], change=bulk.MOVE, issue=self.next_issue.pk, issue_name="4 (1)")
        article = self.fresh(self.article)
        self.assertEqual(article.primary_issue, self.next_issue)
        self.assertNotIn(self.issue, article.issues.all())
        self.assertIn(collection, article.issues.all())

    def test_issue_leave(self):
        job = self.run_change("issue", change=bulk.LEAVE, issue=self.issue.pk, issue_name="3 (2)")
        article = self.fresh(self.article)
        self.assertIsNone(article.primary_issue)
        self.assertNotIn(self.issue, article.issues.all())
        self.assertEqual(self.item(job, self.unpublished).action, JobItem.ACTION_UNCHANGED)

    def test_keywords_add_prepend_remove_and_clear(self):
        self.run_change("keywords", ids=[self.article.pk], change=bulk.ADD, words=["Science", "maths"])
        self.assertEqual(planner.keyword_words(self.article), ["history", "science", "maths"])
        self.run_change("keywords", ids=[self.article.pk], change=bulk.PREPEND, words=["first"])
        self.assertEqual(planner.keyword_words(self.article), ["first", "history", "science", "maths"])
        self.run_change("keywords", ids=[self.article.pk], change=bulk.REMOVE, words=["HISTORY", "absent"])
        self.assertEqual(planner.keyword_words(self.article), ["first", "science", "maths"])
        job = self.run_change("keywords", ids=[self.article.pk], change=bulk.CLEAR, words=[])
        self.assertEqual(planner.keyword_words(self.article), [])
        self.assertEqual(self.item(job, self.article).changes[0]["old"], "first, science, maths")

    def test_language(self):
        self.run_change("language", ids=[self.article.pk], language="fra")
        self.assertEqual(self.fresh(self.article).language, "fra")

    def test_peer_reviewed(self):
        self.run_change("peer_reviewed", ids=[self.article.pk], peer_reviewed=False)
        self.assertFalse(self.fresh(self.article).peer_reviewed)

    def test_publication_date_skips_unpublished_articles(self):
        job = self.run_change("date_published", date="2025-01-31")
        self.assertEqual(self.fresh(self.article).date_published.date().isoformat(), "2025-01-31")
        skipped = self.item(job, self.unpublished)
        self.assertEqual(skipped.action, JobItem.ACTION_ERROR)
        self.assertEqual(skipped.action_label(applied=True), "Skipped")
        self.assertIsNone(self.fresh(self.unpublished).date_published)
        self.assertEqual(job.summary["skipped"], 1)
        self.assertEqual(job.state, Job.STATE_DONE)

    def test_text_cleaned_on_save_isnt_a_change_the_second_time(self):
        self.run_change("text", ids=[self.article.pk], field="rights", text="A & B")
        job = self.run_change("text", ids=[self.article.pk], field="rights", text="A & B")
        self.assertEqual(self.item(job, self.article).action, JobItem.ACTION_UNCHANGED)
        self.run_change("text", ids=[self.article.pk], field="rights", text="")
        self.assertEqual(self.fresh(self.article).rights, "")

    def test_custom_field_set_and_clear(self):
        self.run_change(
            "custom_field", ids=[self.article.pk, self.unpublished.pk],
            custom_field=self.custom_field.pk, custom_field_name="Funding statement", answer="None.",
        )
        self.assertEqual(
            submission_models.FieldAnswer.objects.get(field=self.custom_field, article=self.unpublished).answer, "None.",
        )
        self.run_change(
            "custom_field", ids=[self.article.pk], custom_field=self.custom_field.pk,
            custom_field_name="Funding statement", answer="",
        )
        self.assertFalse(submission_models.FieldAnswer.objects.filter(field=self.custom_field, article=self.article).exists())

    def test_custom_field_answers_are_checked_like_the_import(self):
        check = submission_models.Field.objects.create(journal=self.journal, name="Consent", kind="check", order=2)
        action = bulk.ACTIONS["custom_field"]
        options = action.options(self.journal, {"custom_field_choice": check, "custom_field_value": "yes"})
        self.assertEqual(options["answer"], planner.CHECKED)
        with self.assertRaises(forms.forms.ValidationError) as raised:
            action.options(self.journal, {"custom_field_choice": check, "custom_field_value": "perhaps"})
        self.assertIn("Y or N", str(raised.exception))

    def test_keyword_options_refuse_overlong_keywords(self):
        with self.assertRaises(forms.forms.ValidationError):
            bulk.ACTIONS["keywords"].options(
                self.journal, {"keyword_change": bulk.ADD, "keyword_words": "x" * (planner.KEYWORD_MAX_LENGTH + 1)},
            )

    def test_confirmation_notes(self):
        options = bulk.job_options(
            bulk.ACTIONS["date_published"], self.journal, {"date": "2025-01-31"},
            [self.article.pk, self.unpublished.pk],
        )
        notes = bulk.confirmation_notes(self.journal, options, [self.article.pk, self.unpublished.pk])
        self.assertEqual(notes, ["1 article isn't published, so it will be skipped."])


class RunTests(BulkTestCase):
    def test_records_items_logs_and_applied(self):
        job = self.run_change("section", section=self.reviews.pk, section_name="Reviews")
        self.assertIsNotNone(job.applied)
        self.assertEqual(job.status(), "Done")
        self.assertEqual(job.label, "Batch change")
        self.assertEqual(job.description, "Move to the section Reviews")
        self.assertTrue(
            utils_models.LogEntry.objects.filter(
                object_id=self.article.pk, description__contains="batch change #{}".format(job.pk),
            ).exists()
        )

    def test_an_article_gone_since_is_skipped(self):
        job = self.run_change("section", ids=[self.article.pk, 99999999], section=self.reviews.pk, section_name="Reviews")
        self.assertEqual(job.items.get(key="99999999").problems[0]["message"], bulk.MISSING_PROBLEM)
        self.assertEqual(self.fresh(self.article).section, self.reviews)

    def test_a_deleted_section_fails_the_job_and_changes_nothing(self):
        gone = helpers.create_section(self.journal, name="Gone", plural="Gone")
        gone_pk = gone.pk
        gone.delete()
        job = self.run_change("section", section=gone_pk, section_name="Gone")
        self.assertEqual(job.state, Job.STATE_FAILED)
        self.assertIn("Gone has been deleted", job.message)
        self.assertIsNone(job.applied)
        self.assertEqual(self.fresh(self.article).section, self.section)

    def test_a_failure_part_way_changes_no_article(self):
        real = bulk.SectionAction.change
        calls = []

        def change(action, article, section):
            calls.append(article.pk)
            if len(calls) == 2:
                raise RuntimeError("boom")
            return real(action, article, section)

        with mock.patch.object(bulk.SectionAction, "change", change):
            job = self.run_change("section", section=self.reviews.pk, section_name="Reviews")
        self.assertEqual(job.state, Job.STATE_FAILED)
        self.assertIsNone(job.applied)
        self.assertFalse(job.items.exists())
        self.assertEqual(self.fresh(self.article).section, self.section)

    def test_takes_the_journal_lock(self):
        with mock.patch("plugins.batch.locks.lock_journal") as lock:
            self.run_change("peer_reviewed", ids=[self.article.pk], peer_reviewed=False)
        lock.assert_called_once_with(self.journal.pk)

    def test_a_stale_committed_change_says_so(self):
        with override_settings(BATCH_JOB_BACKEND="cron"):
            options = bulk.job_options(bulk.ACTIONS["peer_reviewed"], self.journal, {"peer_reviewed": False}, [self.article.pk])
            job = jobs.start_bulk(self.journal, self.editor, options)
        Job.objects.filter(pk=job.pk).update(
            state=Job.STATE_RUNNING, started=timezone.now() - timezone.timedelta(days=2), applied=timezone.now(),
        )
        jobs.fail_stale_jobs()
        job.refresh_from_db()
        self.assertEqual(job.state, Job.STATE_DONE)
        self.assertEqual(job.message, jobs.BULK_APPLIED_THEN_FAILED_MESSAGE)


class BulkPageTests(PageTestCase, BulkTestCase):
    def confirm(self, data, filters=""):
        data = dict({"filters": filters, "selection": forms.SELECTION_TICKED}, **data)
        return self.post("batch_bulk_confirm", data)

    def token(self, response):
        match = re.search(r'name="token" value="([0-9a-f]+)"', response.content.decode())
        return match.group(1) if match else None

    def test_index_links_to_batch_changes(self):
        self.assertContains(self.get("batch_index"), reverse("batch_bulk"))

    def test_list_and_filters(self):
        response = self.get("batch_bulk")
        self.assertContains(response, "2 articles</strong>")
        response = self.client.get(reverse("batch_bulk"), {"section": self.reviews.pk}, SERVER_NAME="testserver")
        self.assertContains(response, "1 article</strong>")

    def test_wrong_ids_match_nothing_and_every_article_cant_be_chosen(self):
        response = self.client.get(reverse("batch_bulk"), {"ids": "1, x"}, SERVER_NAME="testserver")
        self.assertContains(response, "0 articles</strong>")
        response = self.confirm(
            {"selection": forms.SELECTION_ALL, "action": "peer_reviewed", "peer_reviewed_choice": "no"},
            filters="ids=1%2C+x",
        )
        self.assertIsNone(self.token(response))
        self.assertTrue(self.fresh(self.article).peer_reviewed)

    def test_missing_choices_are_errors(self):
        response = self.confirm({"action": "section", "article": [self.article.pk]})
        self.assertContains(response, "Choose the section.")
        response = self.confirm({"action": "section", "section_choice": self.reviews.pk})
        self.assertContains(response, "Tick the articles to change")

    def test_other_journals_articles_cant_be_ticked(self):
        response = self.confirm({"action": "peer_reviewed", "peer_reviewed_choice": "no", "article": [self.other_article.pk]})
        self.assertContains(response, "None of those articles can be changed")

    def test_too_many_articles(self):
        with mock.patch.object(bulk, "MAX_ARTICLES", 1):
            response = self.confirm({"selection": forms.SELECTION_ALL, "action": "peer_reviewed", "peer_reviewed_choice": "no"})
        self.assertContains(response, "at most 1 articles")

    def test_confirm_then_start(self):
        response = self.confirm(
            {"selection": forms.SELECTION_ALL, "action": "date_published", "date_published_value": "2025-01-31"},
            filters="q=original",
        )
        self.assertContains(response, "Set the publication date to 2025-01-31: 1 article")
        self.assertFalse(Job.objects.filter(kind=Job.KIND_BULK).exists())
        token = self.token(response)
        response = self.post("batch_bulk_start", {"token": token})
        job = Job.objects.get(kind=Job.KIND_BULK)
        self.assertRedirects(response, reverse("batch_job", kwargs={"job_id": job.pk}), fetch_redirect_response=False)
        self.assertEqual(job.options["ids"], [self.article.pk])
        # A second click goes to the same job rather than starting another.
        response = self.post("batch_bulk_start", {"token": token})
        self.assertRedirects(response, reverse("batch_job", kwargs={"job_id": job.pk}), fetch_redirect_response=False)
        self.assertEqual(Job.objects.filter(kind=Job.KIND_BULK).count(), 1)

        response = self.get("batch_job", job_id=job.pk)
        self.assertContains(response, "Set the publication date to 2025-01-31")
        self.assertContains(response, "Changed (1)")

    def test_an_unknown_token_starts_nothing(self):
        response = self.post("batch_bulk_start", {"token": "nope"})
        self.assertRedirects(response, reverse("batch_bulk"), fetch_redirect_response=False)
        self.assertFalse(Job.objects.filter(kind=Job.KIND_BULK).exists())

    def test_skipped_articles_are_listed(self):
        job = self.run_change("date_published", date="2025-01-31")
        response = self.client.get(
            reverse("batch_job", kwargs={"job_id": job.pk}), {"show": "problems"}, SERVER_NAME="testserver",
        )
        self.assertContains(response, "Skipped (1)")
        self.assertContains(response, "isn&#x27;t published")
