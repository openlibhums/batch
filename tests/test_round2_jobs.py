"""Regression tests for the second review: job storage, the job lifecycle,
the runner's setup, and the job, queue, import and export pages."""

import datetime
import importlib
import os
import sys
from unittest import mock

from django.apps import apps
from django.core.management import call_command
from django.db import transaction
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from plugins.batch import forms, jobs, locks, plugin_settings, records
from plugins.batch.models import ChunkedUpload, Job, JobItem
from plugins.batch.tests.test_batch import BatchTestCase, reload_urls


def ago(**kwargs):
    return timezone.now() - datetime.timedelta(**kwargs)


class JobFilesTestCase(BatchTestCase):
    def upload(self):
        return self.articles_csv(["Janeway ID", "Journal title override"], [str(self.article.pk), "Round two"])


class PurgedFilesTests(JobFilesTestCase):
    def purge(self, job):
        Job.objects.filter(pk=job.pk).update(created=ago(days=60), finished=ago(days=60))
        jobs.purge_old_files()
        job.refresh_from_db()
        return job

    def test_purge_sets_the_field_and_runs_once(self):
        job = self.purge(self.check(self.upload()))
        self.assertTrue(job.files_purged)
        self.assertNotIn("files_purged", job.options)
        self.assertEqual(job.upload_name, "")
        with mock.patch.object(Job, "delete_files") as delete_files:
            jobs.purge_old_files()
        delete_files.assert_not_called()

    def test_jobs_never_purged_are_purged(self):
        # The JSON lookup this replaces skipped jobs without the key at all,
        # which was every job.
        job = self.check(self.upload())
        self.assertFalse(job.files_purged)
        self.assertTrue(self.purge(job).files_purged)

    def test_purged_files_dont_count_against_the_journal(self):
        job = self.check(self.upload())
        self.assertGreater(jobs.journal_files_bytes(self.journal), 0)
        self.purge(job)
        self.assertEqual(jobs.journal_files_bytes(self.journal), 0)

    def test_a_purged_job_cant_be_applied_and_says_why(self):
        job = self.purge(self.check(self.upload()))
        self.assertTrue(job.has_changes)
        self.assertFalse(job.can_apply)
        self.assertTrue(job.upload_expired)

    def test_a_missing_upload_cant_be_applied(self):
        job = self.check(self.upload())
        self.assertTrue(job.can_apply)
        os.remove(job.upload_path)
        self.assertFalse(job.can_apply)
        self.assertTrue(job.upload_expired)

    def test_migration_copies_the_old_flag(self):
        migration = importlib.import_module("plugins.batch.migrations.0005_job_files_purged_journal_lock")
        old = self.check(self.upload())
        Job.objects.filter(pk=old.pk).update(options=dict(old.options, files_purged=True))
        kept = self.check(self.upload())
        migration.copy_flag(apps, None)
        self.assertTrue(Job.objects.get(pk=old.pk).files_purged)
        self.assertFalse(Job.objects.get(pk=kept.pk).files_purged)


class UploadQuotaTests(JobFilesTestCase):
    def test_an_upload_without_a_file_counts_nothing(self):
        ChunkedUpload.objects.create(
            journal=self.journal, created_by=self.editor, filename="a.csv", size=5000, received=5000,
        )
        self.assertEqual(jobs.journal_files_bytes(self.journal), 0)

    def test_an_upload_counts_its_file(self):
        upload = ChunkedUpload.objects.create(
            journal=self.journal, created_by=self.editor, filename="a.csv", size=3, received=3,
        )
        os.makedirs(os.path.dirname(upload.path), exist_ok=True)
        with open(upload.path, "wb") as handle:
            handle.write(b"abc")
        self.assertEqual(jobs.journal_files_bytes(self.journal), 3)


