import datetime
import json
import os
import shutil
import uuid

from django.db import models
from django.utils import timezone

from plugins.batch import conf
from utils.logger import get_logger

logger = get_logger(__name__)


class Job(models.Model):
    """One import, export or batch change, from start to result.

    An import runs in two steps. The check step reads the file, works out
    what would change and records it as JobItems without touching any
    article. The user reviews that and, if there are no problems, the apply
    step makes the changes in a single transaction. An export has one step,
    and so does a batch change (one change to many articles, see bulk.py),
    which is made as soon as it runs.
    """

    KIND_IMPORT = "import"
    KIND_EXPORT = "export"
    KIND_BULK = "bulk"
    KIND_CHOICES = (
        (KIND_IMPORT, "Import or update"),
        (KIND_EXPORT, "Export"),
        (KIND_BULK, "Batch change"),
    )

    STEP_CHECK = "check"
    STEP_APPLY = "apply"
    STEP_EXPORT = "export"
    STEP_BULK = "bulk"
    STEP_CHOICES = (
        (STEP_CHECK, "Check"),
        (STEP_APPLY, "Apply"),
        (STEP_EXPORT, "Export"),
        (STEP_BULK, "Batch change"),
    )

    # An import whose file is still being put in place. Runners only claim
    # queued jobs, so nothing can check a file that isn't all there yet.
    STATE_PREPARING = "preparing"
    STATE_QUEUED = "queued"
    STATE_RUNNING = "running"
    STATE_DONE = "done"
    STATE_FAILED = "failed"
    STATE_CHOICES = (
        (STATE_PREPARING, "Preparing"),
        (STATE_QUEUED, "Queued"),
        (STATE_RUNNING, "Running"),
        (STATE_DONE, "Done"),
        (STATE_FAILED, "Failed"),
    )
    ACTIVE_STATES = (STATE_PREPARING, STATE_QUEUED, STATE_RUNNING)

    journal = models.ForeignKey(
        "journal.Journal",
        on_delete=models.CASCADE,
    )
    created_by = models.ForeignKey(
        "core.Account",
        blank=True,
        null=True,
        on_delete=models.SET_NULL,
    )
    kind = models.CharField(max_length=20, choices=KIND_CHOICES)
    step = models.CharField(max_length=20, choices=STEP_CHOICES)
    state = models.CharField(
        max_length=20,
        choices=STATE_CHOICES,
        default=STATE_QUEUED,
    )
    created = models.DateTimeField(default=timezone.now)
    queued = models.DateTimeField(default=timezone.now)
    started = models.DateTimeField(blank=True, null=True)
    finished = models.DateTimeField(blank=True, null=True)

    original_filename = models.CharField(max_length=300, blank=True)
    upload_name = models.CharField(
        max_length=300,
        blank=True,
        help_text="Name of the uploaded file in the job's folder.",
    )
    options = models.JSONField(default=dict, blank=True)
    summary = models.JSONField(
        default=dict,
        blank=True,
        help_text="Counts from the last check or apply.",
    )
    file_problems = models.JSONField(
        default=list,
        blank=True,
        help_text="Problems with the file as a whole, such as a missing "
        "column. Problems with a row are on its JobItem.",
    )
    plan_hash = models.CharField(max_length=64, blank=True)
    message = models.TextField(
        blank=True,
        help_text="A plain-language note for the user, such as why the job "
        "failed.",
    )
    error_detail = models.TextField(
        blank=True,
        help_text="Technical detail of a failure, for staff.",
    )
    result_name = models.CharField(
        max_length=300,
        blank=True,
        help_text="Name of the file the job produced, in the job's folder.",
    )
    applied = models.DateTimeField(blank=True, null=True)
    files_purged = models.BooleanField(
        default=False,
        help_text="The job's files were deleted, BATCH_KEEP_DAYS after it finished.",
    )

    class Meta:
        ordering = ("-created",)

    def __str__(self):
        return "{} #{} ({})".format(self.label, self.pk, self.journal)

    # Files

    @property
    def directory(self):
        return os.path.join(conf.jobs_root(), str(self.pk))

    def path(self, name):
        return os.path.join(self.directory, name)

    @property
    def upload_path(self):
        return self.path(self.upload_name) if self.upload_name else None

    @property
    def result_path(self):
        return self.path(self.result_name) if self.result_name else None

    def ensure_directory(self):
        os.makedirs(self.directory, exist_ok=True)

    def delete_files(self):
        shutil.rmtree(self.directory, ignore_errors=True)

    # Progress lives in a file rather than the database because the apply
    # step runs in one transaction, so its writes are invisible until the
    # end. The file's modification time is also the job's heartbeat.

    @property
    def progress_path(self):
        return self.path("progress.json")

    def set_progress(self, done, total, label=""):
        self.ensure_directory()
        tmp = self.progress_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"done": done, "total": total, "label": label}, f)
        os.replace(tmp, self.progress_path)

    def progress(self):
        try:
            with open(self.progress_path) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {"done": 0, "total": 0, "label": ""}

    def last_heartbeat(self):
        try:
            mtime = os.path.getmtime(self.progress_path)
        except OSError:
            return self.started
        return datetime.datetime.fromtimestamp(mtime, tz=datetime.timezone.utc)

    # State

    @property
    def is_active(self):
        return self.state in self.ACTIVE_STATES

    @property
    def is_import(self):
        return self.kind == self.KIND_IMPORT

    @property
    def is_bulk(self):
        return self.kind == self.KIND_BULK

    @property
    def has_items(self):
        """Whether the job's page lists what it did to each article."""
        return self.is_import or self.is_bulk

    @property
    def description(self):
        """A batch change in a few words, e.g. "Move to the section Reviews"."""
        return (self.options or {}).get("description") or ""

    @property
    def import_type(self):
        """What the import is of: articles (the default), or one of the
        records kinds, e.g. reviewers."""
        return (self.options or {}).get("import_type") or "articles"

    @property
    def records_kind(self):
        from plugins.batch import records

        return records.kind_for(self.import_type)

    @property
    def label(self):
        if self.kind == self.KIND_EXPORT:
            return "Export"
        if self.kind == self.KIND_BULK:
            return "Batch change"
        kind = self.records_kind
        if kind is not None:
            return "{} import".format(kind.title)
        if self.import_type == "jats":
            return "JATS import"
        return "Import"

    @property
    def import_url(self):
        from django.urls import reverse

        if self.import_type == "articles":
            return reverse("batch_import")
        return reverse("batch_import_type", kwargs={"import_type": self.import_type})

    @property
    def nouns(self):
        """What the job's items are, for headings and counts."""
        kind = self.records_kind
        if kind is not None:
            return (kind.noun, kind.nouns)
        return ("article", "articles")

    @property
    def problem_count(self):
        return self.summary.get("problems", 0) + len(self.file_problems)

    @property
    def is_checked(self):
        return (
            self.is_import
            and self.step == self.STEP_CHECK
            and self.state == self.STATE_DONE
        )

    @property
    def can_apply(self):
        """Checked with changes and no problems, or an apply that failed
        without changing anything (so it can be tried again)."""
        retry = (
            self.is_import and self.step == self.STEP_APPLY
            and self.state == self.STATE_FAILED and not self.applied
        )
        return (
            (self.is_checked or retry) and not self.problem_count and self.has_changes
            and self.upload_available
        )

    @property
    def upload_available(self):
        """Whether the uploaded file is still there to apply. It's deleted
        BATCH_KEEP_DAYS after the job last finished."""
        return (
            not self.files_purged and bool(self.upload_path)
            and os.path.exists(self.upload_path)
        )

    @property
    def upload_expired(self):
        """Checked with changes, but the file to apply has been deleted."""
        retry = (
            self.is_import and self.step == self.STEP_APPLY
            and self.state == self.STATE_FAILED and not self.applied
        )
        return (
            (self.is_checked or retry) and not self.problem_count and self.has_changes
            and not self.upload_available
        )

    @property
    def has_changes(self):
        return bool(self.summary.get("create") or self.summary.get("update"))

    @property
    def is_applied(self):
        return self.step == self.STEP_APPLY and self.state == self.STATE_DONE

    def status(self):
        """A short phrase for the user describing where the job stands."""
        if self.state == self.STATE_FAILED:
            return "Failed"
        if self.state == self.STATE_PREPARING:
            return "Receiving the file"
        if self.kind == self.KIND_EXPORT:
            return {
                self.STATE_QUEUED: "Waiting to start",
                self.STATE_RUNNING: "Exporting",
                self.STATE_DONE: "Ready to download",
            }[self.state]
        if self.kind == self.KIND_BULK:
            return {
                self.STATE_QUEUED: "Waiting to start",
                self.STATE_RUNNING: "Making the change",
                self.STATE_DONE: "Done",
            }[self.state]
        if self.step == self.STEP_CHECK:
            if self.state == self.STATE_QUEUED:
                return "Waiting to be checked"
            if self.state == self.STATE_RUNNING:
                return "Checking"
            if self.problem_count:
                return "Needs fixing"
            if not self.has_changes:
                return "Nothing to change"
            return "Ready to apply"
        return {
            self.STATE_QUEUED: "Waiting to apply",
            self.STATE_RUNNING: "Applying",
            self.STATE_DONE: "Applied",
        }[self.state]

    def status_class(self):
        status = self.status()
        if status in ("Failed", "Needs fixing"):
            return "alert"
        if status in ("Applied", "Ready to download", "Done"):
            return "success"
        if status == "Ready to apply":
            return "primary"
        return "secondary"


