from django.core.management.base import BaseCommand
from django.db import connections

from plugins.batch import conf, jobs


class Command(BaseCommand):
    help = (
        "Run an RQ worker for batch import and export jobs, for installs with "
        "BATCH_JOB_BACKEND = \"rq\". Run it as a service alongside gunicorn."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--burst",
            action="store_true",
            help="Exit when the queue is empty instead of waiting for jobs.",
        )

    def start_housekeeping(self):
        """Housekeeping also runs after each job, but an idle worker would
        otherwise never re-queue a job lost from Redis or fail a stuck one.
        It runs every few minutes in a process of its own: a thread here
        would be running when RQ forks each job's process, and a fork taken
        while another thread holds a lock can hang."""
        import atexit
        import subprocess
        import sys

        from django.conf import settings

        process = subprocess.Popen([
            sys.executable, "{}/manage.py".format(settings.BASE_DIR), "batch_housekeeping",
            "--every", str(jobs.HOUSEKEEPING_MINUTES),
        ])
        atexit.register(process.terminate)
        return process

    def handle(self, *args, **options):
        from rq import Worker

        if conf.backend() != conf.BACKEND_RQ:
            self.stderr.write(
                "BATCH_JOB_BACKEND is \"{}\", so jobs aren't sent to Redis. Set it "
                "to \"rq\" to use this worker.".format(conf.backend())
            )
        jobs.housekeeping(force=True)
        # RQ forks a process for each job. A database connection opened
        # here would be shared by every child, so one child dying mid-
        # transaction could leave the next one inside it. Close it: each
        # child opens its own.
        connections.close_all()
        self.start_housekeeping()
        queue = jobs.rq_queue()
        worker = Worker([queue], connection=queue.connection)
        worker.work(burst=options["burst"], with_scheduler=False)
