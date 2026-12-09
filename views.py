import datetime
import os
import shutil
import tempfile

import functools
import uuid

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.http import FileResponse, Http404, HttpResponse, JsonResponse, QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.cache import patch_vary_headers
from django.views.decorators.http import require_POST

from security.decorators import editor_user_required, has_journal

from plugins.batch import bulk, conf, exporter, forms, jats, jobs, records, samples, schema
from plugins.batch.models import ChunkedUpload, Job, JobItem

WAITING_HINT_MINUTES = 5
ITEMS_PER_PAGE = 50

SHOW_CHOICES = (
    ("problems", "Problems"),
    ("warnings", "Warnings"),
    ("create", "New articles"),
    ("update", "Updates"),
    ("unchanged", "Unchanged"),
    ("all", "All"),
)
BULK_SHOW_CHOICES = (
    ("update", "Changed"),
    ("unchanged", "Unchanged"),
    ("problems", "Skipped"),
    ("all", "All"),
)


def journal_job(request, job_id):
    return get_object_or_404(Job, pk=job_id, journal=request.journal)


def column_groups(journal):
    columns = schema.columns(journal)
    return [
        ("Article columns", [column for column in columns if not column.is_author]),
        ("Author columns", [column for column in columns if column.is_author]),
    ]


@has_journal
@editor_user_required
def index(request):
    jobs.fail_stale_jobs(request.journal)
    paginator = Paginator(
        Job.objects.filter(journal=request.journal).select_related("created_by"),
        20,
    )
    context = {
        "jobs_page": paginator.get_page(request.GET.get("page")),
        "queue_url": reverse("batch_queue") if request.user.is_staff else None,
        "column_groups": column_groups(request.journal),
        "author_rows_help": schema.AUTHOR_ROWS_HELP,
        "clear": schema.CLEAR,
        "record_kinds": list(records.KINDS.values()),
    }
    return render(request, "batch/index.html", context)


def import_options(request, import_type=None):
    """What the upload imports, and its options, from the upload form."""
    import_type = import_type or request.POST.get("import_type") or records.ARTICLES
    if import_type != records.ARTICLES and import_type != records.JATS and not records.kind_for(import_type):
        import_type = records.ARTICLES
    options = {}
    if import_type != records.ARTICLES:
        options["import_type"] = import_type
    kind = records.kind_for(import_type)
    if kind is not None and kind.reset_option and request.POST.get("send_reset"):
        options["send_reset"] = True
    if import_type == records.JATS:
        stage = request.POST.get("stage") or ""
        if stage in dict(jats.stage_choices()):
            options["stage"] = stage
    return options


@has_journal
@editor_user_required
def import_upload(request, import_type=records.ARTICLES):
    if import_type != records.ARTICLES and import_type != records.JATS and not records.kind_for(import_type):
        raise Http404
    form = forms.UploadForm()
    if request.method == "POST":
        form = forms.UploadForm(request.POST, request.FILES)
        if form.is_valid():
            problem = jobs.space_problem(request.journal, form.cleaned_data["file"].size)
            if problem:
                form.add_error("file", problem)
        if form.is_valid():
            job = jobs.start_import(
                request.journal, request.user, form.cleaned_data["file"],
                import_options(request, import_type),
            )
            return redirect("batch_job", job_id=job.pk)
    return render(request, "batch/import.html", import_context(request, form=form, import_type=import_type))


def import_context(request, form=None, server_form=None, import_type=records.ARTICLES):
    context = {
        "import_type": import_type,
        "kind": records.kind_for(import_type),
        "is_jats": import_type == records.JATS,
        "stage_choices": jats.stage_choices() if import_type == records.JATS else [],
        "form": form or forms.UploadForm(),
        "clear": schema.CLEAR,
        "chunk_bytes": conf.chunk_bytes(),
        "max_upload_bytes": conf.max_upload_bytes(),
    }
    if request.user.is_superuser:
        context.update({
            "server_form": server_form or forms.ServerFileForm(),
            "server_folder": os.path.realpath(conf.server_folder()),
            "server_files": forms.server_files(),
        })
    return context


