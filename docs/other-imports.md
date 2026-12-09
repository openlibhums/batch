# Other imports

Besides articles, the start page's **Other imports** box has imports for
JATS XML, the editorial team, reviewers, editors, contacts, peer reviews and
article images.

Each works like the article import: upload a file, see what it would do,
fix any problems, then apply. Nothing changes until you apply, and applying
saves every row together or nothing. Applying checks the file again first,
and stops with an up-to-date preview if anything changed since you looked.

- [Files](#files)
- [Editorial team](#editorial-team)
- [Reviewers](#reviewers)
- [Editors](#editors)
- [Contacts](#contacts)
- [Peer reviews](#peer-reviews)
- [Article images](#article-images)
- [JATS XML](#jats-xml)

## Files

The spreadsheet imports read the old imports plugin's CSV columns, so files
made for it still work.

- Each upload page has a CSV **template** with the columns and an example
  row.
- You can upload a CSV (UTF-8) or an Excel workbook (.xlsx). In a workbook,
  the sheet called Articles is read, or else the first sheet.
- Headings are matched ignoring case, spaces and punctuation, so
  `email_address`, `Email address` and `EmailAddress` are the same column.
  Several columns also accept the old templates' other names, listed below.
- Columns can be in any order. Columns marked *required* must be present,
  and must be filled in on every row. Other columns can be left out. A
  column we don't recognise is ignored, with a warning.
- Blank rows are skipped. Each row is one item in the preview.
- A blank cell leaves an existing account's details as they are. These
  imports don't take `[clear]`.

The tabs on the job page work as for articles: Problems, Warnings, New,
Updates, Unchanged and All.

## Editorial team

Adds people to the groups on the journal's editorial team page.

| Column | Also accepted | |
|---|---|---|
| Salutation | | Optional, such as Dr or Prof. |
| First name | firstname, given name | |
| Middle name | middlename | |
| Last name | lastname, surname | |
| Email address | email | *Required.* Finds their account, or names the new one. |
| Department | | |
| Institution | | |
| Country | | A two-letter code, such as GB, or the country's name. UK, England, Scotland and Wales are read as GB. |
| Group name | group | *Required.* The editorial team group, such as Editors. |

Applying:

- finds the account with that email (ignoring case), or creates one,
  active so it can log in once it has a password (this applies to every
  import that creates accounts). An email whose address is another
  account's username is a problem, since it may be a different person;
- updates the account's name fields where the file gives a value that
  differs;
- adds the institution, department and country as an affiliation, where
  they differ from the account's;
- creates the group if the journal doesn't have it (with a warning on the
  first row that names it), matching group names ignoring case;
- adds the person to the group, at the end, if they aren't in it already.

No roles are given. The same person in the same group twice in one file is a
problem. A country we don't recognise is left blank, with a warning. A new
account with no name gets a warning.

## Reviewers

Adds people to the journal's reviewer pool.

The columns are the same as for the editorial team, with **Interests**
(also accepted: review interests) instead of Group name. Interests are
separated by semicolons, such as `Ecology; Climate`. Commas are kept as part
of an interest, as in `Ecology, marine`.

Applying finds or creates each account as above, gives it the reviewer role
for this journal, and adds any interests it doesn't already have. A person
who already has the role and all the interests, with nothing else to
change, is Unchanged. The same email twice in one file is a problem.

## Editors

Gives people the editor role for this journal.

The columns are the same as for the editorial team, without Group name.

Applying finds or creates each account as above and gives it the editor
role. The same email twice in one file is a problem.

### Password emails for new reviewers and editors

The reviewer and editor upload pages have a checkbox, **Email new accounts a
link to set their password**. It is off by default. When it is ticked:

- only accounts the import creates get the email, not existing ones;
- the emails are sent after the changes are saved, never for an apply that
  fails or is rolled back;
- the email is Janeway's usual password reset email;
- a file that would email more than 500 new accounts is a problem: split
  it, or untick the box.

Let people know first, so the email isn't mistaken for spam. Without it,
new accounts exist but nobody has a password for them until they use
"Forgot your password" themselves.

## Contacts

Adds people to the journal's contact page.

| Column | Also accepted | |
|---|---|---|
| Name | | *Required.* Their full name. Used if they don't have an account yet: the last word becomes the last name, the rest the first name. |
| Email address | email | *Required.* Finds their account, or names the new one. |
| Role | | *Required.* Shown on the contact page, such as Managing editor. |

Applying finds or creates the account and adds it to the end of the contact
page with the role given. If the person is already a contact, their role is
changed to the one in the file. A person can be one contact, so the same
email twice in one file is a problem, whatever the roles.

## Peer reviews

Adds past peer reviews to articles. Upload a CSV or workbook on its own, or
a zip with the spreadsheet and the review files.

| Column | Also accepted | |
|---|---|---|
| Identifier type | | *Required.* `id`, `doi` or `pub-id`. |
| Identifier | | *Required.* The article's Janeway ID, DOI or pub-id, in this journal. |
| Reviewer email | | *Required.* The reviewer's account, created if they don't have one. |
| Editor email | | *Required.* The editor who handled the review, created if they don't have an account. |
| Review round number | round, review round | *Required.* 1 for the first round. |
| Review recommendation | recommendation, decision | *Required.* One of `accept`, `minor_revisions`, `major_revisions`, `reject`, `none`, `withdrawn`. Spaces are read as underscores. |
| Review body | body, review | The text of the review. |
| Review filename | filename, review file | The review file's path in the zip, such as `reviews/kim.pdf`. Needs a zip. A full path from another computer (`C:\reviews\kim.pdf`) is matched by its file name, with a warning; without a zip it's ignored, with a warning. |
| Date assigned | date requested | `YYYY-MM-DD`. |
| Date accepted/started | date accepted, date started | `YYYY-MM-DD`. |
| Date completed | date complete | `YYYY-MM-DD`. Leave blank for a review that isn't finished. |
| Visibility | | *Required.* `open`, `blind` or `double-blind`. |

Applying, for each row:

- creates the reviewer's and editor's accounts if needed, without names
  (the preview lists each one it will create);
- creates the review round if the article doesn't have it;
- creates the review assignment for that reviewer, article and round, or
  updates the one that's there: editor, recommendation, visibility and
  dates;
- sets the due date to the date completed, or else four weeks after the
  date assigned, or else four weeks from now. An existing review's due date
  only changes when the file gives dates;
- marks a review with a Date completed as complete (an accepted date is
  filled in from it if missing), and a `withdrawn` review as complete,
  dated from the file or else when applied. A completed review is never
  marked unfinished;
- saves the review text as an answer on the journal's first review form
  with a text area. If the journal has none, a form called "Imported
  reviews" is created, with a warning before you apply;
- attaches the review file, if the assignment doesn't have one yet;
- assigns the editor to the article, if they aren't already.

The same reviewer for the same article and round twice in one file is a
problem. A row matching an existing review shows only what would change,
including the due date, completion and review form; a review body already
saved on that assignment isn't added again.

## Article images

Sets articles' large images from links to image files. Only use images you
have permission to use.

| Column | Also accepted | |
|---|---|---|
| Identifier type | id_type, id type | *Required.* `id`, `doi` or `pub-id`. |
| Identifier | id | *Required.* The article's Janeway ID, DOI or pub-id, in this journal. |
| URL | | *Required.* A link straight to the image file, starting with `http://` or `https://`, not a page showing it. |

The check only looks at the links' form. Applying downloads every image
first, before anything is saved, so one broken link changes nothing. A link
that fails, doesn't return an image that can be read, or returns an image
larger than 20 MB stops the apply, and the job shows the problem against
that row. SVG images aren't accepted. A file can download at most 500 MB of
images in all: split a longer one. Each article can appear once per file.

Only public web addresses are fetched: a link to the server itself or to
an address on its private network is refused, as is one that redirects
there, and a link with a user name or unusual characters in it is a
problem when the file is checked. Each download has a minute to finish.

Each image is saved as a public file on the article and set as its large
image, replacing any image it had, then resized and cropped as Janeway
does for images uploaded by hand (an image replacing one keeps the old
file in the file's history). A row whose link is the one the article's
image came from, and whose image is still the one that link gave, is
unchanged, so the same file can be imported again.

## JATS XML

Imports articles from JATS XML. Upload one XML file, or a zip of XML files
with their figures and PDFs.

Each XML file becomes an article row in the usual spreadsheet layout, and
then goes through the article check, preview and apply. So everything in
the [editors' guide](editors-guide.md) applies, and the preview shows
exactly what each file would add or change.

What is read from each file, as the old imports plugin read it:

- title (with italic and bold kept, and footnote and reference markers
  dropped), abstract (as HTML, keeping paragraphs, italic, bold,
  superscript and subscript; the one without an abstract-type if there are
  several), keywords (the group in the article's language, or else the
  first), rights statement;
- the licence, matched to one of the journal's licences by URL (from
  `ali:license_ref`, or the licence's own link);
- the section, from the article type, matched to the journal's sections by
  name, or created if the journal doesn't have it;
- DOI, date accepted, date published, first and last page, volume and
  issue;
- the authors: given names, surname, email, ORCID, institution (without
  its label) and whether they are the corresponding author (`corresp`, or
  a link to a correspondence note).

Files:

- the XML file becomes the XML galley;
- the figures it refers to become its galley images. A figure that isn't in
  the zip is a warning: the galley will show it as missing;
- a PDF with the same name as the XML, in the same folder, becomes the PDF
  galley. If a folder holds one XML file and one PDF, they are paired even
  if their names differ.

New and existing articles:

- **An article whose DOI is already in the journal is updated**, not added
  again. Its authors are matched by email and name, as for a spreadsheet
  without Author IDs.
- New articles go to the stage chosen on the upload page, **Stage for new
  articles**, which is Published unless you change it.
- A new article with no publication date in the XML gets the date of its
  XML file in the zip, with a warning.

Warnings only a JATS import gives:

- an XML file that couldn't be read is skipped, with the reason, when the
  zip has other articles (if it has none, it's a problem);
- the licence URL doesn't match any of the journal's licences, so no
  licence is set;
- a figure isn't in the zip, or isn't an image (it's left out);
- an article has no DOI, or an author's ORCID isn't valid (it's left out);
- the article has no publication date, so the file's date is used.

Limits: each XML file can be at most 50 MB, and entities declared in a
file can't expand it by more than 1 MB.
