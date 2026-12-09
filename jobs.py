"""Running batch jobs in the background.

The Job row is the source of truth. Whatever runs a job (the cron command,
the RQ worker, or the request itself in inline mode) calls run_job(), which
claims the job so it only ever runs once, does the step and records the
result on the row.
"""

import datetime
import os
import shutil
import traceback

from django.conf import settings
from django.db import transaction
from django.db.models import Case, Q, Value, When
from django.utils import timezone, translation

from utils.logger import get_logger

from plugins.batch import conf, exporter, planner, records, spreadsheets
from plugins.batch import layout
from plugins.batch.models import ChunkedUpload, Job, JobItem

logger = get_logger(__name__)

FAILED_MESSAGE = (
    "Something went wrong while {}, and nothing was changed. The details have "
    "been recorded for your Janeway administrator."
)
STALE_MESSAGE = (
    "This job stopped without finishing: the job runner was restarted or the "
    "job took too long. Nothing was changed. You can try again."
)
APPLIED_THEN_FAILED_MESSAGE = (
    "Your changes were applied, but something went wrong afterwards, so the "
    "download with Janeway IDs may be missing. Export the articles to get "
    "their IDs. The details have been recorded for your Janeway administrator."
)
BULK_APPLIED_THEN_FAILED_MESSAGE = (
    "The change was made, but something went wrong afterwards, so the list "
    "of what changed may be incomplete. The details have been recorded for "
    "your Janeway administrator."
)
QUEUE_DOWN_MESSAGE = (
    "The job couldn't be started because the job queue isn't available. "
    "Nothing was changed. Please try again later, or tell your Janeway "
    "administrator."
)


# Creating jobs


def clean_filename(name, limit=200):
    """A user's file name, safe to show and store: no folders, no control
    characters, and not too long (keeping the extension)."""
    import unicodedata

    name = os.path.basename(str(name or "").replace("\\", "/"))
    name = "".join(ch for ch in name if unicodedata.category(ch)[0] != "C").strip()
    stem, extension = os.path.splitext(name)
    if len(name) > limit:
        name = stem[: limit - len(extension)] + extension
    return name or "upload"


def derived_name(job, suffix):
    """A name for a file made from the upload, e.g. "<name>-problems.xlsx".
    The stem is cut short so the name stays under the filesystem's 255-byte
    limit even for non-Latin names."""
    stem = os.path.splitext(job.original_filename)[0] or "upload"
    while len((stem + suffix).encode("utf-8")) > 200:
        stem = stem[:-1]
    return (stem or "upload") + suffix


def new_import_job(journal, user, filename, options=None):
    job = Job.objects.create(
        journal=journal,
        created_by=user,
        kind=Job.KIND_IMPORT,
        step=Job.STEP_CHECK,
        state=Job.STATE_PREPARING,
        original_filename=clean_filename(filename),
        options=dict(options or {}),
    )
    job.ensure_directory()
    job.upload_name = "upload" + os.path.splitext(filename)[1].lower()
    job.save(update_fields=["upload_name"])
    return job


def start_import(journal, user, uploaded_file, options=None):
    job = new_import_job(journal, user, uploaded_file.name, options)
    partial = job.upload_path + ".part"
    with open(partial, "wb") as f:
        for chunk in uploaded_file.chunks():
            f.write(chunk)
    os.replace(partial, job.upload_path)
    enqueue(job)
    return job


def start_server_import(journal, user, path, options=None):
    """An import of a file already on the server (for superusers). The job
    copies it when it runs, so the request returns at once however big it
    is; the original is never changed or removed."""
    job = new_import_job(journal, user, os.path.basename(path), options)
    job.options = dict(job.options or {}, server_path=path)
    job.save(update_fields=["options"])
    enqueue(job)
    return job


SERVER_FILE_MISSING_MESSAGE = (
    "The file is no longer in the server folder, so it couldn't be checked. "
    "Nothing was changed. Put it back and start the import again."
)


def copy_server_file(job):
    """Copy a server import's file into the job, once. Copied rather than
    linked, so changing the original later can't change what was checked."""
    source = (job.options or {}).get("server_path")
    if not source or (job.upload_path and os.path.exists(job.upload_path)):
        return
    if not os.path.isfile(source):
        raise ServerFileMissing()
    # Checked again now: the folder may have changed since the request (a
    # directory swapped for a link out of it, say).
    root = os.path.realpath(conf.server_folder())
    if os.path.realpath(source) != source or os.path.commonpath([root, source]) != root:
        raise ServerFileMissing()
    report = progress_reporter(job, "Copying the file from the server folder")
    total = os.path.getsize(source)
    partial = job.upload_path + ".part"
    done = 0
    with open(source, "rb") as src, open(partial, "wb") as dst:
        while True:
            block = src.read(8 * 1024 * 1024)
            if not block:
                break
            dst.write(block)
            done += len(block)
            report(done, total)
    os.replace(partial, job.upload_path)


