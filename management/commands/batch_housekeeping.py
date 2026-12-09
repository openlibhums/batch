import os
import time

from django.core.management.base import BaseCommand
from django.db import connections

from plugins.batch import jobs


class Command(BaseCommand):
    help = (
        "Batch housekeeping: fail stuck jobs, recover unfinished ones, delete "
        "old files and re-queue jobs lost from Redis. batch_worker runs it "
        "every few minutes; run it on its own to do it once."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--every",
            type=int,
            default=0,
            help="Keep running, every this many minutes. Without it, run once.",
        )

    def handle(self, *args, **options):
        parent = os.getppid()
        while True:
            try:
                jobs.housekeeping(force=True)
            except Exception:
                jobs.logger.exception("Batch housekeeping failed")
            finally:
                connections.close_all()
            if not options["every"]:
                return
            time.sleep(options["every"] * 60)
            if os.getppid() != parent:
                # The worker that started it has gone (killed outright, so
                # its exit handler never ran): don't run on without it.
                return