class LifecycleTests(JobFilesTestCase):
    def setUp(self):
        super().setUp()
        quiet = mock.patch.object(Job, "last_heartbeat", return_value=ago(hours=1))
        quiet.start()
        self.addCleanup(quiet.stop)

    def running(self, **fields):
        job = self.check(self.upload())
        fields = dict(state=Job.STATE_RUNNING, started=ago(hours=1), **fields)
        Job.objects.filter(pk=job.pk).update(**fields)
        job.refresh_from_db()
        return job

    def test_stale_apply_that_committed_is_done(self):
        job = self.running(step=Job.STEP_APPLY, applied=ago(minutes=50))
        jobs.fail_stale_jobs()
        job.refresh_from_db()
        self.assertEqual(job.state, Job.STATE_DONE)
        self.assertEqual(job.message, jobs.APPLIED_THEN_FAILED_MESSAGE)
        self.assertIsNone(job.started)

    def test_stale_apply_that_didnt_commit_is_failed(self):
        job = self.running(step=Job.STEP_APPLY, applied=None)
        jobs.fail_stale_jobs()
        job.refresh_from_db()
        self.assertEqual(job.state, Job.STATE_FAILED)
        self.assertEqual(job.message, jobs.STALE_MESSAGE)

    def test_stale_check_is_failed(self):
        job = self.running(step=Job.STEP_CHECK)
        jobs.fail_stale_jobs()
        job.refresh_from_db()
        self.assertEqual(job.state, Job.STATE_FAILED)

    def test_a_failed_move_doesnt_fail_a_job_already_queued(self):
        upload = ChunkedUpload.objects.create(
            journal=self.journal, created_by=self.editor, filename="a.csv", size=3, received=3,
        )
        job = jobs.new_import_job(self.journal, self.editor, "a.csv")
        Job.objects.filter(pk=job.pk).update(state=Job.STATE_QUEUED, queued=timezone.now())
        job.refresh_from_db()
        jobs.queue_upload_job(upload, job)
        job.refresh_from_db()
        self.assertEqual(job.state, Job.STATE_QUEUED)

    def test_a_failed_move_fails_a_preparing_job(self):
        upload = ChunkedUpload.objects.create(
            journal=self.journal, created_by=self.editor, filename="a.csv", size=3, received=3,
        )
        job = jobs.new_import_job(self.journal, self.editor, "a.csv")
        jobs.queue_upload_job(upload, job)
        job.refresh_from_db()
        self.assertEqual(job.state, Job.STATE_FAILED)
        self.assertEqual(job.message, jobs.MISSING_MESSAGE)

    def test_save_plan_refuses_a_run_that_lost_the_job(self):
        job = self.running()
        items = list(JobItem.objects.filter(job=job).values_list("pk", flat=True))
        self.assertTrue(items)
        stale_copy = Job.objects.get(pk=job.pk)
        Job.objects.filter(pk=job.pk).update(started=timezone.now())
        plan = mock.Mock(items=[], file_problems=[], has_problems=False)
        with self.assertRaises(jobs.Superseded):
            jobs.save_plan(stale_copy, plan, mock.Mock(sheets={}))
        self.assertEqual(list(JobItem.objects.filter(job=job).values_list("pk", flat=True)), items)

    def test_save_plan_replaces_items_for_the_owner(self):
        job = self.running()
        plan = mock.Mock(items=[], file_problems=[], has_problems=False)
        plan.summary.return_value = {"articles": 0}
        plan.fingerprint.return_value = "abc"
        jobs.save_plan(job, plan, mock.Mock(sheets={}))
        self.assertFalse(JobItem.objects.filter(job=job).exists())
        self.assertEqual(job.plan_hash, "abc")

    def test_preparing_jobs_can_be_cancelled(self):
        job = jobs.new_import_job(self.journal, self.editor, "a.csv")
        self.assertTrue(jobs.cancel_queued(job.pk))
        job.refresh_from_db()
        self.assertEqual(job.state, Job.STATE_FAILED)

    def test_running_jobs_cant_be_cancelled(self):
        job = self.running()
        self.assertFalse(jobs.cancel_queued(job.pk))


