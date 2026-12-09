import os
import re

from django import forms
from django.db.models.functions import Length

from plugins.batch import bulk, conf, exporter, spreadsheets, values

UPLOAD_EXTENSIONS = (".xlsx", ".csv", ".zip", ".xml")

class UploadForm(forms.Form):
    file = forms.FileField(
        label="Spreadsheet or zip",
        help_text="An .xlsx workbook, a CSV file, or a zip containing the "
        "spreadsheet and its galley files.",
        widget=forms.FileInput(attrs={
            "accept": ",".join(UPLOAD_EXTENSIONS),
            "aria-describedby": "upload-help",
            # The name includes the visible "Choose a file", so voice control
            # users can say what they see.
            "aria-labelledby": "upload-label upload-choose",
        }),
    )
    def full_clean(self):
        super().full_clean()
        if self._errors and "file" in self._errors:
            # Tie the error to the field for screen readers.
            self.fields["file"].widget.attrs.update({
                "aria-invalid": "true",
                "aria-describedby": "upload-help upload-error",
            })

    def clean_file(self):
        uploaded = self.cleaned_data["file"]
        message = upload_problem(uploaded.name, uploaded.size)
        if message:
            raise forms.ValidationError(message)
        return uploaded


class ServerFileForm(forms.Form):
    """A file already on the server, for superusers: one too large to
    upload. Only files inside BATCH_SERVER_FOLDER are allowed."""

    path = forms.CharField(
        label="File on the server",
        max_length=1000,
        help_text="Its path inside the server folder, e.g. big-batch.zip or "
        "spring/issue-4.zip.",
        widget=forms.TextInput(attrs={
            "list": "server-files", "autocomplete": "off", "spellcheck": "false",
            "aria-describedby": "server-help",
        }),
    )
    def __init__(self, *args, **kwargs):
        # Drawn on the same page as UploadForm: its own ids keep each label
        # pointing at its own field.
        kwargs.setdefault("auto_id", "server_%s")
        super().__init__(*args, **kwargs)

    def full_clean(self):
        super().full_clean()
        if self._errors and "path" in self._errors:
            self.fields["path"].widget.attrs.update({
                "aria-invalid": "true", "aria-describedby": "server-help server-error",
            })

    def clean_path(self):
        return resolve_server_file(self.cleaned_data["path"])


# How far server_files looks: a few folders down, and a few thousand
# entries, so a big folder can't slow every import page.
SERVER_FILES_DEPTH = 3
SERVER_FILES_SCAN = 5000


def server_files(limit=200):
    """Importable files in the server folder (and its subfolders), newest
    first, as paths relative to it. Only the first SERVER_FILES_SCAN
    entries, SERVER_FILES_DEPTH folders down, are looked at: any file can
    still be imported by typing its path."""
    root = os.path.realpath(conf.server_folder())
    found = []
    scanned = 0
    for folder, subfolders, names in os.walk(root):
        depth = os.path.relpath(folder, root).count(os.sep) + (folder != root)
        if depth >= SERVER_FILES_DEPTH:
            subfolders[:] = []
        else:
            subfolders[:] = sorted(d for d in subfolders if not d.startswith("."))
        for name in names:
            scanned += 1
            if scanned > SERVER_FILES_SCAN:
                break
            if name.startswith(".") or os.path.splitext(name)[1].lower() not in UPLOAD_EXTENSIONS:
                continue
            path = os.path.join(folder, name)
            try:
                found.append((os.path.getmtime(path), os.path.relpath(path, root)))
            except OSError:
                continue
        if scanned > SERVER_FILES_SCAN:
            break
    return [relative for _mtime, relative in sorted(found, reverse=True)[:limit]]


def resolve_server_file(text):
    """The real path of a file in the server folder, or ValidationError.
    Links and ../ are resolved first, so nothing outside the folder can be
    reached."""
    root = os.path.realpath(conf.server_folder())
    text = (text or "").strip()
    if not text:
        raise forms.ValidationError("Give the file's path.")
    path = os.path.realpath(os.path.join(root, text))
    if os.path.commonpath([root, path]) != root or path == root:
        raise forms.ValidationError(
            "Only files in the server folder ({}) can be imported.".format(root)
        )
    if not os.path.isfile(path):
        raise forms.ValidationError("There's no file at {} in the server folder.".format(text))
    extension = os.path.splitext(path)[1].lower()
    if extension not in UPLOAD_EXTENSIONS:
        raise forms.ValidationError("Choose an .xlsx, .csv, .zip or (for JATS) .xml file.")
    if os.path.getsize(path) <= 0:
        raise forms.ValidationError("This file is empty.")
    return path