@require_POST
@has_journal
@editor_user_required
def import_server_file(request):
    """Import a file already in BATCH_SERVER_FOLDER. Superusers only: it
    reads from the server's disk."""
    if not request.user.is_superuser:
        raise PermissionDenied
    server_form = forms.ServerFileForm(request.POST)
    if server_form.is_valid():
        try:
            size = os.path.getsize(server_form.cleaned_data["path"])
        except OSError:
            size = 0
        problem = jobs.space_problem(request.journal, size)
        if problem:
            server_form.add_error("path", problem)
    if server_form.is_valid():
        job = jobs.start_server_import(
            request.journal, request.user, server_form.cleaned_data["path"],
            import_options(request),
        )
        return redirect("batch_job", job_id=job.pk)
    import_type = import_options(request).get("import_type", records.ARTICLES)
    return render(request, "batch/import.html", import_context(request, server_form=server_form, import_type=import_type))


@has_journal
@editor_user_required
def export_start(request):
    form = forms.ExportForm(journal=request.journal)
    if request.method == "POST":
        form = forms.ExportForm(request.POST, journal=request.journal)
        if form.is_valid():
            problem = jobs.space_problem(request.journal)
            if problem:
                form.add_error(None, problem)
        if form.is_valid():
            job = jobs.start_export(request.journal, request.user, form.job_options())
            return redirect("batch_job", job_id=job.pk)
    return render(request, "batch/export.html", {"form": form})


@has_journal
@editor_user_required
def template_download(request, file_format):
    from submission import models as submission_models

    folder = tempfile.mkdtemp()
    try:
        if file_format == "zip":
            path = samples.write_sample_zip(
                request.journal, os.path.join(folder, "{}-batch-sample.zip".format(request.journal.code)),
            )
        else:
            path = exporter.export(
                request.journal,
                submission_models.Article.objects.none(),
                os.path.join(folder, "{}-batch-template".format(request.journal.code)),
                file_format,
                include_files=False,
                file_columns=True,
            )
        # The open file is kept by the response; on Unix it can be removed
        # from the folder now.
        response = FileResponse(open(path, "rb"), as_attachment=True, filename=os.path.basename(path))
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    return response


@has_journal
@editor_user_required
def records_template(request, import_type):
    kind = records.kind_for(import_type)
    if kind is None:
        raise Http404
    response = HttpResponse(records.template_csv(kind), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="{}-{}-template.csv"'.format(
        request.journal.code, import_type.replace("_", "-"),
    )
    return response


def item_filter(items, show):
    if show == "problems":
        return items.filter(action=JobItem.ACTION_ERROR)
    if show == "warnings":
        return items.exclude(warnings=[])
    if show in (JobItem.ACTION_CREATE, JobItem.ACTION_UPDATE, JobItem.ACTION_UNCHANGED):
        return items.filter(action=show)
    return items


def job_context(request, job):
    progress = job.progress() if job.state == Job.STATE_RUNNING else None
    context = {
        "job": job,
        "status_url": reverse("batch_job_status", kwargs={"job_id": job.pk}),
        "progress": progress,
        "announcement": announcement(job, progress),
        "waiting_long": (
            job.state == Job.STATE_QUEUED
            and job.queued < timezone.now() - datetime.timedelta(minutes=WAITING_HINT_MINUTES)
        ),
        "waiting_hint_minutes": WAITING_HINT_MINUTES,
        "show_detail": request.user.is_staff,
        "noun": job.nouns[0],
        "nouns": job.nouns[1],
    }
    return context


def announcement(job, progress):
    """What a screen reader should hear about progress. It changes only when
    the phase or the ten-percent step changes, so polling every two seconds
    doesn't repeat it."""
    if not job.is_active:
        return ""
    if not progress or not progress.get("label") or progress.get("label") in ("Starting", "Waiting"):
        return "{}.".format(job.status())
    text = progress["label"]
    if progress.get("total"):
        step = int(progress["done"] * 10 / progress["total"]) * 10
        text = "{}: {}%".format(text, step)
    return text + "."