class ServerFileMissing(Exception):
    pass


def job_for_upload(upload):
    """Create the import job for a finished chunked upload and link them.
    Call inside a transaction that holds the upload's row lock, so a second
    "finish" waits and then finds the job instead of making another."""
    job = new_import_job(upload.journal, upload.created_by, upload.filename, upload.options)
    upload.job = job
    upload.save(update_fields=["job"])
    return job


def queue_upload_job(upload, job):
    """After job_for_upload's transaction commits: move the file into the
    job and queue it. Moving only after the commit means a rolled-back job
    can never have taken the file with it."""
    try:
        # Moved under another name first: across filesystems a move is a
        # copy, and a half-copied file must never be at upload_path.
        partial = job.upload_path + ".part"
        shutil.move(upload.path, partial)
        os.replace(partial, job.upload_path)
    except OSError:
        if os.path.exists(job.upload_path):
            # Another run (overlapping housekeeping, say) moved it first.
            # Queuing is a conditional update, so this is safe either way.
            enqueue(job)
            return
        logger.exception("Couldn't move chunked upload %s into job %s", upload.pk, job.pk)
        # Only while still being prepared: never fail a job another run has
        # already queued or started.
        Job.objects.filter(pk=job.pk, state=Job.STATE_PREPARING).update(
            state=Job.STATE_FAILED, finished=timezone.now(), message=MISSING_MESSAGE,
        )
        return
    enqueue(job)


def start_export(journal, user, options):
    job = Job.objects.create(
        journal=journal,
        created_by=user,
        kind=Job.KIND_EXPORT,
        step=Job.STEP_EXPORT,
        state=Job.STATE_PREPARING,
        options=options,
    )
    enqueue(job)
    return job


def start_bulk(journal, user, options):
    """Queue a batch change: options as bulk.job_options() makes them."""
    job = Job.objects.create(
        journal=journal,
        created_by=user,
        kind=Job.KIND_BULK,
        step=Job.STEP_BULK,
        state=Job.STATE_PREPARING,
        options=options,
    )
    enqueue(job)
    return job


def start_apply(job):
    """Queue the apply step. Returns False if the job can't be applied now,
    for example because a second click got here first: the state change is
    a single conditional update, so only one request can win."""
    applyable = (
        Q(step=Job.STEP_CHECK, state=Job.STATE_DONE)
        | Q(step=Job.STEP_APPLY, state=Job.STATE_FAILED, applied__isnull=True)
    )
    now = timezone.now()
    moved = Job.objects.filter(applyable, pk=job.pk).update(
        step=Job.STEP_APPLY, state=Job.STATE_QUEUED, message="", error_detail="",
        queued=now, started=None, finished=None,
    )
    if not moved:
        return False
    job.refresh_from_db()
    # The page would otherwise show the check's last progress ("197 of 197")
    # while the apply waits for a runner.
    job.set_progress(0, 0, "Waiting")
    dispatch(job)
    return True


# Queuing


def enqueue(job):
    """Queue a new job once everything it needs is in place. Only a job
    still being prepared moves, in one conditional update, so a job that is
    already queued or running is never queued a second time."""
    moved = Job.objects.filter(pk=job.pk, state=Job.STATE_PREPARING).update(
        state=Job.STATE_QUEUED, queued=timezone.now(), started=None, finished=None,
    )
    job.refresh_from_db()
    if not moved:
        logger.warning("Batch job %s was not waiting to be queued", job.pk)
        return
    dispatch(job)


def dispatch(job):
    backend = conf.backend()
    if backend == conf.BACKEND_INLINE:
        run_job(job.pk)
        job.refresh_from_db()
    elif backend == conf.BACKEND_RQ:
        transaction.on_commit(lambda: _enqueue_rq(job.pk))
    # With cron, the next run of batch_run_jobs picks the job up.


def rq_queue():
    import redis
    import rq

    connection = redis.Redis.from_url(conf.redis_url())
    return rq.Queue(conf.rq_queue_name(), connection=connection)


def rq_job_id(job_id):
    return "batch-job-{}".format(job_id)


