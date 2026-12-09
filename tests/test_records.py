from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from core import models as core_models
from review import models as review_models
from submission import models as submission_models

from plugins.batch import jobs, records
from plugins.batch.models import ChunkedUpload, Job
from plugins.batch.tests.test_batch import BatchTestCase, csv_upload, zip_bytes

TEAM_HEADER = "Salutation, firstname, middlename, lastname, email_address, department, institution, country, group name\n"
REVIEWER_HEADER = "salutation, firstname, middlename, lastname, email_address, department, institution, country, interests\n"
REVIEW_HEADER = (
    "Identifier type, Identifier, Reviewer email, Editor email, Review round number, "
    "Review recommendation, Review body, Review filename, Date assigned, "
    "Date accepted/started, Date completed, Visibility\n"
)

JATS = b"""<?xml version="1.0" encoding="UTF-8"?>
<article article-type="research-article" xmlns:xlink="http://www.w3.org/1999/xlink">
<front><article-meta>
<article-id pub-id-type="doi">10.5555/jats.1</article-id>
<title-group><article-title>A <italic>JATS</italic> article</article-title></title-group>
<contrib-group><contrib contrib-type="author" corresp="yes"><name><surname>Hopper</surname><given-names>Grace</given-names></name>
<email>grace@example.org</email></contrib></contrib-group>
<pub-date date-type="pub"><day>2</day><month>3</month><year>2024</year></pub-date>
<volume>3</volume><issue>2</issue><fpage>4</fpage><lpage>9</lpage>
<abstract><p>About it.</p></abstract>
<kwd-group><kwd>compilers</kwd></kwd-group>
</article-meta></front>
<body><fig><graphic xlink:href="figures/one.png"/></fig></body>
</article>"""


class RecordsTestCase(BatchTestCase):
    def setUp(self):
        super().setUp()
        # Janeway's install loads these; the test database doesn't.
        for slug, name in (("reviewer", "Reviewer"), ("editor", "Editor"), ("section-editor", "Section Editor")):
            core_models.Role.objects.get_or_create(slug=slug, defaults={"name": name})

    def check_kind(self, import_type, uploaded, **options):
        job = jobs.start_import(self.journal, self.editor, uploaded, dict(options, import_type=import_type))
        job.refresh_from_db()
        return job

    def apply(self, job):
        self.assertTrue(job.can_apply, self.describe(job))
        jobs.start_apply(job)
        job.refresh_from_db()
        self.assertTrue(job.is_applied, self.describe(job))
        return job