@has_journal
@editor_user_required
def job_detail(request, job_id):
    jobs.fail_stale_jobs(request.journal)
    job = journal_job(request, job_id)
    context = job_context(request, job)

    if job.has_items and not job.is_active:
        items = job.items.select_related("article")
        default = "problems" if job.problem_count and job.is_checked else "all"
        choices = BULK_SHOW_CHOICES if job.is_bulk else SHOW_CHOICES
        show = request.GET.get("show", default)
        if show not in dict(choices):
            show = default
        paginator = Paginator(item_filter(items, show), ITEMS_PER_PAGE)
        context.update({
            "show": show,
            "show_choices": [
                (value, "New {}".format(job.nouns[1]) if value == JobItem.ACTION_CREATE else label, item_filter(items, value).count())
                for value, label in choices
            ],
            "items_page": paginator.get_page(request.GET.get("page")),
            "problems_file": job.options.get("problems_file"),
        })
        if request.headers.get("HX-Target") == "batch-articles":
            response = render(request, "batch/partials/articles.html", context)
            # The same URL serves a whole page or just this list, so browsers
            # mustn't cache one for the other (the Back button would show a
            # bare fragment).
            response["Cache-Control"] = "no-store"
            patch_vary_headers(response, ["HX-Request", "HX-Target"])
            return response
    response = render(request, "batch/job.html", context)
    patch_vary_headers(response, ["HX-Request", "HX-Target"])
    return response


@has_journal
@editor_user_required
def job_status(request, job_id):
    """The status panel, polled while a job is running. When the job
    finishes, the page reloads to show the result."""
    job = Job.objects.filter(pk=job_id, journal=request.journal).first()
    if job is None:
        # Discarded (in another tab, say). A 404 would leave the page
        # polling for ever: go back to the start page instead.
        response = HttpResponse("")
        response["HX-Redirect"] = reverse("batch_index")
        return response
    if not job.is_active:
        response = HttpResponse("")
        response["HX-Refresh"] = "true"
        return response
    return render(request, "batch/partials/status.html", job_context(request, job))


@require_POST
@has_journal
@editor_user_required
def job_apply(request, job_id):
    job = journal_job(request, job_id)
    if job.is_active and job.step == Job.STEP_APPLY:
        # Most likely a second click: the first is already applying it.
        return redirect("batch_job", job_id=job.pk)
    if not job.can_apply or not jobs.start_apply(job):
        messages.add_message(
            request, messages.WARNING,
            "This file can't be applied: it has problems, nothing to change, "
            "or it has already been applied.",
        )
    return redirect("batch_job", job_id=job.pk)


@require_POST
@has_journal
@editor_user_required
def job_discard(request, job_id):
    job = Job.objects.filter(pk=job_id, journal=request.journal).first()
    if job is None:
        # Usually a second click on Discard.
        messages.add_message(request, messages.INFO, "That job has already been discarded.")
        return redirect("batch_index")
    # The upload it came from goes too, so it no longer counts against the
    # journal's space. Its file is already the job's.
    upload_ids = list(ChunkedUpload.objects.filter(job=job).values_list("pk", flat=True))
    # Deleted only if it's still discardable at the moment of deleting, so
    # an Apply started in another tab a moment ago can't be deleted mid-run.
    deleted, _counts = Job.objects.filter(
        pk=job.pk, applied__isnull=True,
    ).exclude(state__in=Job.ACTIVE_STATES).exclude(
        step=Job.STEP_APPLY, state=Job.STATE_DONE,
    ).delete()
    if not deleted:
        messages.add_message(
            request, messages.WARNING,
            "Only checked imports that weren't applied, and exports, can be discarded.",
        )
        return redirect("batch_job", job_id=job.pk)
    job.delete_files()
    ChunkedUpload.objects.filter(pk__in=upload_ids, job__isnull=True).delete()
    messages.add_message(request, messages.SUCCESS, "Discarded.")
    return redirect("batch_index")


