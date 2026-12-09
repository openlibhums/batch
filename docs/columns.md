# Columns

Every column of the article spreadsheet, in the order exports and templates
write them. The single definition is `schema.py`; this page follows it.

Every column is optional, unless a rule below says otherwise for new
articles or authors. Columns are matched by heading, ignoring case and extra
spaces, so they can be in any order and unused ones can be deleted.

On import, a blank cell leaves the field as it is. The **[clear]** column
says whether writing `[clear]` in the cell empties the field. Where it says
no, `[clear]` is a problem, except in columns the import never reads (DOI
URL form, File import identifier, Answers to deleted custom fields), where
it is ignored like anything else.

In the Excel template and exports, each heading has a note with this help
and an example, and columns with a fixed list of values have drop-downs.

- [The old imports plugin's columns](#the-old-imports-plugins-columns)
- [Custom fields](#custom-fields)
- [Columns this plugin adds](#columns-this-plugin-adds)
- [Galley columns](#galley-columns)
- [Value formats](#value-formats)

## The old imports plugin's columns

### Article

| Column | [clear] | What goes in it |
|---|---|---|
| Janeway ID | No | The article's Janeway ID, to update it. Leave blank, with an Article title, to add a new article. On an author row below an article, leave it blank (or repeat the article's ID). |
| Article title | No | Required for a new article. HTML is allowed. |
| Article abstract | Yes | HTML is allowed. |
| Keywords | Yes | Separated by commas, in the order you want. A keyword containing a comma goes in double quotes: `history, "Smith, John"`. Each keyword can be at most 200 characters. |
| Rights | Yes | HTML is allowed. |
| Licence | Yes | One of the journal's licences, by short name, name or URL. It must already exist. |
| Language | Yes | The language's English name, such as English, or its three-letter code, such as eng. |
| Peer reviewed (Y/N) | No | Y or N. |

### Author

These columns describe the row's author: on an article's first row, its
first author; on each row below, a further author. See
[Authors](editors-guide.md#authors) for how the rows make up the author
list.

| Column | [clear] | What goes in it |
|---|---|---|
| Author salutation | Yes | For example Dr or Prof. |
| Author given name | Yes | |
| Author middle name | Yes | |
| Author surname | Yes | A new author needs a surname or a given name, unless they are corporate. A row with a surname and no Janeway ID or title is an author of the article above. |
| Author suffix | Yes | For example Jr or III. |
| Author email | Yes | If a Janeway account has this email, the author is linked to it. An invalid email is left out, with a warning. Can't be cleared for an author whose email comes from their account. |
| Author ORCID | Yes | The ORCID iD, such as `0000-0002-1825-0097`, or its `https://orcid.org/` link. Can't be cleared when it comes from the author's account. |
| Author institution | Yes | The author's main affiliation. For a corporate author, its name. `[clear]` removes the affiliation. When Author ROR is given, this is only for reading. |
| Author department | Yes | Needs an Author institution (or Author ROR). |
| Author biography | Yes | HTML is allowed. Can't be cleared when it comes from the author's account. |
| Author is primary (Y/N) | No | Y for the corresponding author. Only one per article. They need a Janeway account with the email given, otherwise they aren't made corresponding author, with a warning. |
| Author is corporate (Y/N) | No | Y if the author is an organisation. A corporate author needs an Author institution, which is its name. |

### Publication

| Column | [clear] | What goes in it |
|---|---|---|
| DOI | Yes | The bare DOI, such as `10.1234/abcd.123`, or a `https://doi.org/` link or `doi:` form. Each article needs its own DOI. |
| DOI (URL form) | No | Written by the export. Ignored on import: change DOI instead. |
| Date accepted | Yes | `YYYY-MM-DD`, or `YYYY-MM-DD HH:MM` in Janeway's time zone. |
| Date published | Yes | As Date accepted. Required for a new article whose Stage is Published. Can't be cleared on a published article. |
| Article number | Yes | A whole number. |
| First page | Yes | A whole number. |
| Last page | Yes | A whole number. |
| Page numbers (custom) | Yes | Shown instead of the first and last page, such as `i-xii`. |
| Competing interests | Yes | HTML is allowed. |
| Article section | No | One of the journal's sections, by name. A name the journal doesn't have is created when the file is applied, with a warning. Required for a new article unless the journal has only one section. |
| Stage | No | New articles only. Blank means Unassigned. The values are the workflow stages, such as Unassigned, Accepted, Typesetting or Published, plus any workflow plugins' stages. For an existing article it must be its current stage (or blank): use the workflow to move it. |
| File import identifier | No | Written by the export (the Janeway ID), as the old tool did. Ignored on import. |
| Journal code | No | If given, it must be this journal's code. Guards against uploading a file to the wrong journal. |
| Journal title override | Yes | Shown instead of the journal's name for this article. |
| ISSN override | Yes | |
| Volume number | Yes | A whole number. With Issue number, puts the article in that issue, which is created if it doesn't exist. `[clear]` takes the article out of its issue. |
| Issue number | Yes | Needs a Volume number. `[clear]` takes the article out of its issue. |
| Issue title | Yes | Picks between issues with the same number, and names an issue the import creates. Doesn't change an existing issue. |
| Issue pub date | Yes | A date. Only used when the import creates the issue (today, if blank). |
| PDF URI | No | The article's PDF: its path in the zip, read from the spreadsheet's folder, with or without `.pdf`. Used when PDF galley is empty. Ignored, with a warning, when the spreadsheet is uploaded without a zip. Web addresses aren't fetched. |

## Custom fields

After the columns above come the journal's custom submission fields, one
column each, named after the field. If a field's name is the same as
another column's, or two fields share a name, the heading is the name
followed by the field's ID, such as `Funding (custom field 7)`, so the
answers can't go to the wrong field if the fields are reordered.

Answers can be HTML, and `[clear]` removes an answer. They are checked as
the submission form would check them:

- a drop-down field's answer must be one of its choices (case doesn't
  matter);
- an email field's answer must be an email address (it's kept as written);
- a date field's answer must be a date;
- a checkbox field's answer must be Y or N. It's stored as the submission
  form stores it, so the article page shows it ticked or not, and exported
  as Y or N.

An answer that matches what's stored is left alone without being checked,
so an old answer that's no longer one of a field's choices doesn't stop an
unchanged file. If an article has two answers to one field (older data can),
the first is changed and the other removed.

## Columns this plugin adds

| Column | [clear] | What goes in it |
|---|---|---|
| Author ID | No | Identifies an existing author of the article. The export writes it. Leave blank to add an author. A row with an Author ID and no Janeway ID or title is an author of the article above, even without a surname. |
| Author ROR | No | The institution's ROR ID, such as `013meh722`, or its `https://ror.org/` link. Sets the affiliation and its country. The organisation must be in Janeway's ROR data. |
| Author country | Yes | The institution's country, by name or two-letter code, such as GB. With Author ROR, the ROR record's country is used. |
| Total pages | Yes | A whole number. |
| Answers to deleted custom fields | No | Written by the export: answers this article has to custom fields that have since been deleted, for reference. Ignored on import. |

## Galley columns

These are in the template and in an export with galley files, but not in a
plain export: add the headings yourself if you need them. They need a zip.

| Column | [clear] | What goes in it |
|---|---|---|
| PDF galley | No | The path of a `.pdf` file in the zip, such as `files/123/article.pdf`. |
| XML galley | No | The path of an `.xml` file in the zip. |
| HTML galley | No | The path of an `.html` or `.htm` file in the zip, saved as UTF-8. |
| EPUB galley | No | The path of an `.epub` file in the zip. |
| Galley images | No | Images for the article's XML and HTML galleys: paths in the zip separated by semicolons, or a folder ending in `/` for every image in it. An image with the same name as an existing one replaces it. Accepted types: png, jpg, jpeg, gif, svg, webp, tif, tiff, bmp. |

If the article already has a galley of the type, its file is replaced and
the old file is kept in its history. A file identical to the current one is
skipped.

## Value formats

| Kind | Format |
|---|---|
| Dates | `YYYY-MM-DD`, `YYYY-MM-DD HH:MM`, or `YYYY/MM/DD`. A time zone offset such as `+01:00` or `Z` can follow a time. Without a time, the date is taken as noon in Janeway's time zone, so it doesn't move to another day, and it matches a stored date on the same day whatever its time. A date with a time, `12:00` included, is compared to the minute. Years must be between 1000 and 9000. Day-first or month-first dates such as `01/03/2024` are refused as ambiguous. |
| Y/N | Y, N, Yes, No, True, False, 1 or 0, in any case. |
| Whole numbers | `12`, `12.0` or `1,000`. Not negative, and at most 2,147,483,647. |
| HTML | Cleaned as Janeway cleans it when saving the field. |
| Text length | Text longer than the field can hold is a problem that gives the limit. |