def _enqueue_rq(job_id, requeue=False):
    """Queue a job in RQ. Each batch job has one RQ id, so a re-queue can see
    whether it's still waiting there. If Redis can't be reached, a new job is
    failed with a message saying so; a re-queue is left to try again."""
    try:
        queue = rq_queue()
        if requeue:
            from rq.job import Job as RQJob

            try:
                waiting = RQJob.fetch(rq_job_id(job_id), connection=queue.connection).get_status()
            except Exception:
                waiting = None
            if waiting in ("queued", "started", "deferred", "scheduled"):
                return
            logger.warning("Re-queuing batch job %s, which RQ no longer has", job_id)
        queue.enqueue(
            "plugins.batch.jobs.run_job",
            job_id,
            job_id=rq_job_id(job_id),
            job_timeout=int(conf.max_run_hours() * 60 * 60),
            result_ttl=0,
            failure_ttl=7 * 24 * 60 * 60,
        )
    except Exception:
        if requeue:
            logger.exception("Couldn't re-queue batch job %s; will try again", job_id)
            return
        logger.exception("Couldn't queue batch job %s", job_id)
        Job.objects.filter(pk=job_id, state=Job.STATE_QUEUED).update(
            state=Job.STATE_FAILED,
            finished=timezone.now(),
            message=QUEUE_DOWN_MESSAGE,
            error_detail=traceback.format_exc()[-4000:],
        )


# Running


def claim(job_id):
    """Mark a queued job as running. Returns the job, or None if something
    else already claimed it."""
    now = timezone.now()
    claimed = Job.objects.filter(pk=job_id, state=Job.STATE_QUEUED).update(
        state=Job.STATE_RUNNING, started=now,
    )
    if not claimed:
        return None
    job = Job.objects.get(pk=job_id)
    job.set_progress(0, 0, "Starting")
    return job


def claim_next():
    """Claim the oldest queued job, for the cron runner. Returns None when
    the queue is empty or BATCH_MAX_RUNNING jobs are already running, so
    overlapping cron runs don't pile up."""
    from django.db import connection

    with transaction.atomic():
        if connection.vendor == "postgresql":
            # Runners take turns between counting and claiming, so two can't
            # both see room for one more. Released when this commits.
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(%s)", [RUNNER_LOCK_ID])
        if Job.objects.filter(state=Job.STATE_RUNNING).count() >= conf.max_running():
            return None
        queued = Job.objects.filter(state=Job.STATE_QUEUED).order_by("queued", "pk")
        # skip_locked lets overlapping runners pass each other, where the
        # database has it. claim()'s conditional update is what guarantees
        # a job runs once, so without it we just don't lock.
        if connection.features.has_select_for_update_skip_locked:
            queued = queued.select_for_update(skip_locked=True)
        job = queued.first()
        if job is None:
            return None
        return claim(job.pk)


RUNNER_LOCK_ID = 727274  # Any constant; names the advisory lock above.


def run_job(job_id):
    """Run a job's current step. Safe to call more than once. The RQ worker
    calls this; it also does the housekeeping cron would otherwise do."""
    job = claim(job_id)
    if job is not None:
        run_claimed(job)
    if conf.backend() == conf.BACKEND_RQ:
        housekeeping()


class Heartbeat:
    """Touches the job's progress file every HEARTBEAT_SECONDS while the job
    runs, so a job that is alive but waiting (on a database lock, or one very
    large file) isn't mistaken for one whose runner died."""

    HEARTBEAT_SECONDS = 30

    def __init__(self, job):
        import threading

        self.path = job.progress_path
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.beat, daemon=True)

    def beat(self):
        while not self.stop.wait(self.HEARTBEAT_SECONDS):
            try:
                os.utime(self.path)
            except OSError:
                pass

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        self.thread.join(timeout=5)


RESULT_FIELDS = [
    "state", "step", "finished", "message", "error_detail", "summary",
    "file_problems", "plan_hash", "options", "result_name",
]
# Not "applied": mark_applied() writes that column itself, inside the apply
# transaction, and a run holding an older copy of the job mustn't undo it.


class Superseded(Exception):
    """This run no longer owns its job: it was failed as stuck, claimed by
    another run, or discarded while it ran."""


def save_result(job):
    """Save what a run produced. Never re-creates a job that was deleted
    while it ran (a full save() would INSERT it again), and never overwrites
    a later run of the same job (each claim sets started afresh)."""
    saved = Job.objects.filter(pk=job.pk, started=job.started).update(
        **{name: getattr(job, name) for name in RESULT_FIELDS}
    )
    if not saved:
        logger.warning("Batch job %s was deleted or run again while this run went on", job.pk)