@has_journal
@editor_user_required
def job_download(request, job_id, which):
    job = journal_job(request, job_id)
    if which == "upload":
        name, download_name = job.upload_name, job.original_filename
    elif which == "result":
        name = download_name = job.result_name
    else:
        name = download_name = job.options.get("problems_file")
    if not name:
        raise Http404
    path = job.path(name)
    if not os.path.isfile(path):
        raise Http404
    return FileResponse(open(path, "rb"), as_attachment=True, filename=download_name)


# Batch changes

BULK_PER_PAGE = 50
BULK_SAMPLE = 20
BULK_SESSION_KEY = "batch_bulk"
# Changes chosen but not yet confirmed, kept in the session.
BULK_PENDING_KEPT = 5


def bulk_articles(request, filter_data):
    """The filter form, and the articles matching it: none if the filters
    are wrong, so "every article that matches" can never mean every article
    in the journal by mistake."""
    filter_form = forms.BulkFilterForm(filter_data or None, journal=request.journal)
    if not filter_form.is_bound:
        return filter_form, bulk.select_articles(request.journal, {})
    if not filter_form.is_valid():
        return filter_form, bulk.journal_articles(request.journal).none()
    return filter_form, bulk.select_articles(request.journal, filter_form.cleaned_data)


def render_bulk(request, filter_data, action_form, ticked=(), page=None):
    filter_form, articles = bulk_articles(request, filter_data)
    query = filter_data.copy()
    query.pop("page", None)
    paginator = Paginator(articles.select_related("section", "license"), BULK_PER_PAGE)
    context = {
        "filter_form": filter_form,
        "action_form": action_form,
        "articles_page": paginator.get_page(page),
        "matching": paginator.count,
        "filter_query": query.urlencode(),
        "ticked": [str(pk) for pk in ticked],
    }
    return render(request, "batch/bulk.html", context)


@has_journal
@editor_user_required
def bulk_select(request):
    return render_bulk(
        request, request.GET, forms.BulkActionForm(journal=request.journal), page=request.GET.get("page"),
    )


@require_POST
@has_journal
@editor_user_required
def bulk_confirm(request):
    filter_data = QueryDict(request.POST.get("filters", ""))
    action_form = forms.BulkActionForm(request.POST, journal=request.journal)

    def again():
        return render_bulk(
            request, filter_data, action_form,
            ticked=request.POST.getlist("article"), page=request.POST.get("page"),
        )

    filter_form, articles = bulk_articles(request, filter_data)
    if filter_form.is_bound and not filter_form.is_valid():
        return again()
    if not action_form.is_valid():
        return again()
    cleaned = action_form.cleaned_data
    if cleaned["selection"] == forms.SELECTION_ALL:
        ids = list(articles.values_list("pk", flat=True)[:bulk.MAX_ARTICLES + 1])
    else:
        ids = bulk.chosen_ids(request.journal, cleaned["article"])
    if not ids:
        action_form.add_error(None, "None of those articles can be changed. Choose the articles again.")
        return again()
    if len(ids) > bulk.MAX_ARTICLES:
        action_form.add_error(None, "One batch change can change at most {} articles. Narrow the filters.".format(
            bulk.MAX_ARTICLES,
        ))
        return again()
    action = bulk.ACTIONS[cleaned["action"]]
    options = bulk.job_options(action, request.journal, cleaned["action_options"], ids)
    try:
        notes = bulk.confirmation_notes(request.journal, options, ids)
    except bulk.ActionUnavailable as unavailable:
        action_form.add_error(None, str(unavailable))
        return again()

    token = uuid.uuid4().hex
    pending = request.session.get(BULK_SESSION_KEY) or {}
    pending = dict(list(pending.items())[-(BULK_PENDING_KEPT - 1):])
    pending[token] = {"journal": request.journal.pk, "options": options}
    request.session[BULK_SESSION_KEY] = pending

    query = filter_data.urlencode()
    context = {
        "options": options,
        "count": len(ids),
        "notes": notes,
        "token": token,
        "sample": bulk.journal_articles(request.journal).filter(pk__in=ids[:BULK_SAMPLE]).order_by("pk"),
        "more": max(len(ids) - BULK_SAMPLE, 0),
        "back": reverse("batch_bulk") + ("?" + query if query else ""),
    }
    return render(request, "batch/bulk_confirm.html", context)


