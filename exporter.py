"""Export articles in the batch format, ready to edit and import again."""

import os
import zipfile

from django.utils.html import strip_tags

from plugins.batch import planner, schema, spreadsheets, values
from plugins.batch.planner import current_doi, current_issue, keyword_prefetch, keyword_words

SCOPE_ALL = "all"
SCOPE_PUBLISHED = "published"
SCOPE_IN_PROGRESS = "in_progress"
SCOPE_ISSUE = "issue"
SCOPE_IDS = "ids"
SCOPE_CHOICES = (
    (SCOPE_ALL, "All articles"),
    (SCOPE_PUBLISHED, "Published articles"),
    (SCOPE_IN_PROGRESS, "Articles in progress (submitted but not published)"),
    (SCOPE_ISSUE, "Articles in an issue"),
    (SCOPE_IDS, "Specific articles, by Janeway ID"),
)

FILES_FOLDER = "files"


def select_articles(journal, options):
    from submission import models as submission_models

    articles = submission_models.Article.objects.filter(journal=journal).exclude(
        stage=submission_models.STAGE_UNSUBMITTED,
    )
    scope = options.get("scope", SCOPE_ALL)
    if scope == SCOPE_PUBLISHED:
        articles = articles.filter(stage=submission_models.STAGE_PUBLISHED)
    elif scope == SCOPE_IN_PROGRESS:
        articles = articles.exclude(
            stage__in=(
                submission_models.STAGE_PUBLISHED,
                submission_models.STAGE_REJECTED,
                submission_models.STAGE_ARCHIVED,
            ),
        )
    elif scope == SCOPE_ISSUE:
        articles = articles.filter(issues__pk=options.get("issue"))
    elif scope == SCOPE_IDS:
        articles = articles.filter(pk__in=options.get("ids") or [])
    if options.get("stage"):
        articles = articles.filter(stage=options["stage"])
    return articles.order_by("pk").distinct()


def stage_choices(journal):
    """The stages the journal's articles are at, in workflow order, with how
    many articles are at each."""
    from django.db.models import Count
    from submission import models as submission_models

    counts = dict(
        submission_models.Article.objects.filter(journal=journal)
        .exclude(stage=submission_models.STAGE_UNSUBMITTED)
        # Without clearing Article's default ordering, its fields join the
        # GROUP BY and every article is counted on its own.
        .order_by()
        .values_list("stage")
        .annotate(n=Count("pk"))
        .values_list("stage", "n")
    )
    labels = dict(submission_models.STAGE_CHOICES)
    order = [stage for stage, _ in submission_models.STAGE_CHOICES]
    stages = sorted(counts, key=lambda stage: order.index(stage) if stage in order else len(order))
    return [
        (stage, "{} ({})".format(labels.get(stage, stage), counts[stage]))
        for stage in stages
    ]


def instructions(journal):
    return [
        "Batch import and export for {}".format(journal.name),
        "",
        "How this file works:",
        "  This is the old imports plugin's format: its columns, in its order, then any custom fields",
        "  and the columns this plugin adds. Columns are read by their headings, not their order.",
        "  The Articles sheet has a row for each article, holding its fields and its first author.",
        "  Each further author goes on a row of its own below, with Janeway ID and Article title",
        "  blank and only the author columns filled in.",
        "  Hover over a column heading to see what goes in it.",
        "",
        "To update articles:",
        "  Edit the cells you want to change. A blank cell means \"leave this as it is\".",
        "  To empty a field, write [clear] in its cell.",
        "  You can delete columns you aren't changing. Missing columns are left alone.",
        "",
        "To add articles:",
        "  Add a row with Janeway ID blank, and fill in at least Article title. After the import,",
        "  download the result to get the new articles' Janeway IDs.",
        "",
        "Authors:",
        "  " + schema.AUTHOR_ROWS_HELP,
        "  Leave Author ID blank to add an author.",
        "",
        "Galleys:",
        "  Put the spreadsheet and the galley files in one zip, and write each file's path in the zip",
        "  in PDF URI, or in the PDF galley, XML galley, HTML galley or EPUB galley column, e.g.",
        "  files/123/article.pdf. PDF URI is read from the spreadsheet's folder in the zip.",
        "  A file that is the same as the article's current galley is skipped.",
        "",
        "Before you upload:",
        "  Formulas are fine if their results are saved. A cell showing an error (#REF!) is read",
        "  as blank, with a warning, except in Janeway ID, Article title and Author surname, where",
        "  it's a problem. If the sheet is built from formulas, copy it and use Paste special > Values.",
        "  Delete the rows below your last article, even if they look empty.",
        "  A CSV must be saved as \"CSV UTF-8 (Comma delimited)\".",
        "",
        "Nothing changes when you upload the file. Janeway checks it first, shows you every change and",
        "any problems, and only applies the changes when you confirm.",
    ]


