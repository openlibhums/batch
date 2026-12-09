# Problems and warnings

When Janeway checks a file, it reports two kinds of message.

- **A problem** stops the file being applied. Fix it and upload the file
  again. **Download with problems marked** gives you a copy of your sheet
  with each problem explained in a Problems column (and, for an .xlsx, its
  cell highlighted).
- **A warning** doesn't stop anything. It points at something worth a look
  before you apply: a value that was ignored, a section that will be
  created, an author who will be removed.

Messages about the file as a whole are shown above the tabs on the job
page. Messages about an article are shown on that article, in the Problems
or Warnings tab, with the row and column they refer to. When a zip holds
several spreadsheets, each message names the file as well, such as "row 12
of 1974/articles.csv".

This page lists the messages by kind, in plain terms. The wording on the
job page says exactly what was found.

- [Problems with the file](#problems-with-the-file)
- [Warnings about the file](#warnings-about-the-file)
- [Problems with rows and articles](#problems-with-rows-and-articles)
- [Problems with authors](#problems-with-authors)
- [Problems with galleys](#problems-with-galleys)
- [Warnings about articles](#warnings-about-articles)
- [Warnings about authors](#warnings-about-authors)
- [When applying finds a change](#when-applying-finds-a-change)

## Problems with the file

Problems that stop the file being read at all. Until they are fixed, the
articles aren't checked, so fix these first and upload again to see the
rest.

| Problem | What to do |
|---|---|
| The file type can't be read (.xls, .ods, .numbers, or anything that isn't .xlsx, .csv or .zip) | Save it as an Excel Workbook (.xlsx) or CSV UTF-8. |
| The file is larger than the upload limit (shown on the article import page) | Split the galley files across several zips and upload them one at a time. |
| The spreadsheet is too big to read (over the size limit, or over it once an .xlsx is unpacked) | Split it into several spreadsheets. A zip can hold several. |
| The zip's contents are larger than the limit | Split the files across several uploads. |
| The file isn't a valid zip | It may be damaged or not fully downloaded. Zip it again. |
| The zip holds more than 100,000 files | Split them across several zips. |
| Files in the zip are password-protected, or compressed in a way we can't read | Zip them again without a password, with your computer's built-in zip. (Windows writes a method we can't read for very large zips; 7-Zip can too.) |
| A file is damaged inside the zip | Zip the files again. |
| The zip's spreadsheets have more cells between them than the limit | Split them across several zips. |
| The zip has paths we can't accept | Paths can't start with `/`, contain `\`, or contain `..`. Zip the files again from their folder. |
| The zip doesn't contain a spreadsheet | Add your .xlsx or .csv file to it. |
| The workbook's styles or shared text are too big to read | Usually a workbook that has been copied into many times. Copy the rows you need into a new workbook and upload that. |
| A cell is longer than 1,000,000 characters | Check a whole document hasn't been pasted into one cell. |
| The workbook couldn't be opened or read | Open it in Excel or LibreOffice, save it as .xlsx again, and upload that. |
| The workbook has no sheet to read | Use the template's layout. |
| The sheet is empty | |
| The CSV isn't saved as UTF-8 | The message gives the first line with an unreadable character. Save it as CSV UTF-8. |
| The CSV uses semicolons or tabs between columns | Save it as CSV UTF-8 (Comma delimited). |
| The spreadsheet has more than 500 columns, or more rows or cells than the limits | The message gives the limit. Delete stray columns and rows, or split the file. |
| The CSV couldn't be read as CSV | Usually a stray quote mark. Save it again as CSV UTF-8. |
| A column appears twice | Delete one of them. |
| A cell has a formula whose result wasn't saved | Open the file in Excel or LibreOffice and save it, or type the value in instead of the formula. A formula whose saved result is blank, such as `=IF(A2="","",A2)`, is fine. |
| A cell shows an Excel error in Janeway ID, Article title or Author surname | These decide what a row is, so they can't be guessed. Fix the formula or type the value. (In other columns, Excel errors are read as blank, with a warning.) |
| Journal code is another journal's | You're uploading the file to the wrong journal, or the column holds the wrong code. Upload to the right journal, or clear the column. |

## Warnings about the file

| Warning | What it means |
|---|---|
| A column isn't one we recognise | It's ignored. Check its spelling against the template. |
| Rows were skipped | They had no Janeway ID, Article title or author name. Sheets with filled-down formulas often have many of these. If one was meant to be an article, give it a title. |
| Cells showing an Excel error were read as blank | Lists the columns and rows. The cells are treated as blank, which means "no change". |
| Article rows had author details but no author name | No author was read from those rows. Usually a broken formula. |
| PDF URI is filled in but the spreadsheet was uploaded on its own | PDF URI is ignored. To add the PDFs, put the spreadsheet and the PDFs in a zip. |
| Rows far below the rest have something in them | 1,000 or more empty rows separate them from the rows above. If they aren't articles, delete the rows below your last article. |

## Problems with rows and articles

### Janeway ID

| Problem | What to do |
|---|---|
| Janeway ID isn't a number | Use the article's ID, or leave it blank for a new article. "new" isn't accepted: leave the cell blank. |
| A row has no Janeway ID and there's no article above it | Give the article's ID, or an Article title for a new article. |
| The same Janeway ID is on rows that aren't together | Keep all of an article's rows together, one after another. |
| There's no article with that ID in this journal | Check the ID. To add a new article, leave Janeway ID blank. |
| A row below an article has a value outside the author columns that differs from the article's row | An author row can only hold an author. Move the value to the article's first row. |

### Values

| Problem | What to do |
|---|---|
| A value isn't a whole number, is negative, or is too large | Numbers go in Article number, pages, Total pages, Volume number and Author ID. |
| A Y/N column has something other than Y or N | Use Y or N. |
| A date can't be read, isn't a real date, or could be day first or month first | Write it as `YYYY-MM-DD`. If Excel changed the dates when saving a CSV, edit the .xlsx instead. |
| A date's year isn't between 1000 and 9000 | Usually a typo. |
| A column can't be cleared | That field can't be emptied. Leave the cell blank to keep its value. |
| A value is longer than the field can hold | The message gives the limit. Fields Janeway stores as HTML (titles, abstracts, biographies and the like) can hold at most 100,000 characters. |
| A keyword is longer than 200 characters | Usually keywords separated by something other than commas. |
| An article has more than 100 keywords | Check they're in the right column. |
| A DOI isn't a DOI | A DOI starts with `10.` and has a slash, such as `10.1234/abcd.123`. |
| A DOI already belongs to another article, in this journal or another | Each article needs its own DOI. If a new row is that article, use its Janeway ID. Two articles in the same file can swap DOIs. |
| The same DOI is on two articles in the file | Each article needs its own DOI. |
| A custom field's answer isn't one of its choices, isn't an email address, isn't a date, or isn't Y or N | Answer as the submission form would accept. |

### New articles

| Problem | What to do |
|---|---|
| A new article has no Article title | Give one. |
| A new article has no Article section, and the journal has more than one | Give one. The message lists the journal's sections. |
| A published new article has no Date published | Give one, or choose another Stage. |

### Sections, stages, licences and languages

| Problem | What to do |
|---|---|
| A section name matches more than one section | Use a name that's unique. |
| A Stage isn't one a new article can have | The message lists the stages. |
| A Stage on an existing article differs from its current stage | The stage of an existing article can't be changed by import. Move it through the workflow, or leave Stage blank. |
| A licence isn't one of the journal's, or more than one licence has that name | Create the licence first, or use its URL. |
| A language isn't one we know | Use its English name, such as English, or its three-letter code, such as eng. |
| Date published is cleared on a published article | A published article needs a date. |

### Issues

| Problem | What to do |
|---|---|
| Only one of Volume number and Issue number is given | Give both to put the article in an issue, or neither. |
| The journal has several issues with that volume and number | Give the Issue title of the one you mean, or put the article in the issue in Janeway and leave the issue columns blank. |
| The issue doesn't exist and can't be created | The journal has no issue type with the code "issue". Ask your Janeway administrator. |
| Two rows creating the same new issue give it different titles or dates | Use the same values, or give them on only one row. |

## Problems with authors

| Problem | What to do |
|---|---|
| The same Author ID is on two rows of an article | Each author can only be listed once. |
| An Author ID isn't an author of this article | Check it, or leave Author ID blank to add a new author. |
| A new author is the same person (by account or email) as another author on the article | Give their details on one row. |
| The corresponding author's account is already linked to another author on the article | List each person once. |
| More than one author is the corresponding author | Only one row of an article can have Y in Author is primary (Y/N). |
| An ORCID isn't an ORCID iD, or its last character doesn't match | It should look like `0000-0002-1825-0097`. Check it was copied correctly. |
| A ROR isn't a ROR ID, or its check digits don't match | It should look like `013meh722` or `https://ror.org/013meh722`. |
| A ROR isn't in Janeway's ROR data | Check the ID at ror.org, or ask your administrator to update Janeway's ROR data. To use the institution's name instead, leave Author ROR blank. |
| Author institution is `[clear]` but an Author ROR is given | Leave out the ROR to remove the affiliation. |
| A country isn't one we know | Use its two-letter code, such as GB, or its name. |
| A department or country is given but the author has no institution | Give an Author institution. |
| A corporate author has no institution | A corporate author's institution is its name. |
| A new author has no name | Give an Author surname or given name (or Author is corporate Y and an institution). |
| An existing author would be left with no name | Keep an Author surname or given name. |

## Problems with galleys

| Problem | What to do |
|---|---|
| A galley file has the wrong extension for its column | PDF galley takes `.pdf`, XML galley `.xml`, HTML galley `.html` or `.htm`, EPUB galley `.epub`. |
| A galley column names a file, but the spreadsheet was uploaded on its own | Upload a zip containing the spreadsheet and its files. |
| A file isn't in the zip | Check the path. Paths are read from the spreadsheet's folder, then from the top of the zip. |
| An HTML file isn't saved as UTF-8 | Save it as UTF-8 and zip it again. |
| Galley images are given, but the article has no XML or HTML galley | Add an XML galley or HTML galley in the same row. |
| A Galley images folder isn't in the zip, or has no images | Check the path, which ends in `/`. |
| A Galley images file isn't an image | Accepted types: png, jpg, jpeg, gif, svg, webp, tif, tiff, bmp. |
| Two galley images have the same name | Images are matched by name, so give them different names. |

## Warnings about articles

| Warning | What it means |
|---|---|
| A row below an article has nothing in the author columns | It's ignored. |
| A row repeats the article above's title, with an author name | It's read as another author of that article (a title filled down the sheet), not a new article. |
| A section isn't in the journal | Applying will create it. Check it isn't a typo or a stray value. |
| The article has more than one galley of a type, and one will be replaced | The first is replaced; the others stay. Only shown when the file's galley differs from the stored one. |
| A new article has the same title as another new article in the file | Check they aren't the same article. Titles are compared as stored, ignoring HTML tags, case and spacing. |
| A new article has the same title as an existing article | If the row is meant to update that article, put its ID in Janeway ID. |
| A new article has no authors | Fill in the author columns on its row, and add a row below for each further author. |
| Issue title or Issue pub date is given without a Volume number and Issue number | They're ignored. |
| The issue already exists, and Issue title or Issue pub date differ from it | The issue isn't changed. Edit it in Janeway. |
| The article has two galleys of a type | The first is replaced. |

## Warnings about authors

| Warning | What it means |
|---|---|
| Existing authors are not in the file, so they'll be removed | The file has no Author IDs, so authors were matched by email or name, and these didn't match. Export the article to get its Author IDs if that's not what you meant. |
| An author isn't made the corresponding author, because they have no Janeway account | No account has the email given. They are still added as an author. |
| An Author email isn't an email address | It's left out. |
| A value can't be cleared because it comes from the author's account | Email, ORCID and biography from a linked account can be changed here but not cleared. Change the account instead. |
| A ROR is marked inactive or withdrawn in the ROR registry | Check it's the organisation you mean. |
| Author institution differs from the ROR record's name | The ROR is used. |
| Author country differs from the ROR record's country, or is `[clear]` with a ROR | The ROR's country is used. |
| An institution, given without a ROR, is named exactly as an organisation in Janeway's ROR data | It's linked to that organisation and takes its country. Give the ROR, or a different name, if that's wrong. |
| The author's existing institution is linked to ROR, so its country isn't changed | The country comes from the ROR record. |

## When applying finds a change

Applying checks the file again first. If the result differs from the
preview you approved, nothing is changed and the job shows a message:

- **Some of these articles were edited in Janeway after your file was
  checked.** The preview is now up to date. Review it and apply again.
- **Your file now has problems, because some articles were edited in
  Janeway after it was checked.** Fix the problems shown and upload the file
  again.

If an apply fails for any other reason, see
[Where a job stands](editors-guide.md#where-a-job-stands).
