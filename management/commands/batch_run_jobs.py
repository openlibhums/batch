from django.core.management.base import BaseCommand

from plugins.batch import jobs


class Command(BaseCommand):
    help = (
        "Run queued batch import and export jobs. The cron backend runs this "
        "every minute; it keeps taking jobs until the queue is empty or its "
        "time is up, then exits."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--max-seconds",
            type=int,
            default=50,
            help="Stop taking new jobs after this many seconds (default 50), "
            "so runs started a minute apart rarely overlap. A job that is "
            "already running is always finished.",
        )

    def handle(self, *args, **options):
        from plugins.batch import conf

        if conf.backend() == conf.BACKEND_RQ:
            # The RQ worker runs the jobs. A crontab line left from before
            # the switch only keeps house.
            jobs.housekeeping(force=True)
            return
        ran = jobs.run_queue(options["max_seconds"])
        if ran and options["verbosity"] > 1:
            self.stdout.write("Ran {} batch job(s).".format(ran))