class JournalLockTests(BatchTestCase):
    def test_lock_needs_a_transaction(self):
        with mock.patch.object(locks.connection, "in_atomic_block", False):
            with self.assertRaises(RuntimeError):
                locks.lock_journal(self.journal.pk)

    def test_lock_can_be_taken_twice_in_one_transaction(self):
        with transaction.atomic():
            locks.lock_journal(self.journal.pk)
            locks.lock_journal(self.journal.pk)

    def test_fallback_uses_a_row_of_its_own(self):
        from plugins.batch.models import JournalLock

        with mock.patch.object(locks.connection, "vendor", "sqlite"):
            with transaction.atomic():
                locks.lock_journal(self.journal.pk)
                locks.lock_journal(self.journal.pk)
        self.assertEqual(JournalLock.objects.filter(journal=self.journal).count(), 1)


class RunnerSetupTests(BatchTestCase):
    def test_cron_line_uses_this_python_and_a_log(self):
        command = plugin_settings.cron_command()
        self.assertTrue(command.startswith(sys.executable + " "))
        self.assertIn("manage.py batch_run_jobs", command)
        self.assertTrue(command.endswith(">> {} 2>&1".format(os.path.join(self.files_root, "cron.log"))))

    @override_settings(BATCH_JOB_BACKEND="rq")
    def test_cron_command_doesnt_run_jobs_under_rq(self):
        with mock.patch.object(jobs, "run_queue") as run_queue, \
                mock.patch.object(jobs, "housekeeping") as housekeeping:
            call_command("batch_run_jobs")
        run_queue.assert_not_called()
        housekeeping.assert_called_once()

    @override_settings(BATCH_JOB_BACKEND="cron")
    def test_cron_command_runs_jobs_under_cron(self):
        with mock.patch.object(jobs, "run_queue", return_value=0) as run_queue:
            call_command("batch_run_jobs")
        run_queue.assert_called_once()

    def test_worker_keeps_house_in_another_process(self):
        from plugins.batch.management.commands import batch_worker

        with mock.patch("subprocess.Popen") as popen, mock.patch("threading.Thread") as thread:
            batch_worker.Command().start_housekeeping()
        thread.assert_not_called()
        arguments = popen.call_args[0][0]
        self.assertEqual(arguments[0], sys.executable)
        self.assertIn("batch_housekeeping", arguments)

    def test_housekeeping_command_runs_once(self):
        with mock.patch.object(jobs, "housekeeping") as housekeeping:
            call_command("batch_housekeeping")
        housekeeping.assert_called_once_with(force=True)


class ServerFilesTests(BatchTestCase):
    def setUp(self):
        super().setUp()
        self.root = os.path.join(self.files_root, "server")
        self.folder_override = override_settings(BATCH_SERVER_FOLDER=self.root)
        self.folder_override.enable()

    def tearDown(self):
        self.folder_override.disable()
        super().tearDown()

    def touch(self, *parts):
        path = os.path.join(self.root, *parts)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as handle:
            handle.write("x")

    def test_walk_stops_a_few_folders_down(self):
        self.touch("top.csv")
        self.touch("a", "b", "c.csv")
        self.touch("a", "b", "c", "d", "deep.csv")
        found = forms.server_files()
        self.assertIn("top.csv", found)
        self.assertIn(os.path.join("a", "b", "c.csv"), found)
        self.assertNotIn(os.path.join("a", "b", "c", "d", "deep.csv"), found)

    def test_walk_stops_after_enough_entries(self):
        for number in range(5):
            self.touch("f{}.csv".format(number))
        with mock.patch.object(forms, "SERVER_FILES_SCAN", 3):
            self.assertEqual(len(forms.server_files()), 3)


class PageTestCase(JobFilesTestCase):
    def setUp(self):
        super().setUp()
        from utils import models as utils_models

        plugin_settings.install()
        utils_models.Plugin.objects.filter(name="batch").update(enabled=True)
        reload_urls()
        self.client.force_login(self.editor)

    def get(self, name, **kwargs):
        return self.client.get(reverse(name, kwargs=kwargs), SERVER_NAME="testserver", **self.headers)

    def post(self, name, data=None, **kwargs):
        return self.client.post(reverse(name, kwargs=kwargs), data or {}, SERVER_NAME="testserver")

    headers = {}


