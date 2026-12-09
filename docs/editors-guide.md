# Editors' guide

This guide is for journal editors and managers who add or update articles
with a spreadsheet. For what goes in each column, see [Columns](columns.md).
For what each message on the job page means, see
[Problems and warnings](problems-and-warnings.md).

- [Who can use it](#who-can-use-it)
- [The steps](#the-steps)
- [Where a job stands](#where-a-job-stands)
- [The spreadsheet](#the-spreadsheet)
- [Adding and updating](#adding-and-updating)
- [Blank cells and \[clear\]](#blank-cells-and-clear)
- [Authors](#authors)
- [Affiliations and ROR](#affiliations-and-ror)
- [Issues](#issues)
- [Sections, licences and stages](#sections-licences-and-stages)
- [Galleys and zips](#galleys-and-zips)
- [Several spreadsheets in one zip](#several-spreadsheets-in-one-zip)
- [How rows are read](#how-rows-are-read)
- [Preparing a spreadsheet](#preparing-a-spreadsheet)
- [Exporting](#exporting)
- [Differences from the old imports plugin](#differences-from-the-old-imports-plugin)

## Who can use it

Editors, journal managers and staff see **Batch import and export** in the
editor menu. Everyone works on the journal they are in: jobs, exports and
imports belong to one journal.

## The steps

1. **Get a spreadsheet.**
   - To change existing articles, choose **Export articles** and pick which
     ones: all of them, the published ones, the ones in progress, one
     issue, or particular Janeway IDs. You can also limit the export to one
     workflow stage. Tick **Include galley files** to get the galleys as
     well (the export is then a zip).
   - To add new articles, download the **template** (Excel or CSV) from the
     start page.
   - The **sample zip** beside the templates adds three articles: one with a
     PDF, one with an XML galley and two figures, and one with an HTML
     galley and an image. Use it as a model for a zip with galleys.
2. **Edit the spreadsheet.** In the Excel template and exports, hover over a
   column heading to see what goes in it. Columns with a fixed list of
   values (sections, licences, languages, stages, countries, Y/N) have
   drop-downs.
3. **Upload it** on **Import articles**. Nothing changes yet. Janeway reads
   the file and works out what it would do. This runs in the background:
   you can leave the page and come back to the job under **Recent jobs**.
4. **Read the preview.** The job page lists the articles in tabs, each with
   a count:
   - **Problems**: articles that can't be imported until something is
     fixed. While any article is here, the file can't be applied.
   - **Warnings**: articles with something worth checking. Warnings don't
     stop the import.
   - **New articles**: articles the file would add.
   - **Updates**: existing articles the file would change. Each shows its
     changes, old value and new value, grouped into article fields,
     galleys and authors.
   - **Unchanged**: articles that already match the file.
   - **All**: every article in the file.

   Problems and warnings about the file as a whole (a column we don't
   recognise, rows that were skipped) are shown above the tabs.
5. **Fix any problems.** **Download with problems marked** gives you a copy
   of the sheet as you uploaded it, with a Problems column explaining each
   problem (and, for an .xlsx, each problem's cell highlighted). Fix them and upload the file again.
6. **Apply.** When there are no problems, the job page has an **Apply**
   button that says what it will do, for example "Apply: add 12 articles,
   update 30". Applying saves every change at once. If anything fails,
   nothing is saved.
7. **Download the result.** **Download with Janeway IDs** is an export of
   every article the import added or changed, with their IDs filled in. Use
   it for any further changes, so new articles are updated rather than
   added a second time.

A checked import that hasn't been applied, and an export, can be removed
with **Discard** (or **Delete** for an export). An applied import stays in
the list as a record of what was done.

### Applying re-checks the file

When you press Apply, Janeway checks the file again against the journal as
it is at that moment, inside the same transaction that saves the changes.
If the result is different from the preview you saw (someone edited one of
the articles, or another import added an article with the same title),
nothing is changed. The job goes back to the preview, now up to date, with
a message saying why. Look at it and apply again.

Imports to the same journal take turns, so two imports applied at the same
moment can't both add the same new articles.

## Where a job stands

The job page shows a status, and updates itself while the job runs.

| Job | Statuses |
|---|---|
| Import | Receiving the file, Waiting to be checked, Checking, then **Needs fixing**, **Nothing to change** or **Ready to apply**; after Apply: Waiting to apply, Applying, **Applied** |
| Export | Waiting to start, Exporting, **Ready to download** |
| Batch change | Waiting to start, Making the change, **Done** |

Any job can end as **Failed**, with a message saying what happened. A
failed apply always says whether anything was changed:

- If nothing was changed, the page offers **Try applying again**.
- If the changes were saved but something went wrong afterwards (while
  writing the download with Janeway IDs, say), the job shows as Applied and
  says so. Export the articles to get their IDs.

If a job sits at "Waiting" for more than a few minutes, the job runner may
be busy with a long job, or not running. Tell your Janeway administrator.

Uploaded files, results and problem files are kept for a limited time (30
days after the job last finished, unless your administrator has changed
it). The job's record and its preview stay after that.

## The spreadsheet

The format is the old imports plugin's: one sheet, with a row for each
article. Import, update and export all use it, so an export can be edited
and uploaded again as it is.

- **One row per article.** An article's first row holds its fields and its
  first author. Each further author goes on a row of its own below it, with
  Janeway ID and Article title blank and only the author columns filled in.
- **Columns are read by their headings**, not their position. Case and
  extra spaces in a heading don't matter. Columns can be in any order, and
  columns you don't need can be deleted: a column that isn't there is left
  alone.
- **The column order** in exports and templates is the old plugin's columns
  first, in its order, then one column for each of the journal's custom
  submission fields, then the columns this plugin adds (Author ID, Author
  ROR, Author country, Total pages, Answers to deleted custom fields), then
  the galley columns.
- **A heading we don't recognise** is ignored, with a warning, so check the
  spelling against the template.
- **Excel workbooks:** the sheet called Articles is read. If there isn't
  one, the first sheet is read (other than the template's "How to use" and
  "Lists" sheets). Only one sheet per workbook is read.
- **CSV files** must be saved as UTF-8, with commas between columns.
- **Old Excel formats** (.xls), OpenDocument (.ods) and Numbers files can't
  be read. Save them as .xlsx or CSV UTF-8 first.

The full list of columns is in [Columns](columns.md).

## Adding and updating

What a row does depends on its Janeway ID.

- **A Janeway ID** updates that article. It must be an article in this
  journal. An ID that doesn't exist is a problem: it is never taken to mean
  "add a new one".
- **A blank Janeway ID with an Article title** adds a new article (unless
  it repeats the title of the article above and has an author name: then
  it's another author of that article, with a warning). On the job
  page new articles are labelled new-1, new-2 and so on, in the order they
  appear. Afterwards, the download with Janeway IDs has their real IDs.
- The **Janeway ID column can be left out altogether**. Every row with a
  title is then a new article.

A new article needs an **Article title**, and an **Article section** unless
the journal has only one section. It is added with no submission date, as
the old tool did, so a back issue doesn't look as if it was submitted
today. Its **Stage** is Unassigned unless you give one. If the stage is
Published, it needs a **Date published**.

Janeway warns about a new article whose title is the same as an existing
article's, or as another new article's in the same file. If the row was
meant to update the existing article, put its ID in Janeway ID.

The **Journal code** column is optional. If it is filled in, it must be this
journal's code, which stops a file being applied to the wrong journal.

## Blank cells and [clear]

- **A blank cell leaves a field as it is.** This is the main difference from
  the old tool, where a blank cell emptied the field.
- **`[clear]` empties a field.** Write it in the cell, in square brackets.
  Case doesn't matter.
- Some fields can't be cleared: Janeway ID, Article title, Article section,
  Stage, Peer reviewed, the Y/N author columns, Author ID, Author ROR,
  Journal code and the file columns. [Columns](columns.md) says which.
- `[clear]` in Volume number or Issue number takes the article out of its
  issue. `[clear]` in Author institution removes the author's affiliation.

Text is compared the way it is stored, ignoring spaces at the ends of lines
and differences in line endings. Re-uploading an export you haven't changed
shows every article as Unchanged.

## Authors

- An article's author list is its rows: the first row, then each row below
  it with Janeway ID and Article title blank. (A row below that repeats the
  article's Janeway ID is read the same way.)
- **If any of an article's rows has something in the author columns, those
  rows are its complete author list, in order.** An existing author who
  isn't listed is removed, and the order is changed to match.
- **If none of an article's rows has anything in the author columns, its
  authors are left alone.** To change an article's fields without touching
  its authors, delete the author columns or leave them empty.
- On an author row, cells outside the author columns must be blank, or the
  same as on the article's first row (values filled down are fine).
  Anything else is a problem, so nothing written there is silently lost.

**Author ID** identifies an existing author. The export writes it for every
author. Leave it blank to add a new author. An Author ID that isn't one of
the article's authors is a problem.

**Files without Author IDs** (made for the old tool, say) are matched to the
existing authors by email, and then by given name and surname. Only a match
to exactly one author counts. Matched authors are updated rather than
removed and added again, which keeps their account links, affiliations and
CRediT roles. An existing author left unmatched is removed, with a warning.

Other rules:

- A new author needs an Author surname or Author given name, or Author is
  corporate set to Y and an Author institution (which is the
  organisation's name).
- A new author who is the same person (by account or email) as another
  author on the article is a problem. Existing authors listed twice are
  left as they are.
- **Author is primary (Y/N)** marks the corresponding author. Only one
  author per article can be Y. The corresponding author must have a Janeway
  account with the email given. If there isn't one, they aren't made the
  corresponding author, and there's a warning. N on the current
  corresponding author removes them as corresponding author.
- **Author email** links the author to a Janeway account with that email, if
  there is one. No accounts are created for authors. An email that isn't a
  valid address is left out, with a warning.
- **Author ORCID** takes the iD or its `https://orcid.org/` link. It is
  checked, including its final check character.
- For an author linked to a Janeway account (most often because they
  submitted the article), the email, ORCID and biography shown come from
  the account when the author's own copy is blank. They can be changed
  here, but `[clear]` can't remove them: change the account instead.

## Affiliations and ROR

Each author has one main affiliation: Author institution, Author department
and Author country.

- **Author ROR** takes the institution's ROR ID, such as `013meh722`, or its
  `https://ror.org/` link. The author is then linked to that organisation in
  Janeway's ROR data, with its name and country, and Author institution is
  only for reading. The organisation must already be in Janeway's ROR data.
  Administrators load it with `manage.py import_ror_data`.
- If Author institution or Author country disagree with the ROR record, the
  ROR record wins, with a warning.
- Without a ROR, Author institution, Author department and Author country
  work as they always have, except that an institution named exactly as
  one organisation in the ROR data is linked to it (and takes its country),
  with a warning. A department or country needs an institution.
- Changing an author's country never changes it for anyone else who shares
  that organisation in Janeway.

## Issues

- **Volume number** and **Issue number** together put the article in that
  issue. Give both, or neither.
- If the issue doesn't exist, applying creates it. **Issue title** names it
  and **Issue pub date** sets its date (today, if blank). Rows that create
  the same issue must agree on its title and date.
- If the issue already exists, Issue title and Issue pub date don't change
  it (there's a warning if they differ). Edit the issue in Janeway instead.
- If the journal has two issues with the same volume and number, Issue
  title picks between them. Without it, that's a problem.
- Moving an article to another issue leaves it in any collections it
  belongs to.
- `[clear]` in Volume number or Issue number takes the article out of its
  issue.

## Sections, licences and stages

- **Article section** is matched to the journal's sections by name,
  ignoring case. A name the journal doesn't have is created when the file
  is applied, as the old tool did. Each article that names it has a warning
  first, so a typo or a stray value can be fixed before applying.
- **Licence** must already exist in the journal. It is matched by short
  name, name or URL. If two licences share a name, use the URL.
- **Stage** applies only to new articles. To move an existing article, use
  the workflow. A Stage on an existing article that matches its current
  stage is fine (exports write it).
- **Language** takes the language's English name or its three-letter code.

## Galleys and zips

To add or replace galleys, upload a zip containing the spreadsheet and the
files.

- Give each file's path in the zip in **PDF galley**, **XML galley**,
  **HTML galley** or **EPUB galley**. **PDF URI**, the old tool's column,
  also works for the PDF: it is used when PDF galley is empty, and can leave
  off the `.pdf`.
- Paths are read from the spreadsheet's folder in the zip, then from the
  top of the zip, ignoring case. Windows paths with backslashes work. Web
  addresses aren't fetched: put the file in the zip.
- **Galley images** adds images to the article's XML and HTML galleys. Give
  paths separated by semicolons, or a folder ending in `/` for every image
  in it. An image with the same name as an existing one replaces it. Two
  images with the same name in one article's list are a problem, because
  images are matched by name.
- If the article already has a galley of that type, its file is replaced,
  and the old file is kept in the galley's history. A file identical to the
  current one is skipped. If the article has two galleys of that type, the
  first is replaced, with a warning.
- HTML galleys must be saved as UTF-8. Their own CSS is removed, as when an
  HTML galley is uploaded in Janeway, so they use the journal's styles.
- New galleys are public.

The template has the galley columns. A plain export (without galley files)
leaves them out: add the headings yourself (they are in
[Columns](columns.md)), or export with galley files included.

A spreadsheet uploaded on its own, without a zip, can't bring files. A path
in a galley column is then a problem. A path in PDF URI is ignored, with
one warning, because sheets made for the old tool often have PDF URIs in
them.

Files that operating systems add to zips (`__MACOSX/`, `._` files,
`.DS_Store`, `Thumbs.db`, Office lock files) are ignored.

## Several spreadsheets in one zip

A zip can hold several spreadsheets, one per year's folder, say. They are
read one after another as one import.

- Each spreadsheet's paths are read from its own folder.
- Problems and warnings name the file and its row, such as "row 12 of
  1974/articles.csv". The problems file then starts with two extra columns,
  Spreadsheet and Spreadsheet row, saying where each row came from.
- All of an article's rows must be in one file.

## How rows are read

Every file goes through the old tool's rules for rows before it is checked:

- A row with a Janeway ID is an article to update.
- A row with no Janeway ID but an Article title is a new article, unless
  the title is the same as the row above's and it has an author name (a
  title filled down the sheet): then it's another author, with a warning.
- A row with no Janeway ID or title, but an Author surname (or Author is
  corporate set to Y and an institution, or an Author ID), is another
  author of the article above. A given name on its own doesn't make an
  author row: in sheets made for the old tool these are nearly always
  leftovers from formulas.
- A row with none of those is skipped. Each file's skipped rows are listed
  in one warning.

Some leftovers of broken formulas are read leniently, each with a warning,
so they don't stop the import:

- A cell showing an Excel error (`#VALUE!`, `#REF!`, `#N/A`, `#SPILL!` and
  the like) is read as blank. In Janeway ID, Article title or Author
  surname, which decide what a row is, it is still a problem, unless the
  row has nothing else in it.
- An article row with author details but no author name gives no author.
- An Author email that isn't an email address is left out.

## Preparing a spreadsheet

- **Formulas are fine if their results are saved.** The import reads the
  value a cell shows. A formula whose result wasn't saved in the file (some
  tools don't save them) is a problem, because reading it as blank would
  quietly mean "no change". If a sheet is built from formulas, copy it and
  use **Paste special, Values** before uploading.
- **End the sheet at your last article.** Delete the rows below it, even if
  they look empty. A value or formula filled far down makes the sheet that
  long. The check warns when something sits more than 1,000 rows below the
  rest.
- **Create licences first.** A licence the journal doesn't have is a
  problem.
- **Dates** are `YYYY-MM-DD`, or `YYYY-MM-DD HH:MM` in Janeway's time zone.
  `2024/03/01` also works. `01/03/2024` is refused, because it could be day
  first or month first. Excel cells formatted as dates are read correctly.
- **Keywords** are separated by commas. A keyword containing a comma goes in
  double quotes, as in a CSV: `history, "Smith, John"`. A line break in the
  cell also separates keywords.
- **Y/N columns** take Y, N, Yes, No, True, False, 1 or 0.
- **Numbers** can be written as `12`, `12.0` or `1,000`.
- **Save CSV files as UTF-8.** In Excel, choose File, Save As, and pick "CSV
  UTF-8 (Comma delimited)". In LibreOffice, tick "Edit filter settings" when
  saving and choose Unicode (UTF-8). A CSV with semicolons or tabs between
  columns is refused.
- **Prefer Excel to CSV** when you can. A CSV can't hold the column notes
  and drop-downs, and Excel changes dates and long numbers when it saves
  one.

## Exporting

**Export articles** writes the articles you choose in the import format.

- **Which articles:** all, published, in progress (submitted but not
  published, rejected or archived), the articles in one issue, or a list of
  Janeway IDs. Unsubmitted articles are never exported.
- **Stage:** optionally, only articles at one workflow stage. The list shows
  how many articles are at each.
- **Format:** Excel (recommended) or CSV.
- **Include galley files:** adds the first galley of each type and the
  XML and HTML galleys' images, in a zip. Each article's files go in
  `files/<Janeway ID>/`, and the galley columns give their paths, so the zip
  can be edited and uploaded again as it is.

The Excel export has a "How to use" sheet at the front, notes on every
column heading, drop-downs for columns with fixed values, and grey headings
for columns that are written by the export but ignored on import. A CSV
export with files has the same instructions in a README.txt.

Exported text that starts with `=`, `+`, `-` or `@` is written so that Excel
doesn't treat it as a formula. In a CSV it gets a leading `'`, which the
import takes off again.

Each author is exported with their Author ID. The article's first row has
its first author; further authors are on the rows below, with only the
author columns filled in.

## Differences from the old imports plugin

The format is the same, and files made for the old tool import as they
are. What behaves differently:

- A blank cell leaves a field as it is, instead of emptying it. Use
  `[clear]` to empty a field.
- Nothing is saved until you have seen the preview and pressed Apply, and
  then everything is saved together or not at all.
- No accounts are created for authors. A corresponding author without an
  account is a warning, not an error.
- A section that doesn't exist is still created, but each article that
  names it has a warning first.
- File import identifier is written by the export, as before, but ignored
  on import. Galleys come from a zip instead.
- Added columns, all optional: Author ID, Author ROR, Author country, Total
  pages, the galley columns and Galley images.