def upload_problem(name, size):
    """Why a file can't be uploaded, in plain words, or None if it can."""
    extension = os.path.splitext(name)[1].lower()
    if extension in (".xls", ".ods", ".numbers"):
        return (
            "This file can't be read here. Save it as an Excel Workbook (.xlsx) "
            "or as CSV UTF-8, and upload that."
        )
    if extension not in UPLOAD_EXTENSIONS:
        return "Upload an .xlsx, .csv, .zip or (for JATS) .xml file."
    if size > conf.max_upload_bytes():
        return (
            "This file is larger than the {} MB allowed. Split the galley files "
            "across several zips and upload them one at a time.".format(
                conf.max_upload_bytes() // (1024 * 1024),
            )
        )
    if size <= 0:
        return "This file is empty."
    return None


class ExportForm(forms.Form):
    scope = forms.ChoiceField(
        label="Which articles",
        choices=exporter.SCOPE_CHOICES,
        initial=exporter.SCOPE_ALL,
        widget=forms.RadioSelect,
    )
    issue = forms.ModelChoiceField(
        label="Issue",
        queryset=None,
        required=False,
        help_text="Used when exporting the articles in an issue.",
    )
    stage = forms.ChoiceField(
        label="Stage",
        required=False,
        help_text="Only articles at this stage of the workflow.",
    )
    ids = forms.CharField(
        label="Janeway IDs",
        required=False,
        help_text="Separated by commas or spaces, e.g. 12, 15, 30.",
    )
    format = forms.ChoiceField(
        label="Format",
        choices=spreadsheets.FORMATS,
        initial=spreadsheets.XLSX,
        widget=forms.RadioSelect,
        help_text="We recommend Excel: CSV files can't hold the column notes "
        "and drop-downs, and Excel changes dates and IDs when it saves a CSV.",
    )
    files = forms.BooleanField(
        label="Include galley files (PDF, XML, HTML, EPUB and images)",
        required=False,
        help_text="The export becomes a zip, which can be large.",
    )

    def __init__(self, *args, journal=None, **kwargs):
        super().__init__(*args, **kwargs)
        from journal import models as journal_models

        self.fields["stage"].choices = [("", "Any stage")] + exporter.stage_choices(journal)
        for name in ("issue", "stage", "ids", "files"):
            self.fields[name].widget.attrs["aria-describedby"] = (
                "files-help" if name == "files" else "id_{}_help".format(name)
            )
        # Issues only (not collections), newest volume first, then by number.
        self.fields["issue"].queryset = journal_models.Issue.objects.filter(
            journal=journal, issue_type__code="issue",
        ).order_by("-volume", Length("issue").desc(), "-issue", "-date")

    def full_clean(self):
        super().full_clean()
        # Tie each error to its field for screen readers. The templates give
        # each error the id <field id>_error.
        for name in self._errors or {}:
            if name not in self.fields:
                continue
            attrs = self.fields[name].widget.attrs
            attrs["aria-invalid"] = "true"
            attrs["aria-describedby"] = " ".join(
                filter(None, [attrs.get("aria-describedby"), "id_{}_error".format(name)])
            )

    def clean(self):
        cleaned = super().clean()
        scope = cleaned.get("scope")
        if scope == exporter.SCOPE_ISSUE and not cleaned.get("issue"):
            self.add_error("issue", "Choose the issue to export.")
        if scope == exporter.SCOPE_IDS:
            text = cleaned.get("ids") or ""
            parts = [part for part in re.split(r"[\s,;]+", text) if part]
            # ASCII digits only: str.isdigit() also accepts "²", which int()
            # then refuses.
            def is_id(part):
                return bool(re.fullmatch(r"[0-9]{1,10}", part)) and int(part) <= values.MAX_INT

            bad = [part for part in parts if not is_id(part)]
            if bad:
                self.add_error("ids", "These aren't Janeway IDs: {}.".format(", ".join(bad)))
            elif not parts:
                self.add_error("ids", "Enter at least one Janeway ID.")
            cleaned["id_list"] = [int(part) for part in parts if is_id(part)]
        return cleaned

    def job_options(self):
        cleaned = self.cleaned_data
        return {
            "scope": cleaned["scope"],
            "issue": cleaned["issue"].pk if cleaned.get("issue") else None,
            "stage": cleaned.get("stage") or None,
            "ids": cleaned.get("id_list", []),
            "format": cleaned["format"],
            "files": cleaned["files"],
        }