class PageTests(PageTestCase):
    def test_status_of_a_discarded_job_stops_polling(self):
        job = self.check(self.upload())
        job_id = job.pk
        job.delete()
        response = self.client.get(
            reverse("batch_job_status", kwargs={"job_id": job_id}),
            SERVER_NAME="testserver", HTTP_HX_REQUEST="true",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["HX-Redirect"], reverse("batch_index"))

    def test_discard_deletes_the_upload_record(self):
        job = self.check(self.upload())
        ChunkedUpload.objects.create(
            journal=self.journal, created_by=self.editor, filename="a.csv", size=3, received=3, job=job,
        )
        self.post("batch_job_discard", job_id=job.pk)
        self.assertFalse(Job.objects.filter(pk=job.pk).exists())
        self.assertFalse(ChunkedUpload.objects.exists())

    def test_expired_upload_is_explained(self):
        job = self.check(self.upload())
        os.remove(job.upload_path)
        response = self.get("batch_job", job_id=job.pk)
        self.assertContains(response, "The uploaded file has been deleted")
        self.assertNotContains(response, reverse("batch_job_apply", kwargs={"job_id": job.pk}))

    def test_running_job_page_refreshes_without_script(self):
        job = self.check(self.upload())
        Job.objects.filter(pk=job.pk).update(state=Job.STATE_RUNNING, started=timezone.now())
        response = self.get("batch_job", job_id=job.pk)
        self.assertContains(response, "<noscript>")
        self.assertContains(response, 'http-equiv="refresh"')

    def test_resumed_upload_takes_the_forms_options(self):
        upload = ChunkedUpload.objects.create(
            journal=self.journal, created_by=self.editor, filename="people.csv", size=10,
            options={"import_type": records.REVIEWERS},
        )
        response = self.post("batch_upload_start", {
            "filename": "people.csv", "size": 10, "resume": str(upload.pk),
            "import_type": records.REVIEWERS, "send_reset": "1",
        })
        self.assertEqual(response.status_code, 200, response.content)
        upload.refresh_from_db()
        self.assertTrue(upload.options.get("send_reset"))

    def test_export_errors_are_tied_to_their_fields(self):
        from plugins.batch import exporter

        response = self.client.post(
            reverse("batch_export"), {"scope": exporter.SCOPE_IDS, "ids": "", "format": "xlsx"},
            SERVER_NAME="testserver",
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="id_ids_error"')
        self.assertContains(response, 'aria-describedby="id_ids_help id_ids_error"')
        self.assertContains(response, 'aria-invalid="true"')

    def test_import_page_names_xml_when_the_server_folder_is_empty(self):
        self.editor.is_superuser = True
        self.editor.save()
        with override_settings(BATCH_SERVER_FOLDER=os.path.join(self.files_root, "empty")):
            response = self.get("batch_import")
        self.assertContains(response, "No .xlsx, .csv, .zip or .xml files there yet.")

    @override_settings(BATCH_MAX_FILES_GB=1e-9)
    def test_server_import_checks_space(self):
        root = os.path.join(self.files_root, "server")
        os.makedirs(root)
        with open(os.path.join(root, "big.csv"), "w") as handle:
            handle.write("Janeway ID\n{}\n".format(self.article.pk))
        self.editor.is_superuser = True
        self.editor.save()
        with override_settings(BATCH_SERVER_FOLDER=root):
            response = self.post("batch_import_server", {"path": "big.csv"})
        self.assertFalse(Job.objects.exists())
        self.assertEqual(response.status_code, 200)


class QueuePageTests(PageTestCase):
    def setUp(self):
        super().setUp()
        self.editor.is_staff = True
        self.editor.is_superuser = True
        self.editor.save()

    def test_preparing_jobs_are_labelled_counted_and_cancellable(self):
        job = jobs.new_import_job(self.journal, self.editor, "a.csv")
        response = self.get("batch_queue")
        self.assertContains(response, "Preparing")
        self.assertContains(response, "being prepared")
        self.assertContains(response, reverse("batch_queue_cancel", kwargs={"job_id": job.pk}))