class PeopleTests(RecordsTestCase):
    def test_old_editorial_team_file_creates_group_and_member(self):
        job = self.check_kind(records.EDITORIAL_TEAM, csv_upload("team.csv", TEAM_HEADER + (
            "Dr,Ada,,Lovelace,ada@example.org,Maths,Example University,GB,Section editors\n"
        )))
        self.assertEqual(job.summary["create"], 1)
        self.assertIn("isn't on the editorial team yet", " ".join(w["message"] for w in job.items.get().warnings))
        self.apply(job)
        group = core_models.EditorialGroup.objects.get(journal=self.journal, name="Section editors")
        member = group.editorialgroupmember_set.get()
        self.assertEqual(member.user.email, "ada@example.org")
        self.assertEqual(member.user.last_name, "Lovelace")
        self.assertEqual(member.user.institution, "Example University")

    def test_rerunning_the_editorial_team_changes_nothing(self):
        upload = TEAM_HEADER + ",Ada,,Lovelace,ada@example.org,,,,Editors\n"
        self.apply(self.check_kind(records.EDITORIAL_TEAM, csv_upload("team.csv", upload)))
        again = self.check_kind(records.EDITORIAL_TEAM, csv_upload("team.csv", upload))
        self.assertEqual(again.summary["unchanged"], 1)
        self.assertFalse(again.can_apply)

    def test_same_person_in_two_groups_is_fine_but_not_twice_in_one(self):
        job = self.check_kind(records.EDITORIAL_TEAM, csv_upload("team.csv", TEAM_HEADER + (
            ",Ada,,Lovelace,ada@example.org,,,,Editors\n"
            ",Ada,,Lovelace,ada@example.org,,,,Board\n"
            ",Ada,,Lovelace,ada@example.org,,,,editors\n"
        )))
        self.assertEqual(job.summary["error"], 1)
        self.assertIn("is also on row 2", str(self.problems(job)))

    def test_missing_email_and_unknown_country(self):
        job = self.check_kind(records.EDITORIAL_TEAM, csv_upload("team.csv", TEAM_HEADER + (
            ",No,,Email,,,,,Editors\n"
            ",Grace,,Hopper,grace@example.org,,,Narnia,Editors\n"
        )))
        self.assertIn("Email address is empty.", self.problems(job))
        self.assertIn(
            "isn't a country we know",
            " ".join(w["message"] for warnings in job.items.values_list("warnings", flat=True) for w in warnings),
        )

    def test_missing_required_column(self):
        job = self.check_kind(records.EDITORIAL_TEAM, csv_upload("team.csv", "firstname,lastname\nAda,Lovelace\n"))
        self.assertIn("no Email address, Group name columns", str(job.file_problems))

    def test_reviewers_get_the_role_and_interests(self):
        job = self.check_kind(records.REVIEWERS, csv_upload("reviewers.csv", REVIEWER_HEADER + (
            ",Rosalind,,Franklin,rosalind@example.org,,,GB,Crystallography; DNA\n"
        )))
        self.apply(job)
        account = core_models.Account.objects.get(email="rosalind@example.org")
        self.assertTrue(account.check_role(self.journal, "reviewer", staff_override=False))
        self.assertEqual(sorted(account.interest.values_list("name", flat=True)), ["Crystallography", "DNA"])

    def test_blank_cells_leave_an_existing_account_alone(self):
        account = core_models.Account.objects.create(
            email="kept@example.org", username="kept@example.org", first_name="Kept", last_name="Name",
        )
        self.apply(self.check_kind(records.EDITORS, csv_upload("editors.csv", (
            "salutation, firstname, middlename, lastname, email_address, department, institution, country\n"
            ",,,,KEPT@example.org,,,\n"
        ))))
        account.refresh_from_db()
        self.assertEqual((account.first_name, account.last_name), ("Kept", "Name"))
        self.assertTrue(account.check_role(self.journal, "editor", staff_override=False))

    @mock.patch("plugins.batch.records.send_resets")
    def test_password_reset_only_when_asked(self, send_resets):
        upload = REVIEWER_HEADER + ",New,,Person,{}@example.org,,,,\n"
        with self.captureOnCommitCallbacks(execute=True):
            self.apply(self.check_kind(records.REVIEWERS, csv_upload("r.csv", upload.format("one"))))
        send_resets.assert_not_called()
        with self.captureOnCommitCallbacks(execute=True):
            self.apply(self.check_kind(records.REVIEWERS, csv_upload("r.csv", upload.format("two")), send_reset=True))
        send_resets.assert_called_once()
        self.assertEqual([a.email for a in send_resets.call_args[0][2]], ["two@example.org"])

    def test_contacts_are_added_once(self):
        upload = "name, email_address, role\nAda Lovelace,ada@example.org,Managing editor\n"
        self.apply(self.check_kind(records.CONTACTS, csv_upload("contacts.csv", upload)))
        contacts = records.journal_contacts(self.journal).filter(email="ada@example.org")
        self.assertEqual([(c.name, c.role) for c in contacts], [("Ada Lovelace", "Managing editor")])
        again = self.check_kind(records.CONTACTS, csv_upload("contacts.csv", upload))
        self.assertEqual(again.summary["unchanged"], 1)

    def test_a_contacts_name_and_role_are_updated(self):
        upload = "name, email_address, role\nAda Lovelace,ada@example.org,Managing editor\n"
        self.apply(self.check_kind(records.CONTACTS, csv_upload("contacts.csv", upload)))
        self.apply(self.check_kind(records.CONTACTS, csv_upload(
            "contacts.csv", "name, email_address, role\nAda King,ADA@example.org,Editor\n",
        )))
        contacts = records.journal_contacts(self.journal)
        self.assertEqual([(c.name, c.email, c.role) for c in contacts], [("Ada King", "ada@example.org", "Editor")])


class ReviewTests(RecordsTestCase):
    def test_review_with_file_from_the_zip(self):
        rows = REVIEW_HEADER + (
            "id,{},kim@example.org,ed@example.org,1,accept,Careful work.,reviews/kim.pdf,"
            "2024-01-10,2024-01-12,2024-02-01,double-blind\n".format(self.article.pk)
        )
        upload = SimpleUploadedFile("reviews.zip", zip_bytes({
            "reviews.csv": rows, "reviews/kim.pdf": b"%PDF-1.4\n%%EOF\n",
        }))
        job = self.check_kind(records.REVIEWS, upload)
        self.apply(job)
        assignment = review_models.ReviewAssignment.objects.get(article=self.article)
        self.assertEqual(assignment.reviewer.email, "kim@example.org")
        self.assertEqual(assignment.decision, "accept")
        self.assertTrue(assignment.is_complete)
        self.assertEqual(assignment.date_requested.date().isoformat(), "2024-01-10")
        self.assertIsNotNone(assignment.review_file)
        self.assertEqual(
            list(review_models.ReviewAssignmentAnswer.objects.filter(assignment=assignment).values_list("answer", flat=True)),
            ["Careful work."],
        )
        self.assertTrue(review_models.EditorAssignment.objects.filter(article=self.article, editor__email="ed@example.org").exists())

    def test_review_problems(self):
        job = self.check_kind(records.REVIEWS, csv_upload("reviews.csv", REVIEW_HEADER + (
            "id,{},kim@example.org,ed@example.org,1,maybe,,reviews/kim.pdf,2024-31-01,,,secret\n"
            "doi,10.0000/none,kim@example.org,ed@example.org,1,accept,,,,,,open\n".format(self.article.pk)
        )))
        problems = " ".join(self.problems(job))
        self.assertIn("Review recommendation must be one of", problems)
        self.assertIn("Visibility must be one of", problems)
        self.assertIn("isn't a real date", problems)
        self.assertIn("uploaded on its own", problems)
        self.assertIn("There's no article", problems)