def parse_ids(text):
    """Janeway IDs separated by commas or spaces: (ids, the parts that
    aren't IDs)."""
    parts = [part for part in re.split(r"[\s,;]+", text or "") if part]
    # ASCII digits only: str.isdigit() also accepts "²", which int() refuses.
    good = [
        part for part in parts
        if re.fullmatch(r"[0-9]{1,10}", part) and int(part) <= values.MAX_INT
    ]
    bad = [part for part in parts if part not in good]
    return [int(part) for part in good], bad


class BulkFilterForm(forms.Form):
    """The filters on the batch changes page. Sent by GET, so a filtered
    list can be bookmarked and paged through."""

    q = forms.CharField(label="Title contains", required=False, max_length=300)
    author = forms.CharField(
        label="Author", required=False, max_length=300,
        help_text="A name, email address or ORCID.",
    )
    keyword = forms.CharField(label="Keyword", required=False, max_length=200)
    ids = forms.CharField(
        label="Janeway IDs", required=False, max_length=200000,
        help_text="Separated by commas or spaces.",
    )
    stage = forms.ChoiceField(label="Stage", required=False)
    section = forms.ModelChoiceField(label="Section", queryset=None, required=False, empty_label="Any section")
    issue = forms.ModelChoiceField(label="Issue", queryset=None, required=False, empty_label="Any issue")

    def __init__(self, *args, journal=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["stage"].choices = [("", "Any stage")] + exporter.stage_choices(journal)
        self.fields["section"].queryset = values.journal_sections(journal)
        self.fields["issue"].queryset = bulk.journal_issues(journal)
        for name, field in self.fields.items():
            if field.help_text:
                field.widget.attrs["aria-describedby"] = "id_{}_help".format(name)

    def clean_ids(self):
        ids, bad = parse_ids(self.cleaned_data.get("ids"))
        if bad:
            raise forms.ValidationError("These aren't Janeway IDs: {}.".format(", ".join(bad[:20])))
        self.cleaned_data["id_list"] = ids
        return self.cleaned_data.get("ids")

    def clean(self):
        cleaned = super().clean()
        cleaned.setdefault("id_list", [])
        return cleaned

    @property
    def is_filtered(self):
        return self.is_bound and any(
            value not in (None, "") for name, value in self.data.items() if name in self.fields
        )


SELECTION_TICKED = "ticked"
SELECTION_ALL = "all"


class BulkActionForm(forms.Form):
    """Which articles, and what change. Every action's own fields are in the
    form; only the chosen action's are used."""

    selection = forms.ChoiceField(
        label="Which articles to change",
        choices=(
            (SELECTION_TICKED, "Only the articles I've ticked"),
            (SELECTION_ALL, "Every article that matches the filters"),
        ),
        initial=SELECTION_TICKED,
        widget=forms.RadioSelect,
    )
    article = forms.TypedMultipleChoiceField(required=False, coerce=int)
    action = forms.ChoiceField(label="Change")

    def __init__(self, *args, journal=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.journal = journal
        self.fields["action"].choices = [("", "Choose a change")] + bulk.action_choices()
        self.action_field_names = []
        for key, action in bulk.ACTIONS.items():
            for name, field in action.fields(journal).items():
                self.fields[name] = field
                self.action_field_names.append((name, key))
        # Any number will do here; bulk.chosen_ids keeps only this journal's.
        self.fields["article"].choices = [
            (value, value) for value in (self.data.getlist("article") if self.is_bound else [])
        ]

    def action_bound_fields(self):
        return [(self[name], key) for name, key in self.action_field_names]

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("selection") == SELECTION_TICKED and not cleaned.get("article"):
            raise forms.ValidationError(
                "Tick the articles to change, or choose every article that matches the filters."
            )
        key = cleaned.get("action")
        if key:
            action = bulk.ACTIONS[key]
            # Raises ValidationError({field: message}) if incomplete.
            cleaned["action_options"] = action.options(self.journal, cleaned)
        return cleaned