def run_claimed(job):
    steps = {
        Job.STEP_CHECK: (check, "checking your file"),
        Job.STEP_APPLY: (apply, "applying your changes"),
        Job.STEP_EXPORT: (export, "exporting"),
        Job.STEP_BULK: (bulk_change, "making the change"),
    }
    function, doing = steps[job.step]
    try:
        with Heartbeat(job), translation.override(settings.LANGUAGE_CODE):
            function(job)
    except Superseded:
        # Nothing was committed, and the job's state is someone else's now.
        logger.warning("Batch job %s: this run was superseded; its changes were rolled back", job.pk)
        return
    except UploadMissing:
        logger.error("Batch job %s: upload file %s is missing", job.pk, job.upload_path)
        job.state = Job.STATE_FAILED
        job.message = MISSING_MESSAGE
    except ServerFileMissing:
        logger.error("Batch job %s: server file %s is missing", job.pk, job.options.get("server_path"))
        job.state = Job.STATE_FAILED
        job.message = SERVER_FILE_MISSING_MESSAGE
    except Exception:
        logger.exception("Batch job %s failed", job.pk)
        job.error_detail = traceback.format_exc()[-8000:]
        if job.applied:
            # It failed after the changes were committed.
            job.state = Job.STATE_DONE
            job.message = BULK_APPLIED_THEN_FAILED_MESSAGE if job.is_bulk else APPLIED_THEN_FAILED_MESSAGE
        else:
            job.state = Job.STATE_FAILED
            job.message = FAILED_MESSAGE.format(doing)
    else:
        if job.state == Job.STATE_RUNNING:
            job.state = Job.STATE_DONE
    if not job.finished or job.state == Job.STATE_FAILED:
        job.finished = timezone.now()
    save_result(job)


def progress_reporter(job, label):
    """A callback for long steps. A step with several phases passes each
    phase's own label, so the page says what is happening now."""

    def report(done, total, phase=None):
        job.set_progress(done, total, phase or label)

    return report


# Steps


class UploadMissing(Exception):
    pass


MISSING_MESSAGE = (
    "The file you uploaded is no longer on the server, so this job can't "
    "carry on. Nothing was changed. Please upload the file again."
)


def read_workbook(job):
    if not job.upload_path or not os.path.exists(job.upload_path):
        raise UploadMissing()
    if job.import_type == records.JATS:
        from plugins.batch import jats

        return jats.read_upload(job.upload_path, job.original_filename, job.journal, job.options)
    workbook = spreadsheets.read_upload(job.upload_path, job.original_filename)
    if job.records_kind is None:
        layout.convert(workbook)
    return workbook


def check(job):
    copy_server_file(job)
    workbook = read_workbook(job)
    kind = job.records_kind
    if kind is not None:
        try:
            plan = records.build_plan(
                kind, job.journal, workbook, job.created_by, job.options,
                progress=progress_reporter(job, "Checking rows"),
            )
            save_plan(job, plan, workbook)
        finally:
            workbook.close()
        return
    try:
        plan = planner.build_plan(
            job.journal, workbook, job.created_by,
            progress=progress_reporter(job, "Checking articles"),
        )
        save_plan(job, plan, workbook)
    finally:
        workbook.close()


def save_plan(job, plan, workbook):
    """Replace the job's items with the plan's, all at once, and only if
    this run still owns the job: a run failed as stuck that wakes up later
    mustn't overwrite what a newer run recorded."""
    with transaction.atomic():
        owned = Job.objects.select_for_update().filter(
            pk=job.pk, state=Job.STATE_RUNNING, started=job.started,
        ).exists()
        if not owned:
            raise Superseded()
        replace_items(job, plan)
    job.summary = plan.summary()
    job.file_problems = plan.file_problems
    job.plan_hash = plan.fingerprint()
    job.options = dict(job.options, problems_file="")
    if plan.has_problems and workbook.sheets:
        job.options["problems_file"] = write_problems_file(job, plan, workbook)


def replace_items(job, plan):
    job.items.all().delete()
    JobItem.objects.bulk_create(
        [
            JobItem(
                job=job,
                sequence=item.sequence,
                key=str(item.key)[:100],
                article=item.article,
                title=item.title[:2000],
                action=item.action,
                rows=item.rows,
                changes=[change.as_dict() for change in item.changes],
                problems=item.problems,
                warnings=item.warnings,
            )
            for item in plan.items
        ],
        batch_size=500,
    )