def article_data(article, include_files, files_out):
    """The article's fields by header, and its custom field answers."""
    issue = current_issue(article)
    galleys = {}
    images = {}
    # Sorted here rather than with order_by(), which would ignore the
    # prefetch and query again.
    for galley in sorted(article.galley_set.all(), key=lambda g: (g.sequence or 0, g.pk)):
        galleys.setdefault(galley.type, galley)
        if galley.type in ("xml", "html"):
            for image in galley.images.all():
                images.setdefault(image.original_filename, image)
    answers = {
        answer.field_id: answer.answer
        for answer in article.fieldanswer_set.all() if answer.field_id
    }
    orphans = [
        # Janeway 1.8 doesn't keep a deleted field's name on its answers.
        "{}: {}".format(getattr(answer, "field_name", None) or "Deleted field", answer.answer or "")
        for answer in sorted(article.fieldanswer_set.all(), key=lambda a: a.pk)
        if not answer.field_id
    ]

    doi = current_doi(article) or ""
    data = {
        "Janeway ID": str(article.pk),
        "Article title": article.title,
        "Article abstract": article.abstract or "",
        "Keywords": values.join_keywords(keyword_words(article)),
        "Language": values.language_label(article.language) if article.language else "",
        "Article section": article.section.name if article.section else "",
        "Licence": article.license.short_name if article.license else "",
        "Stage": values.stage_label(article.stage),
        "Peer reviewed (Y/N)": "Y" if article.peer_reviewed else "N",
        "Date accepted": values.format_date(article.date_accepted),
        "Date published": values.format_date(article.date_published),
        "Volume number": str(issue.volume) if issue else "",
        "Issue number": str(issue.issue) if issue else "",
        "Issue title": issue.issue_title if issue else "",
        "Issue pub date": values.format_date(issue.date) if issue else "",
        "First page": str(article.first_page) if article.first_page is not None else "",
        "Last page": str(article.last_page) if article.last_page is not None else "",
        "Total pages": str(article.total_pages) if article.total_pages is not None else "",
        "Page numbers (custom)": article.page_numbers or "",
        "Article number": str(article.article_number) if article.article_number is not None else "",
        "DOI": doi,
        "DOI (URL form)": "https://doi.org/{}".format(doi) if doi else "",
        "Journal code": article.journal.code,
        "File import identifier": str(article.pk),
        "Competing interests": article.competing_interests or "",
        "Rights": article.rights or "",
        "Journal title override": article.publication_title or "",
        "ISSN override": article.ISSN_override or "",
        "Answers to deleted custom fields": "\n".join(orphans),
    }
    if include_files:
        for header, (galley_type, _label, extensions) in schema.GALLEY_TYPES.items():
            galley = galleys.get(galley_type)
            source = stored_path(galley.file) if galley and galley.file else None
            if source:
                path = "{}/{}/{}/{}".format(
                    FILES_FOLDER, article.pk, galley_type,
                    export_name(galley.file.original_filename, extensions),
                )
                files_out.append((source, path))
                data[header] = path
        exported_images = 0
        for name, image in images.items():
            if not name.lower().endswith(schema.IMAGE_EXTENSIONS):
                # An import only reads images from the folder, so a folder of
                # only these would be "a folder with no images".
                continue
            source = stored_path(image)
            if source:
                files_out.append((
                    source,
                    "{}/{}/images/{}".format(FILES_FOLDER, article.pk, export_name(name)),
                ))
                exported_images += 1
        if exported_images:
            data["Galley images"] = "{}/{}/images/".format(FILES_FOLDER, article.pk)

    return data, answers


def stored_path(file_obj):
    """The file's path on disk, or None if it has no article or is missing."""
    path = file_obj.self_article_path() if file_obj else None
    return path if path and os.path.exists(path) else None


