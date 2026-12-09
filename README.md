# Batch Import and Export

A Janeway plugin for adding, updating and exporting a journal's articles
with a spreadsheet: their metadata, their authors and their galleys. It
replaces the CSV import, export and update tool in the old imports plugin,
and reads the same format, so files made for that tool still work.

It is for journal editors and managers moving content in bulk: loading a
back catalogue, fixing metadata across many articles at once, or adding a
new issue's galleys. It also imports editorial team members, reviewers,
editors, contacts, past peer reviews, article images and JATS XML, and
makes batch changes: one change, such as a new section or licence, to many
articles at once.

Requires Janeway 1.8.

This is the Janeway 1.8 branch (`b-janeway-1.8`). For Janeway 1.9 and
later, use `main`. The two differ only where Janeway does:

- **Contacts** are the journal's contact page entries, each with its own
  name, email and role (Janeway 1.8 has no contact accounts). The contacts
  import matches them by email and doesn't create accounts.
- **Answers to deleted custom fields** are exported as "Deleted field",
  since Janeway 1.8 doesn't keep the field's name.
- The plugin brings its own htmx script tag and needs `openpyxl`, which
  Janeway 1.8 doesn't include.

Migration names are the same on both branches, so when you upgrade Janeway
to 1.9, switch the plugin to `main` and run `migrate batch`.

## What it does

- **Checks before it changes anything.** An upload is compared with the
  journal first. You see every change (old value and new value) and every
  problem, by row and column, and then decide whether to apply it.
- **Applies everything or nothing.** An apply is one database transaction.
  If anything fails, nothing changes, and any files written along the way
  are removed.
- **Never adds an article twice by accident.** A Janeway ID that doesn't
  exist is a problem, not a new article. New articles have a blank Janeway
  ID, and the file you download afterwards has their real IDs. Applying the
  same file twice doesn't add its new articles twice.
- **Works in the background.** Checking, applying and exporting run in a
  job runner, not in the web request, so large files don't time out.
  Uploads go up in pieces and carry on if the connection drops.
- **Reads XLSX, CSV and zips.** A zip can carry galley files, and several
  spreadsheets.
- **Makes batch changes.** Filter the articles, pick a change (section,
  licence, issue, keywords, language, peer reviewed, publication date,
  rights, competing interests or a custom field) and confirm it. It runs as
  a job, all or nothing, and lists every article's old and new value.

## How it works

1. **Get a spreadsheet.** Export the articles you want to change, or
   download the template to add new ones. There is also a sample zip that
   shows how galleys are laid out.
2. **Edit it.** One row per article, with its first author. Further authors
   go on the rows below. A blank cell leaves a field as it is, and
   `[clear]` empties it.
3. **Upload it.** Janeway reads the file and works out what it would do.
4. **Look at the preview.** The job page sorts the articles into tabs:

   | Tab | Shows |
   |---|---|
   | Problems | Articles that can't be imported until something is fixed |
   | Warnings | Articles with something worth checking, which won't stop the import |
   | New articles | Articles the file would add |
   | Updates | Existing articles the file would change, with each change |
   | Unchanged | Articles that already match the file |
   | All | Everything |

   If there are problems, download your file with each problem marked on
   its cell, fix it and upload it again.
5. **Apply.** Janeway checks the file once more against the journal as it
   is at that moment. If anything changed since the preview, nothing is
   applied and you see the new preview. Otherwise every change is saved
   together.
6. **Download the result.** It has the Janeway IDs of the new articles, so
   further edits update them rather than adding them again.

## Installing

Put the plugin in `src/plugins/batch`, then:

```sh
pip install -r src/plugins/batch/requirements.txt
cd src
python manage.py install_plugins batch
python manage.py migrate batch
```

By default, jobs are run by `manage.py batch_run_jobs` from cron, and
installing the plugin adds that line to the crontab. Redis and RQ are
supported too. See the [administrators' guide](docs/administrators-guide.md).

Editors find the plugin under **Batch import and export** in the editor
menu.

## Documentation

- [Editors' guide](docs/editors-guide.md): the workflow, the spreadsheet,
  authors, issues, galleys and zips, and preparing a file.
- [Columns](docs/columns.md): every column, what goes in it and whether it
  can be cleared.
- [Problems and warnings](docs/problems-and-warnings.md): what each message
  means and how to fix it.
- [Other imports](docs/other-imports.md): editorial team, reviewers,
  editors, contacts, peer reviews, article images and JATS XML.
- [Batch changes](docs/batch-changes.md): one change to many articles at
  once, without a spreadsheet.
- [Administrators' guide](docs/administrators-guide.md): installing, job
  runners, settings, large files, housekeeping and failures.
- [Developers' guide](docs/developers-guide.md): how the code fits
  together, how to add a column or an import, and running the tests.