def write_problems_file(job, plan, workbook):
    """A copy of the user's sheet with each problem marked on its cell.
    The sheet as uploaded, not as layout.convert rewrote it."""
    marks = {}
    for entry in plan.file_problems + [p for item in plan.items for p in item.problems]:
        if entry.get("sheet") and entry.get("row"):
            cells = marks.setdefault((entry["sheet"], entry["row"]), {})
            column = entry.get("column") or ""
            cells[column] = (cells.get(column, "") + " " + entry["message"]).strip()

    sheets = {}
    for name, sheet in (workbook.original_sheets or workbook.sheets).items():
        headers = [header for header in sheet.headers if header]
        several = workbook.has_several_sheets
        rows = problem_rows(sheet.rows, headers, several)
        if several:
            headers = list(spreadsheets.SOURCE_HEADERS) + headers
        sheets[name] = (headers, rows)

    if workbook.format == spreadsheets.XLSX:
        name = derived_name(job, "-problems.xlsx")
        spreadsheets.write_xlsx(job.path(name), sheets, problems=marks)
        return name

    sheet_name, (headers, rows) = next(iter(sheets.items()))
    name = derived_name(job, "-problems.csv")
    sheet_marks = {row: cells for (s, row), cells in marks.items() if s == sheet_name}
    spreadsheets.write_csv(job.path(name), headers, rows, sheet_marks)
    return name


def problem_rows(sheet_rows, headers, several):
    """The rows of a problems sheet, each on its own row number. Rows
    between them are empty lists, which cost next to nothing to write: a
    value left at row 900,000 would otherwise mean 900,000 full rows."""
    rows_by_number = {row.number: row for row in sheet_rows}
    last = max(rows_by_number) if rows_by_number else 1
    for number in range(2, last + 1):
        row = rows_by_number.get(number)
        if row is None:
            yield []
            continue
        cells = [row.get(header) for header in headers]
        if several:
            # One sheet for all the files: say where each row came from.
            cells = [row.source, row.source_row] + cells
        yield cells


def apply(job):
    workbook = read_workbook(job)
    try:
        if job.records_kind is not None:
            return apply_records(job, workbook)
        return apply_workbook(job, workbook)
    finally:
        workbook.close()


def owner_check(job, applied_at):
    """Records the job as applied, inside the apply transaction, if this run
    still owns it: so "applied" is recorded if and only if the changes are,
    and the job can never be reported as "nothing was changed". A run that
    no longer owns the job (failed as stuck, perhaps applied again by
    another run, or discarded meanwhile) raises Superseded and rolls back,
    or its changes would be made twice."""

    def mark_applied():
        owned = Job.objects.filter(
            pk=job.pk, state=Job.STATE_RUNNING, started=job.started,
        ).update(applied=applied_at)
        if not owned:
            raise Superseded()
        job.applied = applied_at

    return mark_applied


def committed_applied(job):
    """When the job's changes were committed, or None if they weren't."""
    return Job.objects.filter(pk=job.pk).values_list("applied", flat=True).first()


def apply_records(job, workbook):
    kind = job.records_kind
    try:
        plan = records.apply(
            kind, job.journal, workbook, job.created_by, job.plan_hash, job.options,
            progress=progress_reporter(job, "Applying changes"),
            before_commit=owner_check(job, timezone.now()),
        )
    except records.PlanChanged as changed:
        save_plan(job, changed.plan, workbook)
        job.step = Job.STEP_CHECK
        job.message = (
            "Janeway changed after your file was checked, so nothing was "
            "changed. The preview below is up to date: review it and apply again."
        )
        return
    except records.ProblemsFound as found:
        save_plan(job, found.plan, workbook)
        job.step = Job.STEP_CHECK
        job.message = "Your file now has problems, so nothing was changed. Fix them and upload the file again."
        return
    except Exception:
        # Usually rolled back with everything else, but something run after
        # the commit (sending password emails, cleaning up) can fail too:
        # the database says which.
        job.applied = committed_applied(job)
        raise
    job.summary = dict(plan.summary(), applied=len([item for item in plan.items if item.ops]))
    job.state = Job.STATE_DONE
    job.finished = timezone.now()