def export_name(name, extensions=None):
    """A file name that's safe in a zip and passes the import's own checks:
    no folder separators, and the galley type's extension."""
    name = os.path.basename(str(name or "").replace("\\", "/")) or "file"
    if extensions and not name.lower().endswith(extensions):
        name += extensions[0]
    return name


def cells(data, answers, columns):
    return [
        planner.custom_answer_shown(column.custom_field, answers.get(column.custom_field.pk))
        if column.custom_field is not None
        else data.get(column.header, "")
        for column in columns
    ]


def article_rows(article, columns, include_files, files_out):
    """The rows for one article: its fields and first author, then a row for
    each further author."""
    data, answers = article_data(article, include_files, files_out)
    authors = author_rows(article)
    first = dict(data)
    if authors:
        first.update(authors[0])
    rows = [cells(first, answers, columns)]
    for author in authors[1:]:
        # As the old imports plugin wrote them: the author columns only.
        rows.append(cells(author, {}, columns))
    return rows


def author_rows(article):
    correspondence = article.correspondence_author_id
    rows = []
    for author in planner.article_authors(article):
        primary = planner.primary_affiliation(author)
        organization = primary.organization if primary else None
        country = planner.organization_country(organization)
        rows.append({
            "Author ID": str(author.pk),
            "Author salutation": author.name_prefix,
            "Author given name": author.first_name,
            "Author middle name": author.middle_name,
            "Author surname": author.last_name,
            "Author suffix": author.name_suffix,
            # As Janeway shows them: from the account when the author's own
            # copy is blank (as for authors who submitted through Janeway).
            "Author email": planner.effective(author, "frozen_email"),
            "Author ORCID": planner.effective(author, "frozen_orcid"),
            "Author institution": planner.organization_name(organization),
            "Author ROR": "https://ror.org/{}".format(organization.ror_id)
            if organization and organization.ror_id else "",
            "Author department": primary.department if primary else "",
            "Author country": country.code if country else "",
            "Author biography": planner.effective(author, "frozen_biography"),
            "Author is corporate (Y/N)": "Y" if author.is_corporate else "N",
            "Author is primary (Y/N)": (
                "Y" if correspondence and author.author_id == correspondence else "N"
            ),
        })
    return rows


def export(journal, articles, path_without_extension, file_format, include_files,
           progress=None, file_columns=False):
    """Write an export. Returns the path of the file written: an .xlsx or
    .csv, or a .zip holding it and the galley files. file_columns keeps the
    galley columns without the files (for the template)."""
    columns = schema.columns(journal)
    if not include_files and not file_columns:
        columns = [
            column for column in columns
            if column.kind not in (schema.FILE, schema.FILES)
        ]

    articles = articles.select_related(
        "journal", "section", "license", "primary_issue__issue_type",
    ).prefetch_related(
        keyword_prefetch(), planner.authors_prefetch(), "fieldanswer_set", "galley_set__file", "galley_set__images",
        "identifier_set",
    )
    total = articles.count()
    files_out = []
    rows = []
    for index, article in enumerate(articles.iterator(chunk_size=200), start=1):
        rows.extend(article_rows(article, columns, include_files, files_out))
        if progress:
            progress(index, total)

    folder = os.path.dirname(path_without_extension)
    base = os.path.basename(path_without_extension)
    if file_format == spreadsheets.XLSX:
        sheet_path = os.path.join(folder, base + ".xlsx")
        spreadsheets.write_xlsx(
            sheet_path, {schema.ARTICLES: rows}, {schema.ARTICLES: columns},
            lists=spreadsheets.choice_lists(journal),
            instructions=instructions(journal),
        )
    else:
        sheet_path = os.path.join(folder, base + ".csv")
        spreadsheets.write_csv(sheet_path, [column.header for column in columns], rows)
    if not include_files:
        return sheet_path

    zip_path = os.path.join(folder, base + ".zip")
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.write(sheet_path, os.path.basename(sheet_path))
        if file_format != spreadsheets.XLSX:
            archive.writestr("README.txt", "\n".join(instructions(journal)) + "\n")
        for source, target in files_out:
            archive.write(source, target)
    os.remove(sheet_path)
    return zip_path


def export_filename(journal, prefix="articles"):
    from django.utils import timezone

    return "{}-{}-{}".format(
        journal.code, prefix, timezone.localtime().strftime("%Y%m%d-%H%M"),
    )


def short_title(article):
    return strip_tags(article.title or "")[:80]
