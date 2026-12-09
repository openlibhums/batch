# Administrators' guide

For the people who install and run Janeway. It covers installing the
plugin, choosing how jobs run, every setting, large files, housekeeping and
what happens when a job fails.

- [Installing](#installing)
- [Who can use it](#who-can-use-it)
- [Choosing how jobs run](#choosing-how-jobs-run)
- [Settings](#settings)
- [Where files are kept](#where-files-are-kept)
- [Large uploads](#large-uploads)
- [Files too large to upload](#files-too-large-to-upload)
- [Watching the queue](#watching-the-queue)
- [Housekeeping](#housekeeping)
- [When a job fails](#when-a-job-fails)
- [Databases](#databases)
- [ROR data](#ror-data)

## Installing

Requires Janeway 1.8 (this is the `b-janeway-1.8` branch; for 1.9 and
later, use `main`). Install the plugin's requirements too: Janeway 1.8
doesn't include `openpyxl`.

```sh
pip install -r src/plugins/batch/requirements.txt
```

1. Put the plugin in `src/plugins/batch` (clone it there, or link to it).
2. Install it and run its migrations:

   ```sh
   cd src
   python manage.py install_plugins batch
   python manage.py migrate batch
   ```

3. Collect static files as you do for any plugin, so its stylesheet and
   upload script are served.
4. Choose how jobs run (below). With the default, cron, `install_plugins`
   has already added the crontab line.

The plugin uses openpyxl, BeautifulSoup, lxml, requests and python-crontab,
which Janeway already requires. Only the RQ job runner needs anything more
(`requirements.txt`: rq and redis).

Its pages are at `/plugins/batch-import-and-export/` on each journal, and
editors reach them through **Batch import and export** in the editor menu.

## Who can use it

- **Editors, journal managers and staff** can import, export and apply on
  their journal. Note that this includes the editor and editorial team
  imports, which can create accounts and give the editor role.
- **Staff** also see the job queue for all journals, the traceback of a
  failed job, and can cancel waiting jobs.
- **Superusers** also see **Import a file from the server**.

## Choosing how jobs run

Checking, applying and exporting run outside the web request (except with
the inline backend, for tests). Set `BATCH_JOB_BACKEND` to choose what runs
them.

### cron (the default)

No extra services. `manage.py batch_run_jobs` runs every minute from cron,
works through the waiting jobs and exits. Jobs start within a minute of
being queued.

`install_plugins batch` adds the line to the crontab of the user who runs
it, when the backend is cron and `/usr/bin/crontab` exists. It uses the
Python that ran the install, sends the runner's output to
`<BATCH_FILES_ROOT>/cron.log`, and doesn't add the line twice (a line from
an earlier install with a different command is replaced). Installing with
another backend removes the line.
If your install manages its crontab another way, or you install as a
different user from the one Janeway runs as, add it yourself:

```
* * * * * /path/to/venv/bin/python3 /path/to/janeway/src/manage.py batch_run_jobs >> /path/to/janeway/src/files/batch/cron.log 2>&1
```

`batch_run_jobs` stops taking new jobs after 50 seconds, so runs started a
minute apart rarely overlap; a job it has started is always finished.
Change the limit with `--max-seconds`. Overlapping runs are safe: each job
runs once, and no more than `BATCH_MAX_RUNNING` jobs run at the same time.

### rq

Jobs start at once. Needs Redis and a worker process.

```python
BATCH_JOB_BACKEND = "rq"
BATCH_REDIS_URL = "redis://localhost:6379/0"
```

```sh
pip install -r src/plugins/batch/requirements.txt
python manage.py batch_worker
```

Run `batch_worker` as a service alongside gunicorn (with systemd, say). It
runs an RQ worker on the `BATCH_RQ_QUEUE` queue. `--burst` makes it exit when
the queue is empty. If a `batch_run_jobs` line is left in the crontab from
before, it only does housekeeping: the worker runs the jobs. If Redis can't
be reached when a job is queued, the job
fails at once with a message saying the queue isn't available, and nothing
is changed.

### inline

```python
BATCH_JOB_BACKEND = "inline"
```

Runs each job inside the request that started it. For tests and local
development only: a large file will time out.

## Settings

All are optional, set in Janeway's Django settings.

| Setting | Default | What it does |
|---|---|---|
| `BATCH_JOB_BACKEND` | `"cron"` | `"cron"`, `"rq"` or `"inline"` (above). Any other value is an error. |
| `BATCH_REDIS_URL` | `"redis://localhost:6379/0"` | Redis, for the rq backend. |
| `BATCH_RQ_QUEUE` | `"janeway_batch"` | The RQ queue name. |
| `BATCH_MAX_UPLOAD_MB` | `1024` | The largest file that can be uploaded, in MB. Doesn't apply to server-folder imports. |
| `BATCH_MAX_UNZIPPED_MB` | `4096` | The largest total size of a zip's contents, in MB. |
| `BATCH_MAX_SHEET_MB` | `512` | The largest spreadsheet, in MB: a CSV's size, or an .xlsx's size once unpacked. |
| `BATCH_MAX_ROWS` | `200000` | The most rows read from one spreadsheet, or from all the spreadsheets in one zip. |
| `BATCH_MAX_CELLS` | `10000000` | The most cells read from one spreadsheet, or from all the spreadsheets in one zip, counting each row up to its last filled cell. With `BATCH_MAX_ROWS`, this keeps a small file from using all the server's memory. |
| `BATCH_MAX_FILES_GB` | `20` | The total size of batch files a journal can keep. Past it, uploads and exports are refused until jobs are discarded or their files expire. |
| `BATCH_CHUNK_MB` | `5` | The size of each piece the browser sends. Keep it under the web server's request limit. See [Large uploads](#large-uploads). |
| `BATCH_UNFINISHED_UPLOAD_HOURS` | `48` | Uploads left unfinished are deleted after this many hours. |
| `BATCH_MAX_UNFINISHED_UPLOADS` | `3` | Unfinished uploads kept per person and journal. Starting another deletes the oldest. |
| `BATCH_KEEP_DAYS` | `30` | Days after a job last finished that its files (upload, result and problems file) are kept. The job record stays. |
| `BATCH_MAX_RUNNING` | `2` | How many jobs cron runners run at once, across all runners. |
| `BATCH_STALE_MINUTES` | `15` | A running job whose heartbeat has stopped this long is marked as failed. Also how long a job can be left "Receiving the file" before housekeeping deals with it, and, with RQ, how long a job can wait before it's queued again. |
| `BATCH_MAX_RUN_HOURS` | `6` | A job running longer than this is failed even if it's still alive (stuck waiting on a lock, say), so it can't hold a running slot for ever. Also RQ's job timeout. |
| `BATCH_FILES_ROOT` | `BASE_DIR/files/batch` | Where job files and uploads are kept. |
| `BATCH_SERVER_FOLDER` | `<BATCH_FILES_ROOT>/server` | The folder superusers can import files from. |

Some limits are fixed, because no journal needs more and each keeps one
upload from using all the server's memory or time:

- 500 columns in a spreadsheet;
- 1,000,000 characters in a cell, and 100,000 in a field Janeway stores
  as HTML;
- 100 keywords on an article;
- 100,000 files in a zip;
- 32 MB of styles, or 2,000,000 pieces of shared text, in an .xlsx.

## Where files are kept

Under `BATCH_FILES_ROOT`:

| Path | Holds |
|---|---|
| `<job id>/` | One folder per job: the upload, the result, the problems file, and `progress.json`, whose modification time is the job's heartbeat. |
| `uploads/` | Chunked uploads being put together, as `<id>.part`. |
| `server/` | The default server folder (see below). |
| `runner-heartbeat` | Written each time `batch_run_jobs` runs, so the queue page can tell whether cron is running. |
| `housekeeping` | When housekeeping last ran. |
| `runner.log` | Output of the queue page's **Run waiting jobs now** button. |

The web server's user and the job runner's user both need to read and write
this folder. Galleys and images an import adds go into Janeway's usual
article files, not here.

## Large uploads

The import page sends files in pieces of `BATCH_CHUNK_MB`, so the web
server's request limit (nginx's `client_max_body_size`, say) only has to fit
one piece, not the whole file.

- A failed piece is retried, waiting longer each time. If the connection
  drops, the upload waits and carries on.
- If the web server refuses a piece as too large (413), the browser halves
  the piece size, down to 256 KB, and remembers that size for three days.
  On a flaky connection it also sends smaller pieces, for that upload only.
- If the page is closed, choosing the same file again resumes from where
  the server's copy ends.
- Pieces are put together in `<BATCH_FILES_ROOT>/uploads/`. When the last
  one arrives, the file is moved into a new job's folder and queued.

Without JavaScript, the form uploads the file in one request, and the web
server's request limit then caps its size.

## Files too large to upload

Superusers see **Import a file from the server** on the import page.

1. Copy the file into `BATCH_SERVER_FOLDER` (with scp or rsync, say).
   Subfolders are fine.
2. Give its path inside that folder. The box suggests the files it finds,
   newest first.

Only files inside that folder can be chosen. `../` and links that lead
outside it are refused, both when the job is started and again when it
runs. The job copies the file into its own folder before checking it, so
the request returns at once, the original is never changed or removed, and
editing the original later can't change what was checked.
`BATCH_MAX_UPLOAD_MB` doesn't apply, but the zip's contents must still be
within `BATCH_MAX_UNZIPPED_MB`, and each spreadsheet within
`BATCH_MAX_SHEET_MB`. Raise those if you need to.

## Watching the queue

Staff see a link to the **job queue** on the plugin's start page, at
`/plugins/batch-import-and-export/queue/`. It shows every journal's jobs:

- the waiting and running jobs, with each waiting job's place in the queue
  and how long it has waited, and each running job's progress;
- the 50 most recently finished jobs, with how long each took;
- with cron, when `batch_run_jobs` last ran, and a warning if it hasn't run
  for three minutes; with RQ, whether Redis can be reached and how many
  workers are listening;
- a warning when the oldest waiting job has waited more than five minutes.

Waiting jobs can be cancelled there. The page refreshes itself every 10
seconds.

When `DEBUG` is on (and the backend isn't inline), the page also has a
**Run waiting jobs now** button, for development installs without cron or
a worker. It starts `manage.py batch_run_jobs` as a separate process, so
jobs never run inside a web request. Its output goes to
`<BATCH_FILES_ROOT>/runner.log`.

## Housekeeping

Housekeeping runs each time cron runs `batch_run_jobs`. With RQ, it runs
after jobs, and `batch_worker` starts `manage.py batch_housekeeping --every
10` as a separate process so it also runs while the worker is idle. (A
thread in the worker could hang the jobs RQ forks.) Run
`manage.py batch_housekeeping` on its own to do it once. It:

- marks running jobs as failed when their heartbeat has stopped for
  `BATCH_STALE_MINUTES`, or when they have run for `BATCH_MAX_RUN_HOURS`;
- deals with import jobs left "Receiving the file" for `BATCH_STALE_MINUTES`
  (a request that stopped part-way): queues them if their file arrived, and
  fails them if it didn't;
- deletes the files of jobs that finished more than `BATCH_KEEP_DAYS` ago,
  keeping the job records (marked `files_purged`, and no longer counted in
  `BATCH_MAX_FILES_GB`). A checked import whose file has gone can't be
  applied; its page says to upload the file again;
- deletes uploads left unfinished for `BATCH_UNFINISHED_UPLOAD_HOURS`;
- with RQ, queues again any job that has waited longer than
  `BATCH_STALE_MINUTES` and that Redis no longer has (after Redis was
  flushed or restarted, say).

A running job touches its heartbeat every 30 seconds, even while it waits
on the database or reads one very large file, so only a job whose runner
has really stopped is caught.

Editors can discard a checked import that wasn't applied, and an export.
Applied imports can't be discarded, so the job list keeps a record of every
change made.

## When a job fails

The editor sees a plain message. Staff also see the traceback on the job
page ("Technical details"), and it is logged.

An apply is a single transaction, and the job records that it was applied
inside that same transaction. So:

- a job that failed before its changes were committed says nothing was
  changed, and offers **Try applying again**;
- a job that failed after its changes were committed (while writing the
  download with Janeway IDs, say) shows as Applied, with a message saying
  the changes were saved, and never claims that nothing changed.

Files written during a failed apply (galleys, images) are removed, except
any file another user saved in the meantime.

A job whose runner died part-way (a restart, an out-of-memory kill) is
caught by housekeeping after `BATCH_STALE_MINUTES` and reported the same
way. A run whose job was failed as stuck in the meantime, or discarded,
can't commit anything, so a job is never applied twice.

Applies to the same journal take turns. The second re-checks after the
first has committed, so it sees the first one's changes and new articles,
and stops for the editor to look if its preview has changed.

Other messages an editor may see:

| Message | Cause |
|---|---|
| The file you uploaded is no longer on the server | The job's upload was deleted (by housekeeping, or by hand) before the job ran. |
| The file never finished arriving on the server | A job left "Receiving the file" whose file never arrived. |
| The file is no longer in the server folder | A server-folder import whose file was moved or deleted before the job ran, or which now leads outside the folder. |
| The job couldn't be started because the job queue isn't available | The rq backend couldn't reach Redis. |
| This job stopped without finishing | Its runner stopped, or it ran past `BATCH_MAX_RUN_HOURS`. |
| This job was cancelled by an administrator before it started | Cancelled from the queue page. |

Galley text is indexed for search after the job is marked as applied, when
`ENABLE_FULL_TEXT_SEARCH` is on. A failure there is logged and doesn't
change what the job reports.

## Databases

Postgres is recommended.

- `BATCH_MAX_RUNNING` is exact on Postgres, where runners take an advisory
  lock to count running jobs. Elsewhere, two runners starting together can
  go one over it.
- On MySQL and MariaDB versions without `SKIP LOCKED`, overlapping cron
  runners don't skip past each other's jobs, but a job is still only ever
  run once.
- Applies to one journal take turns. On Postgres they use an advisory lock;
  elsewhere they lock a row in the plugin's own `batch_journallock` table.
  Neither holds up anything but other batch applies.

## ROR data

The `Author ROR` column links authors to organisations in Janeway's ROR
data, which must be loaded first:

```sh
python manage.py import_ror_data
```

A ROR ID that isn't in that data is a problem in the check, with a message
asking the editor to check the ID or ask you to update the data.
