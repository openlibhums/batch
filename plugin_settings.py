import os
import sys

from django.conf import settings

from utils import plugins
from utils.logger import get_logger

logger = get_logger(__name__)

PLUGIN_NAME = "Batch Import and Export"
DISPLAY_NAME = "Batch Import and Export"
DESCRIPTION = (
    "Import, update and export article metadata, authors and galleys "
    "with a spreadsheet. Files are checked before anything changes, and "
    "the work runs in the background."
)
AUTHOR = "Open Library of Humanities"
VERSION = "0.1"
SHORT_NAME = "batch"
MANAGER_URL = "batch_index"
JANEWAY_VERSION = "1.8.0"
IS_WORKFLOW_PLUGIN = False

# The cron runner picks up queued jobs every minute.
CRON_TASK = "batch_run_jobs"


class BatchPlugin(plugins.Plugin):
    plugin_name = PLUGIN_NAME
    display_name = DISPLAY_NAME
    description = DESCRIPTION
    author = AUTHOR
    short_name = SHORT_NAME
    manager_url = MANAGER_URL
    version = VERSION
    janeway_version = JANEWAY_VERSION
    is_workflow_plugin = IS_WORKFLOW_PLUGIN


def install():
    BatchPlugin.install()
    from plugins.batch import conf

    if conf.backend() == conf.BACKEND_CRON:
        install_cron()
    else:
        # Switched to RQ (or inline): the worker runs the jobs now.
        remove_cron()


def cron_job_name():
    """A crontab comment unique to this Janeway install and plugin."""
    project_slug = settings.PROJECT_DIR.replace("/", "_")
    return "{}_janeway_{}".format(project_slug, CRON_TASK)


def install_cron(action=""):
    """Add the job runner to the user's crontab, once.

    Idempotent (keyed on a unique comment) and a no-op where crontab is
    unavailable or during tests, so a developer's crontab is never touched.
    """
    if settings.IN_TEST_RUNNER:
        return

    try:
        import crontab
    except ImportError:
        logger.warning("crontab module not installed; skipping cron install.")
        return

    if not os.path.isfile("/usr/bin/crontab"):
        logger.warning("/usr/bin/crontab not found; skipping cron install.")
        return

    tab = crontab.CronTab(user=True)
    name = cron_job_name()
    command = cron_command()

    existing = [job for job in tab if job.comment == name]
    if existing and all(job.command == command for job in existing):
        logger.info("Batch cron job already exists.")
        if action == "test":
            print(tab.render())
        return
    for job in existing:
        # An older line (say, one written without the virtualenv's Python):
        # replaced, not left to fail every minute.
        tab.remove(job)

    # Every minute, written out in full so python-crontab can read it back.
    tab.new(command, comment=name).setall("* * * * *")

    if action == "test":
        print(tab.render())
    else:
        tab.write()


def cron_command():
    """The runner, with the Python running this install (the virtualenv's,
    whether or not it was activated), and its errors kept in a log file
    rather than mailed or lost."""
    from plugins.batch import conf

    return "{python} {base}/manage.py {task} >> {log} 2>&1".format(
        python=sys.executable, base=settings.BASE_DIR, task=CRON_TASK,
        log=os.path.join(conf.jobs_root(), "cron.log"),
    )


def remove_cron():
    """Take the runner out of the crontab, if it's there."""
    if settings.IN_TEST_RUNNER:
        return
    try:
        import crontab
    except ImportError:
        return
    if not os.path.isfile("/usr/bin/crontab"):
        return
    tab = crontab.CronTab(user=True)
    existing = [job for job in tab if job.comment == cron_job_name()]
    if existing:
        for job in existing:
            tab.remove(job)
        tab.write()


def hook_registry():
    return {
        "journal_editor_nav_block": {
            "module": "plugins.batch.hooks",
            "function": "nav_hook",
        },
    }