def apply_workbook(job, workbook):
    from plugins.batch import applier

    try:
        plan, touched, to_index = applier.apply(
            job.journal, workbook, job.created_by, job.plan_hash,
            progress=progress_reporter(job, "Applying changes"),
            before_commit=owner_check(job, timezone.now()),
        )
    except applier.PlanChanged as changed:
        save_plan(job, changed.plan, workbook)
        job.step = Job.STEP_CHECK
        job.message = (
            "Some of these articles were edited in Janeway after your file was "
            "checked, so nothing was changed. The preview below is up to date: "
            "review it and apply again."
        )
        return
    except applier.ProblemsFound as found:
        save_plan(job, found.plan, workbook)
        job.step = Job.STEP_CHECK
        job.message = (
            "Your file now has problems, because some articles were edited in "
            "Janeway after it was checked. Nothing was changed. Fix the problems "
            "below and upload the file again."
        )
        return
    except Exception:
        job.applied = committed_applied(job)
        raise

    # Link the new articles to their items, so the result page can show them.
    for item in job.items.all():
        article = touched.get(item.key) or touched.get(_int_or_none(item.key))
        if article is not None and item.article_id != article.pk:
            item.article = article
            item.save(update_fields=["article"])
    job.summary = dict(plan.summary(), applied=len(touched))
    if touched:
        job.result_name = write_result_file(
            job, list(touched.values()), workbook.format,
            progress=progress_reporter(job, "Preparing the file with Janeway IDs"),
        )

    # Show the result now. Indexing galley text for search comes after: it
    # can take a long time for big PDFs, and a failure there isn't a failure
    # of the import.
    job.state = Job.STATE_DONE
    job.finished = timezone.now()
    save_result(job)
    try:
        applier.index_full_text(to_index)
    except Exception:
        # Search indexing isn't part of the import; never let it change
        # what the job reports.
        logger.exception("Batch job %s: indexing galley text failed", job.pk)


def bulk_change(job):
    """Make a batch change, in one transaction, holding the journal's batch
    lock so it never interleaves with an import's apply."""
    from plugins.batch import bulk
    from plugins.batch.locks import lock_journal

    applied_at = timezone.now()
    mark_applied = owner_check(job, applied_at)

    def record(items, summary):
        # Saved with the changes, so the list is there if and only if they are.
        job.items.all().delete()
        JobItem.objects.bulk_create(
            [
                JobItem(
                    job=job,
                    sequence=sequence,
                    key=item["key"][:100],
                    article=item["article"],
                    title=(item["title"] or "")[:2000],
                    action=item["action"],
                    changes=item["changes"],
                    problems=item["problems"],
                )
                for sequence, item in enumerate(items, start=1)
            ],
            batch_size=500,
        )
        mark_applied()

    try:
        _items, summary = bulk.run(
            job,
            progress=progress_reporter(job, "Changing articles"),
            before_start=lambda: lock_journal(job.journal_id),
            before_commit=record,
        )
    except bulk.ActionUnavailable as unavailable:
        job.state = Job.STATE_FAILED
        job.message = str(unavailable)
        return
    except Exception:
        job.applied = committed_applied(job)
        raise
    job.summary = summary
    job.state = Job.STATE_DONE
    job.finished = timezone.now()


