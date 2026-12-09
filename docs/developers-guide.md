# Developers' guide

How the plugin's code fits together, how to extend it, and how to run its
tests.

- [The idea](#the-idea)
- [Modules](#modules)
- [An article import, end to end](#an-article-import-end-to-end)
- [Plans](#plans)
- [Applying](#applying)
- [Jobs](#jobs)
- [The other imports](#the-other-imports)
- [JATS](#jats)
- [Adding a column](#adding-a-column)
- [Adding an import type](#adding-an-import-type)
- [Running the tests](#running-the-tests)

## The idea

Everything rests on one rule: **work out what would happen, show it, and
only then do it, all at once.**

1. Reading a file never raises. Whatever is wrong is collected as problems
   in plain words.
2. Checking builds a plan: for each article, the changes it would make, the
   problems that stop it, the warnings, and a list of operations that would
   make the changes. Checking never writes to the database.
3. Applying builds the plan again, inside one transaction, with the journal
   and the articles locked. If the new plan differs from the one the user
   saw, nothing happens. Otherwise the operations run and commit together.

The spreadsheet format is defined once, in `schema.py`. The export, the
template, the import and the column help all come from it, so an export can
always be imported again unchanged.

## Modules

| Module | What it does |
|---|---|
| `schema.py` | Every column: heading, group (article or author), kind of value, help, example, whether it can be cleared, whether it's read-only. `columns(journal)` adds the journal's custom fields. |
| `spreadsheets.py` | Reading XLSX, CSV and zips (one spreadsheet or several) into a `Workbook` of `Sheet`s of `Row`s; the UTF-8 check; Excel error cells, unsaved formulas (read from the sheet's XML: an `<f>` cell without a saved value), far rows and size limits; writing XLSX and CSV. Raises csv's field limit only while reading (`csv_cell_limit`), since it's process-wide. |
| `layout.py` | The old imports plugin's rules for rows. `convert()` runs on every article upload before the check: blank-ID rows with a title become new articles (`new-1`, ...), rows below with an author name become further authors, PDF URI becomes PDF galley, and formula leftovers are blanked with warnings. |
| `values.py` | Parsing cells (numbers, dates, Y/N, DOIs, ORCIDs, ROR IDs, keywords, choices), with plain-language messages. Raises `Invalid`. A date given without a time is a `DateOnly` (a `datetime` subclass at noon), which `same_moment` compares by day. |
| `planner.py` | `build_plan()`: what an upload would change, with every problem and warning. Never writes. |
| `applier.py` | `apply()`: re-plans under locks and runs the plan's operations in one transaction. |
| `exporter.py` | The export, the template and the instructions sheet. Article selection by scope and stage. |
| `samples.py` | The sample zip offered with the templates. |
| `records.py` | The other imports (editorial team, reviewers, editors, contacts, peer reviews, article images): their columns, planning and applying. |
| `jats.py` | Turns JATS XML into article rows, which then go through the article planner. |
| `bulk.py` | Batch changes: choosing articles, the `Action`s (one per kind of change) and `run()`, which makes a change in one transaction. |
| `locks.py` | `lock_journal()`: the per-journal lock applies and batch changes take, so they run one at a time. |
| `jobs.py` | Jobs: creating, queuing and running them (cron, RQ, inline), progress and heartbeat, the problems file, the result file, and housekeeping. |
| `models.py` | `Job`, `JobItem` (what an import or batch change does to one article or row), `ChunkedUpload` and `JournalLock`. |
| `conf.py` | Settings and their defaults. |
| `views.py`, `forms.py`, `urls.py`, `templates/batch/` | The pages: start page, import, export, batch changes, job, queue, chunked upload endpoints and downloads. |
| `templatetags/batch_tags.py` | Template helpers for the job page. |
| `static/batch/` | Stylesheet, the chunked uploader, the drop area, and the double-submit guard. |
| `management/commands/` | `batch_run_jobs` (cron) and `batch_worker` (RQ). |
| `plugin_settings.py`, `hooks.py` | Plugin registration, the crontab line, and the editor menu link. |

## An article import, end to end

```
upload ─► spreadsheets.read_upload ─► layout.convert ─► planner.build_plan ─► JobItems
                                                                              │
                                                              user presses Apply
                                                                              │
            read again ─► layout.convert ─► applier.apply (build_plan again, compare, run ops)
```

1. The browser sends the file in pieces to `upload/`, `upload/<id>/chunk/`
   and `upload/<id>/finish/` (`views.upload_start`, `upload_chunk`,
   `upload_finish`). Finishing creates a `Job` in the `preparing` state,
   moves the file into the job's folder after that transaction commits, and
   queues the job. A plain form post goes through `jobs.start_import`
   instead; a superuser's server-folder import through
   `jobs.start_server_import`, which copies the file when the job runs.
2. A runner claims the job and calls `jobs.check`. It reads the file with
   `spreadsheets.read_upload` (or `jats.read_upload`), runs
   `layout.convert` for article imports, and calls `planner.build_plan`.
3. `jobs.save_plan` stores one `JobItem` per article (its changes, problems
   and warnings), the summary counts, the file problems, and the plan's
   fingerprint in `Job.plan_hash`. If there are problems,
   `write_problems_file` writes a copy of the sheet as uploaded (from
   `workbook.original_sheets`, not the converted rows) with each problem
   marked.
4. The job page shows the items in tabs (`views.SHOW_CHOICES`).
5. Apply (`views.job_apply`, then `jobs.start_apply`) moves the job to the
   apply step in one conditional update, so a double click can't queue it
   twice. The runner calls `jobs.apply`, which reads the file again and
   calls `applier.apply` with the stored fingerprint.
6. After a successful apply, `write_result_file` exports the articles that
   were added or changed, and galley text is indexed for search.

## Plans

`planner.build_plan(journal, workbook, user=None, progress=None, lock=False)`
returns a `Plan`:

- `items`: one `ArticlePlan` per article, in file order;
- `file_problems` and `file_warnings`: about the file as a whole;
- `new_issues` and `new_sections`: what applying would create, shared by
  every article that names them.

An `ArticlePlan` has:

- `key`: the Janeway ID (an int), a `new-…` label, or the raw text of a
  bad key;
- `article`: the existing `Article`, or None;
- `row` and `other_rows`: its first row and the rows after it;
  `author_rows`: the rows with anything in an author column;
- `changes`: `Change(group, field, old, new)`, for the preview;
- `problems` and `warnings`: dicts with message, sheet, row and column;
- `ops`: callables `op(ctx, article)` that make the changes;
- `create_values`: title, section and stage for a new article.

Its `action` is derived: `error` if it has problems, `create` if it is new,
`update` if it has changes, otherwise `unchanged`.

`build_plan` runs `check_headers`, `check_journal_code`, then
`PlanContext.collect_items` to group rows into articles, then
`plan_article` for each (text fields, choices, keywords, dates, numbers,
issue, DOI, custom fields, galleys, then authors), and finally
`check_across_items` for things that involve several articles: DOIs given
twice or swapped, and new articles with the same title as each other or as
an existing article.

`Plan.fingerprint()` is a SHA-256 of each item's key, action and changes,
plus the existing articles a new one shares its title with. It is what the
apply compares.

Each comparison is made against the value as Janeway would store it
(`as_stored` runs the field's bleach cleaning), ignoring whitespace
differences spreadsheets introduce (`same_text`), so re-importing an export
always shows no change.

## Applying

`applier.apply(journal, workbook, user, expected_fingerprint, progress=None,
before_commit=None)`:

1. Opens a transaction and takes the journal's batch lock
   (`locks.lock_journal`), so applies to one journal take turns. New
   articles have no row to lock, so without this two jobs with the same new
   rows could both pass the check before either commits. On Postgres it's
   an advisory lock; elsewhere a row of the plugin's `JournalLock` table.
   Either way it holds up only other batch applies, not submissions or
   other writes that point at the journal, as locking the journal's own row
   did.
2. Calls `build_plan(..., lock=True)`, which also locks the existing
   articles with `select_for_update`, in primary key order so two applies
   can't deadlock.
3. Raises `ProblemsFound` if the plan now has problems, or `PlanChanged` if
   its fingerprint differs. Either way nothing has changed, and
   `jobs.apply_workbook` saves the new plan and puts the job back to the
   check step with a message.
4. Creates each new article (`create_article`), runs each item's ops with
   an `ApplyContext`, and saves the article.
5. Calls `before_commit` as the transaction's last statement. The job uses
   it to record `Job.applied`, but only if this run still owns the job
   (`state=running` and the same `started`). Otherwise it raises
   `Superseded` and the whole transaction rolls back.

`ApplyContext` creates sections and issues once and shares them, extracts
zip members to temporary files (`member_file`), adds and replaces galleys
and galley images, and applies authors (`apply_authors`). Before writing
into an article's folder it notes the folder's contents (`watch`), so
`forget_written_files` can remove whatever the import wrote if the
transaction rolls back.

## Jobs

A `Job` has a kind (`import`, `export` or `bulk`), a step (`check`,
`apply`, `export` or `bulk`) and a state:

```
preparing ─► queued ─► running ─► done
                          │
                          └────► failed
```

- `preparing`: the file isn't in place yet. Runners only claim `queued`
  jobs, so a half-arrived file is never read. `enqueue()` moves a job from
  `preparing` to `queued` in one conditional update.
- `queued` to `running`: `claim()` is a conditional update on
  `state=queued`, so a job runs once however many runners try.
- An import goes through the check step to `done`. `start_apply` then sets
  `step=apply, state=queued`, from either a done check or a failed apply
  that never committed (`applied` is null).
- `PlanChanged` or `ProblemsFound` during an apply set the step back to
  `check`, and the job ends `done` with the new plan.
- A batch change has one step, `bulk`, which makes the change: there is
  no check, because the editor confirmed it on the page. Its `applied` is
  recorded in the same transaction as its changes, as an apply's is.
- An apply or batch change that fails after `applied` was recorded ends
  `done`, with a message saying the changes were saved.
- Other ways to `failed`: a `preparing` job whose file never arrived
  (housekeeping), a `queued` or `preparing` job cancelled from the queue
  page or queued while Redis was down, and a `running` job whose heartbeat
  stopped. A stopped apply that had committed ends `done` instead.

`Job.status()` turns kind, step and state into the phrase the user sees
("Waiting to be checked", "Ready to apply", and so on).

`run_claimed` runs the step inside a `Heartbeat`, which touches the job's
`progress.json` every 30 seconds; progress itself is written to that file
rather than the database, because the apply's database writes are invisible
until it commits. `save_result` writes the result with a conditional update
on `started`, so a run that was superseded (failed as stale and run again,
or discarded) never overwrites a later run or re-creates a deleted job.

Runners:

- **cron**: `batch_run_jobs` calls `run_queue`, which records the runner's
  heartbeat, runs housekeeping, then claims jobs with `claim_next()` until
  the queue is empty or `--max-seconds` pass. `claim_next` counts running
  jobs against `BATCH_MAX_RUNNING`, under a Postgres advisory lock where
  available, and uses `SKIP LOCKED` where the database has it.
- **rq**: `dispatch` queues `plugins.batch.jobs.run_job` after the
  transaction commits, with the RQ job id `batch-job-<id>`. `batch_worker`
  runs an RQ worker plus a housekeeping thread.
- **inline**: `dispatch` calls `run_job` directly.

Housekeeping (`jobs.housekeeping`) fails stale jobs, recovers jobs left in
`preparing`, purges old files and abandoned uploads, and with RQ re-queues
jobs Redis has lost.

## The other imports

`records.py` is a small framework of its own, parallel to the planner and
applier.

- A `Kind` describes an import: its code (used in the URL), title,
  description, columns (`Col`), the nouns for its items, a sample row for
  its template, whether it takes a zip (`zip_allowed`, which only changes
  the upload page's wording) and whether it offers password emails
  (`reset_option`). `register()` adds it to `KINDS`.
- Headings are matched with `header_key`, which ignores case and anything
  that isn't a letter or digit. Each `Col` can have aliases for the old
  templates' names.
- `build_plan(kind, journal, workbook, ...)` checks required columns, then
  calls the kind's planner from `PLANNERS` for each non-blank row with a
  `Context` and a `RecordPlan`. A planner fills in the item's key, title,
  changes, problems, warnings and `ops`, callables `op(ctx)`.
- Helpers: `required`, `read_email`, `read_date`, `once_per_file`,
  `plan_person` (find or plan an account, returning a callable that gets it
  at apply time) and `find_article` (by `id`, `doi` or `pub-id`).
- `apply(...)` follows the article applier: journal lock, plan again,
  compare fingerprints, run ops, `before_commit`. For article images it
  first downloads every image outside the transaction (`plan.prepare`,
  `download_images`), so a broken link stops the apply before anything is
  saved. Password emails are sent with `transaction.on_commit`, only for
  accounts the import created, when the upload asked for them.

The views need nothing per kind: `import/<import_type>/` and
`template/<import_type>.csv` look the kind up, and the start page lists
`KINDS`.

## JATS

`jats.read_upload` wraps a single XML file in a zip, parses each XML file
with BeautifulSoup (`parse`), and writes one row per author into a
`Workbook` with the article columns in `HEADERS`, then runs
`layout.convert`. From there it is an ordinary article import. An article
whose DOI is already in the journal gets its Janeway ID filled in
(`existing_article`), so it is updated. New articles get the stage chosen
on the upload page (`options["stage"]`, Published by default).

## Batch changes

`views.bulk_select` lists the articles `bulk.select_articles` finds for the
filters (`BulkFilterForm`, sent by GET). `bulk_confirm` validates the
`BulkActionForm`, which holds every action's fields, works out the article
IDs (the ticked ones, through `chosen_ids`, or every match) and keeps the
job's options in the session under a token. `bulk_start` turns the token
into a job with `jobs.start_bulk`; a second click with the same token goes
to the same job.

`jobs.bulk_change` calls `bulk.run` with the journal lock taken first, and
records the `JobItem`s and `applied` just before the commit. `run` locks
the articles in chunks of 500, asks the action to `change()` each one and
saves the fields it names. An action raises `Skip` for an article it can't
change (listed, the others still change) and `ActionUnavailable` from
`prepare()` when the change can't be made at all (the job fails and nothing
changes).

To add a kind of change, subclass `bulk.Action` and add it to `ACTIONS`:

- `key`, `label`, and `fields(journal)`: its form fields. Their names share
  one form with every other action's, so make them unique.
- `options(journal, cleaned)`: the job options, as JSON. Raise
  `forms.ValidationError({field: message})` if something's missing.
- `prepare(journal, options)`: look up what the change needs, once.
- `describe` and `notes`: the words on the confirmation and job pages.
- `change(article, prepared)`: returns `([(field, old, new)], [fields to
  save])`, both empty if the article already matches.

## Adding a column

1. **Define it** in `schema.py`. Add a `Column` to the right list:
   `ARTICLE_COLUMNS`, `AUTHOR_COLUMNS` or `PUBLICATION_COLUMNS` only if the
   old imports plugin had it; otherwise `EXTRA_ARTICLE_COLUMNS` or
   `EXTRA_AUTHOR_COLUMNS`, so the old columns keep their order. Choose its
   kind (it decides how `values.read` parses it and what the template's
   drop-down holds), help text, example, and whether it is `clearable` or
   `read_only`. For a `CHOICE` column, add its list to
   `spreadsheets.choice_lists`.
2. **Plan it** in `planner.py`. For a simple article field, adding it to
   `TEXT_FIELDS`, `DATE_FIELDS` or `NUMBER_FIELDS` is enough. Otherwise,
   read it with `read_cell(context, item, header)` (None means blank,
   `CLEAR` means `[clear]`, and an invalid value has already become a
   problem), compare it with the stored value, and call
   `item.add_change(header, old, new, op)` with an `op(ctx, article)` that
   makes the change. Author columns go in `plan_author_fields`, with the
   change applied in `ApplyContext.apply_authors`.
3. **Export it** in `exporter.article_data` (article columns) or
   `exporter.author_rows` (author columns), writing it the way the import
   reads it.
4. **Test a round trip**: export, import unchanged, and expect no changes.
   `RoundTripTests` in `tests/test_batch.py` is the place.

If the column changes what a row is (as Janeway ID, Article title, Author
surname and Author ID do), look at `layout.convert` and `layout.DECIDING`
too.

## Adding an import type

1. In `records.py`, define a code constant and `register(Kind(...))` with
   its columns, nouns and a sample row.
2. Write a planner, `plan_thing(context, item)`. Read cells with
   `context.value(item.row, header)` or the helpers, set `item.key` to
   something that identifies the row (used in the fingerprint), add
   changes, problems and warnings, and append an `op(ctx)` that makes the
   change. Leave `ops` empty when nothing would change.
3. Add it to `PLANNERS`.
4. If applying needs anything prepared outside the transaction (like
   downloads), follow how `IMAGES` uses `plan.prepare` in `records.apply`.
5. Add tests in `tests/test_records.py`.

The URL, upload page, template download, job page and start page pick the
new kind up from `KINDS`. Its code must match `[a-z_]+`.

## Running the tests

From the Janeway checkout the plugin is installed in:

```sh
cd src
python manage.py test plugins.batch -t .
```

Use the Python in Janeway's virtualenv (for example
`../venv/bin/python manage.py test plugins.batch -t .`).

The tests are in `tests/test_batch.py` (reading, layout, planning,
applying, round trips, runners, views, chunked uploads, server-folder
imports, several spreadsheets, safety), `tests/test_records.py` (the
other imports), `tests/test_jats.py`, `tests/test_bulk.py` (batch
changes), and regression tests from the
reviews: `test_review_fixes.py`, `test_records_fixes.py`,
`test_round2_core.py`, `test_round2_jobs.py` and `test_round2_records.py`.
The RQ tests need `rq`, `redis` and `fakeredis`: `pip install -r src/plugins/batch/requirements-test.txt`. `BatchTestCase` runs jobs inline and points
`BATCH_FILES_ROOT` at a temporary folder; a few runner tests switch to the
cron backend. Installing the crontab line is skipped while tests run.
