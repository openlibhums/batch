"""Install settings for the batch plugin, read from Django settings.

BATCH_JOB_BACKEND     "cron" (default), "rq" or "inline".
                      cron:   `manage.py batch_run_jobs` runs every minute
                              from the crontab and works through the queue.
                      rq:     jobs go on a Redis queue and
                              `manage.py batch_worker` runs them.
                      inline: jobs run inside the request. For tests and
                              local development only.
BATCH_REDIS_URL       Redis URL for the rq backend.
                      Default "redis://localhost:6379/0".
BATCH_RQ_QUEUE        Queue name for the rq backend. Default "janeway_batch".
BATCH_MAX_UPLOAD_MB   Largest upload accepted, in MB. Default 1024.
BATCH_MAX_UNZIPPED_MB Largest total size of a zip's contents, in MB.
                      Default 4096.
BATCH_MAX_SHEET_MB    Largest spreadsheet, in MB: a CSV's size, or an XLSX's
                      once unpacked (it's a zip of XML). Default 512.
BATCH_MAX_ROWS        Most rows read from one spreadsheet, or from all those in one zip. Default 200000.
BATCH_MAX_CELLS       Most cells read from one spreadsheet (or one zip), counting each
                      row up to its last filled cell. Default 10000000.
BATCH_KEEP_DAYS       Days to keep job files before they are deleted.
                      Default 30.
BATCH_STALE_MINUTES   Minutes a running job's heartbeat can stop before it
                      is marked as failed. Default 15.
BATCH_CHUNK_MB        Size of each piece of a chunked upload. Default 5.
BATCH_UNFINISHED_UPLOAD_HOURS
                      Unfinished uploads are deleted after this. Default 48.
BATCH_MAX_UNFINISHED_UPLOADS
                      Unfinished uploads kept per person and journal.
                      Default 3.
BATCH_MAX_RUNNING     Jobs cron runners run at once. Default 2.
BATCH_MAX_RUN_HOURS   Hours a job can run before it is marked as failed.
                      Default 6.
BATCH_FILES_ROOT      Where job files live. Default BASE_DIR/files/batch.
BATCH_SERVER_FOLDER   Folder superusers can import files from on the server.
                      Default the "server" folder inside BATCH_FILES_ROOT.
BATCH_MAX_FILES_GB    Total size of finished jobs' files a journal can keep,
                      in GB. New uploads are refused past it. Default 20.
"""

import os

from django.conf import settings

BACKEND_CRON = "cron"
BACKEND_RQ = "rq"
BACKEND_INLINE = "inline"
BACKENDS = (BACKEND_CRON, BACKEND_RQ, BACKEND_INLINE)


def backend():
    value = getattr(settings, "BATCH_JOB_BACKEND", BACKEND_CRON)
    if value not in BACKENDS:
        raise ValueError(
            "BATCH_JOB_BACKEND must be one of {}, not {!r}".format(
                ", ".join(BACKENDS),
                value,
            )
        )
    return value


def redis_url():
    return getattr(settings, "BATCH_REDIS_URL", "redis://localhost:6379/0")


def rq_queue_name():
    return getattr(settings, "BATCH_RQ_QUEUE", "janeway_batch")


def max_upload_bytes():
    return getattr(settings, "BATCH_MAX_UPLOAD_MB", 1024) * 1024 * 1024


def max_unzipped_bytes():
    return getattr(settings, "BATCH_MAX_UNZIPPED_MB", 4096) * 1024 * 1024


def max_sheet_bytes():
    return getattr(settings, "BATCH_MAX_SHEET_MB", 512) * 1024 * 1024


def max_rows():
    return int(getattr(settings, "BATCH_MAX_ROWS", 200000))


def max_cells():
    return int(getattr(settings, "BATCH_MAX_CELLS", 10000000))


def max_journal_files_bytes():
    return int(getattr(settings, "BATCH_MAX_FILES_GB", 20) * 1024 * 1024 * 1024)


def keep_days():
    return getattr(settings, "BATCH_KEEP_DAYS", 30)


def stale_minutes():
    return getattr(settings, "BATCH_STALE_MINUTES", 15)


def max_run_hours():
    """The longest a job may run before it's failed, alive or not."""
    return getattr(settings, "BATCH_MAX_RUN_HOURS", 6)


def jobs_root():
    """Where job files live. BATCH_FILES_ROOT overrides it, e.g. in tests."""
    return getattr(settings, "BATCH_FILES_ROOT", None) or os.path.join(
        settings.BASE_DIR, "files", "batch",
    )


def server_folder():
    """Where superusers put files too large to upload, to import them from
    the server instead. Only files inside this folder can be imported."""
    return getattr(settings, "BATCH_SERVER_FOLDER", None) or os.path.join(
        jobs_root(), "server",
    )


def uploads_root():
    """Where chunked uploads are put together before they become a job."""
    return os.path.join(jobs_root(), "uploads")


def chunk_bytes():
    """Size of each piece the browser sends. Keep it under the web server's
    request limit (nginx client_max_body_size)."""
    return int(getattr(settings, "BATCH_CHUNK_MB", 5) * 1024 * 1024)


def unfinished_upload_hours():
    """Unfinished uploads are deleted after this long."""
    return getattr(settings, "BATCH_UNFINISHED_UPLOAD_HOURS", 48)


def max_running():
    """How many jobs may run at once across all cron runners. Keeps
    overlapping cron runs from piling up when jobs take over a minute."""
    return max(1, int(getattr(settings, "BATCH_MAX_RUNNING", 2)))


def max_unfinished_uploads():
    """Unfinished chunked uploads kept per user and journal. Starting one
    more deletes the oldest."""
    return max(1, int(getattr(settings, "BATCH_MAX_UNFINISHED_UPLOADS", 3)))