def _int_or_none(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def write_result_file(job, articles, file_format, progress=None):
    """An export of the imported articles, with their Janeway IDs."""
    from submission import models as submission_models

    queryset = submission_models.Article.objects.filter(
        pk__in=[article.pk for article in articles],
    ).order_by("pk")
    path = exporter.export(
        job.journal, queryset, job.path(derived_name(job, "-with-ids")),
        file_format, include_files=False, progress=progress,
    )
    return os.path.basename(path)


def export(job):
    options = job.options
    articles = exporter.select_articles(job.journal, options)
    job.ensure_directory()
    path = exporter.export(
        job.journal,
        articles,
        job.path(exporter.export_filename(job.journal)),
        options.get("format", spreadsheets.XLSX),
        bool(options.get("files")),
        progress=progress_reporter(job, "Exporting articles"),
    )
    job.result_name = os.path.basename(path)
    job.summary = {"articles": articles.count()}


# The queue, for administrators


def run_queue(max_seconds=50):
    """Run queued jobs until the queue is empty or max_seconds have passed,
    and return how many ran. A job that has started is always finished.
    Used by the cron command, and by the queue page's button when DEBUG is
    on and there is no cron."""
    import time

    from django.db import close_old_connections, connection

    record_runner_run()
    housekeeping(force=True)
    deadline = time.monotonic() + max_seconds
    ran = 0
    while time.monotonic() < deadline:
        if not connection.in_atomic_block:
            close_old_connections()
        job = claim_next()
        if job is None:
            break
        run_claimed(job)
        ran += 1
    return ran



def runner_heartbeat_path():
    return os.path.join(conf.jobs_root(), "runner-heartbeat")


def record_runner_run():
    """Note that a runner is alive. The cron command calls this on every
    run, so the queue page can tell whether cron is running at all."""
    os.makedirs(conf.jobs_root(), exist_ok=True)
    with open(runner_heartbeat_path(), "w") as f:
        f.write(timezone.now().isoformat())


def last_runner_run():
    try:
        mtime = os.path.getmtime(runner_heartbeat_path())
    except OSError:
        return None
    return datetime.datetime.fromtimestamp(mtime, tz=datetime.timezone.utc)


def rq_status():
    """Queue length and worker count from Redis, or an error message."""
    try:
        import rq

        queue = rq_queue()
        return {
            "queued": queue.count,
            "workers": rq.Worker.count(queue=queue),
            "error": "",
        }
    except Exception as error:
        return {"queued": None, "workers": None, "error": str(error)[:300]}


CANCELLED_MESSAGE = (
    "This job was cancelled by an administrator before it started. Nothing "
    "was changed."
)


def cancel_queued(job_id):
    """Cancel a job that hasn't started: waiting, or still being prepared.
    Returns whether it was cancelled."""
    return bool(Job.objects.filter(pk=job_id, state__in=(Job.STATE_QUEUED, Job.STATE_PREPARING)).update(
        state=Job.STATE_FAILED,
        finished=timezone.now(),
        message=CANCELLED_MESSAGE,
    ))


# Housekeeping


def fail_stale_jobs(journal=None):
    """Mark running jobs that stopped reporting progress as failed."""
    cutoff = timezone.now() - datetime.timedelta(minutes=conf.stale_minutes())
    running = Job.objects.filter(state=Job.STATE_RUNNING)
    if journal is not None:
        running = running.filter(journal=journal)
    # A job that is alive but stuck (say, waiting on a lock that's never
    # released) keeps beating. Past the time limit it's failed anyway, so it
    # can't hold a BATCH_MAX_RUNNING slot for ever. RQ's job_timeout does
    # the same for RQ jobs.
    too_old = timezone.now() - datetime.timedelta(hours=conf.max_run_hours())
    for job in running:
        # The later of the two: claim() sets started just before the first
        # beat, and the progress file may be older (written while queued).
        heartbeat = max(filter(None, [job.last_heartbeat(), job.started]), default=None)
        if (heartbeat and heartbeat < cutoff) or (job.started and job.started < too_old):
            # One update, whose outcome the database works out from the row
            # as it is when the update runs: an apply committing meanwhile
            # holds the row, and the update then sees its "applied". Clearing
            # started takes the job from the run, which may still be alive:
            # its save_result and its apply's ownership check then do
            # nothing.
            committed = Q(applied__isnull=False)
            updated = Job.objects.filter(pk=job.pk, state=Job.STATE_RUNNING).update(
                state=Case(When(committed, then=Value(Job.STATE_DONE)), default=Value(Job.STATE_FAILED)),
                message=Case(
                    When(committed, kind=Job.KIND_BULK, then=Value(BULK_APPLIED_THEN_FAILED_MESSAGE)),
                    When(committed, then=Value(APPLIED_THEN_FAILED_MESSAGE)),
                    default=Value(STALE_MESSAGE),
                ),
                finished=timezone.now(), started=None,
            )
            if updated:
                logger.warning("Marked stale batch job %s as failed", job.pk)


PREPARING_LOST_MESSAGE = (
    "The file never finished arriving on the server, so it couldn't be "
    "checked. Nothing was changed. Please upload it again."
)


def recover_preparing_jobs():
    """Finish jobs left being prepared, which happens when a request stops
    between creating the job and putting its file in place. A chunked upload
    whose file is still there is moved in and queued; a job whose file is
    in place is queued; anything else fails."""
    cutoff = timezone.now() - datetime.timedelta(minutes=conf.stale_minutes())
    for job in Job.objects.filter(state=Job.STATE_PREPARING, created__lt=cutoff):
        upload = ChunkedUpload.objects.filter(job=job).first()
        if upload is not None and upload.is_complete and os.path.exists(upload.path):
            logger.warning("Queuing batch job %s, left being prepared", job.pk)
            job.ensure_directory()
            queue_upload_job(upload, job)
            continue
        # An upload is written to a .part file and renamed when it's all
        # there, so a file at upload_path is complete.
        in_place = (
            job.kind in (Job.KIND_EXPORT, Job.KIND_BULK)
            or (job.upload_path and os.path.exists(job.upload_path))
            or (job.options or {}).get("server_path")
        )
        if in_place:
            enqueue(job)
            continue
        Job.objects.filter(pk=job.pk, state=Job.STATE_PREPARING).update(
            state=Job.STATE_FAILED, finished=timezone.now(), message=PREPARING_LOST_MESSAGE,
        )


def journal_files_bytes(journal):
    """The space a journal's batch files take: its jobs' folders and its
    unfinished uploads."""
    total = 0
    for job in Job.objects.filter(journal=journal, files_purged=False).iterator():
        for folder, _subfolders, names in os.walk(job.directory):
            for name in names:
                try:
                    total += os.path.getsize(os.path.join(folder, name))
                except OSError:
                    pass
    # Only uploads whose file is still there: one whose job was discarded,
    # or that became a job, has none.
    for upload in ChunkedUpload.objects.filter(journal=journal, job__isnull=True):
        try:
            total += os.path.getsize(upload.path)
        except OSError:
            pass
    return total


def space_problem(journal, size=0):
    """Why the journal can't store size more bytes of batch files, or None.
    Files are deleted BATCH_KEEP_DAYS after a job finishes, or when it's
    discarded."""
    limit = conf.max_journal_files_bytes()
    used = journal_files_bytes(journal)
    if used + size <= limit:
        return None
    return (
        "This journal's batch files already take up {:.1f} GB of the {:.0f} GB it can keep. "
        "Discard jobs you no longer need, or wait for old files to be deleted after {} days.".format(
            used / 1024 ** 3, limit / 1024 ** 3, conf.keep_days(),
        )
    )


def purge_old_files():
    """Delete the files of jobs older than BATCH_KEEP_DAYS, and uploads left
    unfinished. The job records stay, as a history of what was imported."""
    abandoned = timezone.now() - datetime.timedelta(hours=conf.unfinished_upload_hours())
    for upload in ChunkedUpload.objects.filter(job__isnull=True, updated__lt=abandoned):
        upload.delete_file()
        upload.delete()
    from django.db.models.functions import Coalesce

    # Counted from when the job last finished, so a file checked on day 1
    # and applied on day 30 keeps its result for the full time.
    cutoff = timezone.now() - datetime.timedelta(days=conf.keep_days())
    # Every old job's folder, not only those with a file recorded: an export
    # that failed partway leaves files it never recorded.
    old = Job.objects.annotate(
        last_active=Coalesce("finished", "created"),
    ).filter(last_active__lt=cutoff, files_purged=False).exclude(
        state__in=Job.ACTIVE_STATES,
    )
    for job in old.iterator():
        job.delete_files()
        ChunkedUpload.objects.filter(job=job).delete()
        # An update, not save(): the job may have been discarded meanwhile.
        Job.objects.filter(pk=job.pk).update(
            upload_name="", result_name="", files_purged=True,
            options=dict(job.options, problems_file=""),
        )


def requeue_lost_jobs():
    """With RQ, a job queued in the database but lost from Redis (a flush or
    restart) would wait forever. Queue it again, unless RQ still has it
    (one long job can keep others waiting); claim() makes a duplicate
    harmless anyway."""
    if conf.backend() != conf.BACKEND_RQ:
        return
    cutoff = timezone.now() - datetime.timedelta(minutes=conf.stale_minutes())
    for job_id in Job.objects.filter(state=Job.STATE_QUEUED, queued__lt=cutoff).values_list("pk", flat=True):
        _enqueue_rq(job_id, requeue=True)


HOUSEKEEPING_MINUTES = 10


def housekeeping(force=False):
    """Stale jobs, old files, abandoned uploads and lost RQ jobs. Cron runs
    it every minute; the RQ worker after jobs, at most every
    HOUSEKEEPING_MINUTES."""
    marker = os.path.join(conf.jobs_root(), "housekeeping")
    if not force:
        try:
            age = timezone.now().timestamp() - os.path.getmtime(marker)
        except OSError:
            age = None
        if age is not None and age < HOUSEKEEPING_MINUTES * 60:
            return
    os.makedirs(conf.jobs_root(), exist_ok=True)
    with open(marker, "w") as f:
        f.write(timezone.now().isoformat())
    # Each on its own, so one failing (a file that can't be deleted, say)
    # doesn't stop the others, or the jobs waiting after it.
    for task in (fail_stale_jobs, recover_preparing_jobs, purge_old_files, requeue_lost_jobs):
        try:
            task()
        except Exception:
            logger.exception("Batch housekeeping step %s failed", getattr(task, "__name__", task))


def start_runner_process():
    """Start `manage.py batch_run_jobs` in the background, detached from the
    caller. For the queue page's DEBUG-only button."""
    import subprocess
    import sys

    os.makedirs(conf.jobs_root(), exist_ok=True)
    with open(os.path.join(conf.jobs_root(), "runner.log"), "ab") as log:
        subprocess.Popen(
            [sys.executable, os.path.join(settings.BASE_DIR, "manage.py"), "batch_run_jobs"],
            cwd=settings.BASE_DIR,
            stdout=log,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