@require_POST
@has_journal
@editor_user_required
def bulk_start(request):
    pending = request.session.get(BULK_SESSION_KEY) or {}
    entry = pending.get(request.POST.get("token", ""))
    if not entry or entry.get("journal") != request.journal.pk:
        messages.add_message(
            request, messages.WARNING,
            "That change wasn't started: the page was too old. Choose the articles and the change again.",
        )
        return redirect("batch_bulk")
    if entry.get("job"):
        # A second click: the first started it.
        return redirect("batch_job", job_id=entry["job"])
    job = jobs.start_bulk(request.journal, request.user, entry["options"])
    pending[request.POST["token"]] = {"journal": request.journal.pk, "job": job.pk}
    request.session[BULK_SESSION_KEY] = pending
    return redirect("batch_job", job_id=job.pk)


# The job queue, for staff


QUEUE_RECENT = 50
RUNNER_LATE_MINUTES = 3


def staff_required(func):
    @functools.wraps(func)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        if not request.user.is_staff:
            raise PermissionDenied
        return func(request, *args, **kwargs)

    return wrapper


def short_duration(delta):
    seconds = int(delta.total_seconds())
    if seconds < 60:
        return "{}s".format(seconds)
    if seconds < 3600:
        return "{}m {}s".format(seconds // 60, seconds % 60)
    return "{}h {}m".format(seconds // 3600, seconds % 3600 // 60)


def job_url(job):
    """A link to a job's page on its own journal. reverse() includes the
    current request's journal prefix in path mode (/<code>/...), so take
    that off before asking the job's journal for its URL."""
    from django.urls import get_script_prefix

    path = reverse("batch_job", kwargs={"job_id": job.pk})
    prefix = get_script_prefix()
    if prefix != "/" and path.startswith(prefix):
        path = "/" + path[len(prefix):]
    return job.journal.site_url(path=path)


def queue_context():
    jobs.fail_stale_jobs()
    now = timezone.now()
    active = list(
        Job.objects.filter(state__in=Job.ACTIVE_STATES)
        .select_related("journal", "created_by")
        .order_by("queued", "pk")
    )
    position = 0
    for job in active:
        job.url = job_url(job)
        if job.state == Job.STATE_QUEUED:
            position += 1
            job.position = position
            job.waited = now - job.queued
            job.waited_text = short_duration(job.waited)
        elif job.state == Job.STATE_PREPARING:
            job.position = None
            job.waited = now - job.created
            job.waited_text = short_duration(job.waited)
        else:
            job.position = None
            job.waited = now - (job.started or job.queued)
            job.waited_text = short_duration(job.waited)
            job.current = job.progress()
            job.heartbeat = job.last_heartbeat()
    recent = list(
        Job.objects.exclude(state__in=Job.ACTIVE_STATES)
        .select_related("journal", "created_by")
        .order_by("-finished", "-pk")[:QUEUE_RECENT]
    )
    for job in recent:
        job.url = job_url(job)
        job.took = (
            short_duration(job.finished - job.started) if job.finished and job.started else ""
        )

    backend = conf.backend()
    oldest_queued = next((job for job in active if job.state == Job.STATE_QUEUED), None)
    stuck = bool(
        oldest_queued
        and oldest_queued.waited > datetime.timedelta(minutes=WAITING_HINT_MINUTES)
    )
    context = {
        "active": active,
        "queued_count": sum(1 for job in active if job.state == Job.STATE_QUEUED),
        "running_count": sum(1 for job in active if job.state == Job.STATE_RUNNING),
        "preparing_count": sum(1 for job in active if job.state == Job.STATE_PREPARING),
        "recent": recent,
        "failed_count": sum(1 for job in recent if job.state == Job.STATE_FAILED),
        "backend": backend,
        "stuck": stuck,
        "stale_minutes": conf.stale_minutes(),
        "now": now,
        "can_run_now": settings.DEBUG and backend != conf.BACKEND_INLINE,
    }
    if backend == conf.BACKEND_CRON:
        last_run = jobs.last_runner_run()
        context["last_run"] = last_run
        context["runner_late"] = (
            last_run is None
            or last_run < now - datetime.timedelta(minutes=RUNNER_LATE_MINUTES)
        )
    elif backend == conf.BACKEND_RQ:
        context["rq"] = jobs.rq_status()
        context["runner_late"] = bool(context["rq"]["error"]) or not context["rq"]["workers"]
    return context


@staff_required
def queue(request):
    context = queue_context()
    if request.headers.get("HX-Request"):
        return render(request, "batch/partials/queue.html", context)
    return render(request, "batch/queue.html", context)


@require_POST
@staff_required
def queue_cancel(request, job_id):
    job = get_object_or_404(Job, pk=job_id)
    if jobs.cancel_queued(job.pk):
        messages.success(request, "Cancelled {} #{} for {}.".format(
            job.label, job.pk, job.journal.code,
        ))
    else:
        messages.warning(request, "Job #{} had already started, so it wasn't cancelled.".format(job.pk))
    return redirect("batch_queue")


@require_POST
@staff_required
def queue_run(request):
    """Start the job runner now, as cron would. Only when DEBUG is on, for
    development installs without cron or a worker.

    The runner is a separate process: jobs never run inside this web
    request, where they'd hold up the page and (with the debug toolbar)
    keep every query in memory."""
    if not settings.DEBUG:
        raise Http404
    if not Job.objects.filter(state=Job.STATE_QUEUED).exists():
        messages.info(request, "There are no waiting jobs.")
        return redirect("batch_queue")
    jobs.start_runner_process()
    messages.success(
        request,
        "The job runner has started. This page refreshes itself as the jobs move on.",
    )
    return redirect("batch_queue")


# Chunked uploads. The import page's script sends a large file in pieces,
# so it isn't limited by the web server's request size and can carry on
# after a dropped connection. Without the script, the form posts normally.


UPLOAD_GONE_MESSAGE = "This upload is no longer on the server. Choose the file again."


def own_upload(request, upload_id, lock=False):
    """The user's upload, or None if there's no such upload (any more: its
    job was discarded, or it was cleaned up)."""
    uploads = ChunkedUpload.objects.filter(journal=request.journal, created_by=request.user)
    if lock:
        uploads = uploads.select_for_update()
    return uploads.filter(pk=upload_id).first()


def upload_gone():
    # JSON the uploader understands, so it stops offering to carry on.
    return JsonResponse({"error": UPLOAD_GONE_MESSAGE, "gone": True}, status=410)


def upload_state(upload):
    return {
        "id": str(upload.id),
        "received": upload.received,
        "size": upload.size,
        "chunk_size": conf.chunk_bytes(),
    }


@require_POST
@has_journal
@editor_user_required
def upload_start(request):
    """Start an upload, or pick up an unfinished one of the same file."""
    filename = jobs.clean_filename(request.POST.get("filename", ""))
    try:
        size = int(request.POST.get("size", ""))
    except ValueError:
        return JsonResponse({"error": "The file's size is missing."}, status=400)

    resume = request.POST.get("resume")
    if resume and _is_uuid(resume):
        finished = ChunkedUpload.objects.filter(
            pk=resume, journal=request.journal, created_by=request.user,
            filename=filename, size=size, job__isnull=False,
        ).select_related("job").first()
        if finished is not None:
            # Already uploaded and turned into a job (say, Stop was pressed
            # just as it finished): show that job rather than upload again.
            return JsonResponse({
                "id": str(finished.pk),
                "url": reverse("batch_job", kwargs={"job_id": finished.job_id}),
            })
    if resume:
        upload = ChunkedUpload.objects.filter(
            pk=resume, journal=request.journal, created_by=request.user,
            filename=filename, size=size, job__isnull=True,
        ).first() if _is_uuid(resume) else None
        if upload is not None and (
            upload.received == 0 or os.path.exists(upload.path)
        ):
            # The options as the form has them now: they may have been
            # changed (the password email ticked, say) since it stopped.
            upload.options = import_options(request)
            upload.save(update_fields=["options"])
            return JsonResponse(upload_state(upload))

    message = forms.upload_problem(filename, size) or jobs.space_problem(request.journal, size)
    if message:
        return JsonResponse({"error": message}, status=400)
    # Keep each person's unfinished uploads to a few, so abandoned ones
    # can't fill the disk: starting another deletes the oldest.
    unfinished = ChunkedUpload.objects.filter(
        journal=request.journal, created_by=request.user, job__isnull=True,
    ).order_by("-updated")
    for old in unfinished[conf.max_unfinished_uploads() - 1:]:
        old.delete_file()
        old.delete()
    upload = ChunkedUpload.objects.create(
        journal=request.journal, created_by=request.user, filename=filename, size=size,
        options=import_options(request),
    )
    os.makedirs(conf.uploads_root(), exist_ok=True)
    return JsonResponse(upload_state(upload))


def _is_uuid(value):
    import uuid

    try:
        uuid.UUID(str(value))
    except ValueError:
        return False
    return True


@require_POST
@has_journal
@editor_user_required
def upload_chunk(request, upload_id):
    """Add one piece at the given offset. If the offset isn't where the
    server's copy ends, say where it does end, so the browser can carry on
    from there."""
    chunk = request.FILES.get("chunk")
    try:
        offset = int(request.POST.get("offset", ""))
    except ValueError:
        offset = None
    if chunk is None or offset is None:
        return JsonResponse({"error": "The piece of the file is missing."}, status=400)

    with transaction.atomic():
        upload = own_upload(request, upload_id, lock=True)
        if upload is None:
            return upload_gone()
        if upload.job_id:
            return JsonResponse({"error": "This upload is already finished."}, status=409)
        if upload.received and not os.path.exists(upload.path):
            # The pieces so far are gone (the uploads folder was cleaned or
            # moved). Start again from the beginning rather than write after
            # a gap of zeros.
            upload.received = 0
            upload.save(update_fields=["received"])
            return JsonResponse(upload_state(upload), status=409)
        if offset != upload.received:
            return JsonResponse(upload_state(upload), status=409)
        if offset + chunk.size > upload.size:
            return JsonResponse({"error": "More data arrived than the file's size."}, status=400)
        mode = "r+b" if os.path.exists(upload.path) else "wb"
        with open(upload.path, mode) as f:
            # Drop anything past the recorded end, left by an interrupted write.
            f.seek(offset)
            f.truncate()
            for piece in chunk.chunks():
                f.write(piece)
        upload.received = offset + chunk.size
        upload.updated = timezone.now()
        upload.save(update_fields=["received", "updated"])
    return JsonResponse(upload_state(upload))


@require_POST
@has_journal
@editor_user_required
def upload_finish(request, upload_id):
    """Turn a complete upload into an import job. Safe to call twice."""
    with transaction.atomic():
        upload = own_upload(request, upload_id, lock=True)
        if upload is None:
            return upload_gone()
        if upload.job_id is not None:
            return JsonResponse({"url": reverse("batch_job", kwargs={"job_id": upload.job_id})})
        if not upload.is_complete:
            return JsonResponse(upload_state(upload), status=409)
        if not os.path.exists(upload.path):
            # Already turned into a job that was then discarded, or cleaned up.
            upload.delete()
            return upload_gone()
        job = jobs.job_for_upload(upload)
    jobs.queue_upload_job(upload, job)
    return JsonResponse({"url": reverse("batch_job", kwargs={"job_id": job.pk})})