class JobItem(models.Model):
    """What an import will do, or did, to one article."""

    ACTION_CREATE = "create"
    ACTION_UPDATE = "update"
    ACTION_UNCHANGED = "unchanged"
    ACTION_ERROR = "error"
    ACTION_CHOICES = (
        (ACTION_CREATE, "New article"),
        (ACTION_UPDATE, "Update"),
        (ACTION_UNCHANGED, "No change"),
        (ACTION_ERROR, "Can't import"),
    )

    job = models.ForeignKey(Job, on_delete=models.CASCADE, related_name="items")
    sequence = models.PositiveIntegerField(default=0)
    key = models.CharField(
        max_length=100,
        help_text="The Janeway ID as written in the file, e.g. 123 or new-1.",
    )
    article = models.ForeignKey(
        "submission.Article",
        blank=True,
        null=True,
        on_delete=models.SET_NULL,
    )
    title = models.TextField(blank=True)
    action = models.CharField(max_length=20, choices=ACTION_CHOICES)
    rows = models.JSONField(
        default=dict,
        blank=True,
        help_text="Row numbers by sheet, e.g. {'Articles': [4], "
        "'Authors': [9, 10]}.",
    )
    changes = models.JSONField(
        default=list,
        blank=True,
        help_text="List of {'group', 'field', 'old', 'new'}.",
    )
    problems = models.JSONField(
        default=list,
        blank=True,
        help_text="List of {'sheet', 'row', 'column', 'message'}.",
    )
    warnings = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ("sequence", "pk")

    def __str__(self):
        return "{}: {}".format(self.key, self.get_action_display())

    @property
    def is_new(self):
        return str(self.key).startswith("new-") or self.action == self.ACTION_CREATE

    def action_label(self, applied=False):
        """The badge: what will happen, or what happened once applied."""
        if self.action == self.ACTION_ERROR and self.job.is_bulk:
            return "Skipped"
        if self.action == self.ACTION_CREATE and self.job.records_kind is not None and not applied:
            return "New"
        if applied:
            return {
                self.ACTION_CREATE: "Added",
                self.ACTION_UPDATE: "Updated",
                self.ACTION_UNCHANGED: "No change",
            }.get(self.action, self.get_action_display())
        return self.get_action_display()

    def change_groups(self):
        """Changes grouped for display, keeping their order."""
        groups = {}
        for change in self.changes:
            groups.setdefault(change.get("group") or "Article", []).append(change)
        return list(groups.items())