class ImageTests(RecordsTestCase):
    def test_image_rows_are_checked_before_downloading(self):
        job = self.check_kind(records.IMAGES, csv_upload("images.csv", (
            "id_type,id,url\n"
            "id,{},https://example.org/a.png\n"
            "id,99999,https://example.org/b.png\n"
            "id,{},not a link\n".format(self.article.pk, self.article.pk)
        )))
        self.assertEqual(job.summary["create"], 1)
        self.assertIn("There's no article", " ".join(self.problems(job)))
        self.assertIn("isn't a web link", " ".join(self.problems(job)))

    def test_failed_download_changes_nothing(self):
        job = self.check_kind(records.IMAGES, csv_upload("images.csv", (
            "id_type,id,url\nid,{},https://example.org/a.png\n".format(self.article.pk)
        )))
        from plugins.batch.tests.test_round2_records import FakeResponse, fake_pools, public_dns

        open_pool, _calls = fake_pools(FakeResponse(404))
        with mock.patch("socket.getaddrinfo", public_dns), mock.patch.object(records, "open_pool", open_pool):
            jobs.start_apply(job)
        job.refresh_from_db()
        self.assertFalse(job.is_applied)
        self.assertIn("Couldn't download", " ".join(self.problems(job)))
        self.article.refresh_from_db()
        self.assertIsNone(self.article.large_image_file)


class JatsTests(RecordsTestCase):
    def test_jats_zip_becomes_a_new_article_with_its_figure(self):
        upload = SimpleUploadedFile("jats.zip", zip_bytes({
            "articles/one.xml": JATS, "articles/figures/one.png": b"\x89PNG\r\n",
        }))
        job = self.check_kind(records.JATS, upload, stage=submission_models.STAGE_PUBLISHED)
        self.assertEqual(job.summary["create"], 1, self.describe(job))
        self.apply(job)
        article = submission_models.Article.objects.get(title__contains="JATS")
        self.assertEqual(article.title, "A <i>JATS</i> article")
        self.assertEqual(article.stage, submission_models.STAGE_PUBLISHED)
        self.assertEqual(article.frozenauthor_set.get().last_name, "Hopper")
        galley = article.galley_set.get()
        self.assertEqual(galley.type, "xml")
        self.assertEqual(galley.images.count(), 1)

    def test_single_xml_file(self):
        job = self.check_kind(records.JATS, SimpleUploadedFile("one.xml", JATS))
        self.assertEqual(job.summary["create"], 1, self.describe(job))
        self.assertIn("isn't in the zip", str(job.summary["file_warnings"]))

    def test_existing_doi_is_an_update(self):
        xml = JATS.replace(b"10.5555/jats.1", b"10.1234/orig.1")
        job = self.check_kind(records.JATS, SimpleUploadedFile("one.xml", xml))
        item = job.items.get()
        self.assertEqual(item.article, self.article)

    def test_not_jats(self):
        job = self.check_kind(records.JATS, SimpleUploadedFile("one.xml", b"<html/>"))
        self.assertIn("no <article-meta>", str(job.file_problems))


class RecordsViewTests(RecordsTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.editor)

    def get(self, name, **kwargs):
        return self.client.get(reverse(name, kwargs=kwargs), SERVER_NAME="testserver")

    def test_each_import_page_and_template(self):
        for code in list(records.KINDS) + [records.JATS]:
            page = self.get("batch_import_type", import_type=code)
            self.assertEqual(page.status_code, 200, code)
        for code, kind in records.KINDS.items():
            response = self.get("batch_records_template", import_type=code)
            self.assertIn(kind.columns[0].header, response.content.decode())

    def test_unknown_type_is_404(self):
        self.assertEqual(self.get("batch_import_type", import_type="nonsense").status_code, 404)

    def test_reset_option_only_on_people_imports(self):
        self.assertContains(self.get("batch_import_type", import_type="reviewers"), 'name="send_reset"')
        self.assertContains(self.get("batch_import_type", import_type="editors"), 'name="send_reset"')
        self.assertNotContains(self.get("batch_import_type", import_type="contacts"), 'name="send_reset"')

    def test_chunked_upload_keeps_the_import_type(self):
        response = self.client.post(
            reverse("batch_upload_start"),
            {"filename": "r.csv", "size": "10", "import_type": "reviewers", "send_reset": "1"},
            SERVER_NAME="testserver",
        )
        self.assertEqual(response.status_code, 200, response.content)
        upload = ChunkedUpload.objects.get()
        self.assertEqual(upload.options, {"import_type": "reviewers", "send_reset": True})
        job = jobs.new_import_job(self.journal, self.editor, "r.csv", upload.options)
        self.assertEqual(job.label, "Reviewers import")
        self.assertEqual(Job.objects.get(pk=job.pk).nouns, ("reviewer", "reviewers"))