class ChunkedUpload(models.Model):
    """A file arriving in pieces from the browser, so large zips survive
    request size limits and dropped connections. When the last piece is in,
    it becomes the upload of a new import Job."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    journal = models.ForeignKey("journal.Journal", on_delete=models.CASCADE)
    created_by = models.ForeignKey("core.Account", on_delete=models.CASCADE)
    filename = models.CharField(max_length=300)
    size = models.BigIntegerField()
    received = models.BigIntegerField(default=0)
    created = models.DateTimeField(default=timezone.now)
    updated = models.DateTimeField(default=timezone.now)
    job = models.ForeignKey(Job, blank=True, null=True, on_delete=models.SET_NULL)
    options = models.JSONField(
        default=dict,
        blank=True,
        help_text="The import's options, e.g. what it imports, passed to its job.",
    )

    class Meta:
        ordering = ("-created",)

    def __str__(self):
        return "{} ({} of {} bytes)".format(self.filename, self.received, self.size)

    @property
    def path(self):
        return os.path.join(conf.uploads_root(), "{}.part".format(self.id))

    @property
    def is_complete(self):
        return self.received >= self.size

    def delete_file(self):
        try:
            os.remove(self.path)
        except FileNotFoundError:
            pass
        except OSError:
            logger.exception("Couldn't delete the unfinished upload %s", self.path)


class JournalLock(models.Model):
    """A row per journal, locked by applies that must take turns (see
    locks.py). Used where Postgres advisory locks aren't available."""

    journal = models.OneToOneField(
        "journal.Journal",
        on_delete=models.CASCADE,
        related_name="+",
    )
