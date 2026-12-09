import socket
from unittest import mock

from django.test import SimpleTestCase

from core import models as core_models
from review import models as review_models

from plugins.batch import records
from plugins.batch.tests.test_batch import csv_upload
from plugins.batch.tests.test_records import REVIEW_HEADER, REVIEWER_HEADER, RecordsTestCase
from plugins.batch.tests.test_round2_records import FakeResponse, fake_pools, png_bytes


def review_row(article, body="Careful work.", editor="ed@example.org", decision="accept"):
    return REVIEW_HEADER + (
        'id,{},kim@example.org,{},1,{},"{}",,2024-01-10,2024-01-12,2024-02-01,open\n'.format(
            article.pk, editor, decision, body,
        )
    )


class ReviewReimportTests(RecordsTestCase):
    def answers(self):
        return list(review_models.ReviewAssignmentAnswer.objects.filter(
            assignment__article=self.article,
        ).values_list("answer", flat=True))

    def test_same_review_with_html_characters_is_unchanged_next_time(self):
        upload = review_row(self.article, body="Good & clear, p < 0.05")
        self.apply(self.check_kind(records.REVIEWS, csv_upload("r.csv", upload)))
        again = self.check_kind(records.REVIEWS, csv_upload("r.csv", upload))
        self.assertEqual(again.summary["unchanged"], 1, self.describe(again))
        self.assertEqual(len(self.answers()), 1)

    def test_other_change_doesnt_add_the_text_again(self):
        self.apply(self.check_kind(records.REVIEWS, csv_upload("r.csv", review_row(self.article))))
        changed = self.check_kind(records.REVIEWS, csv_upload("r.csv", review_row(self.article, decision="reject")))
        self.apply(changed)
        self.assertEqual(self.answers(), ["Careful work."])

    def test_changed_text_replaces_the_answer(self):
        self.apply(self.check_kind(records.REVIEWS, csv_upload("r.csv", review_row(self.article))))
        self.apply(self.check_kind(records.REVIEWS, csv_upload("r.csv", review_row(self.article, body="Revised."))))
        self.assertEqual(self.answers(), ["Revised."])

    def test_editor_email_with_capitals_isnt_a_change(self):
        core_models.Account.objects.create(email="Kim.Ed@example.org", username="kimed")
        upload = review_row(self.article, editor="kim.ed@example.org")
        self.apply(self.check_kind(records.REVIEWS, csv_upload("r.csv", upload)))
        again = self.check_kind(records.REVIEWS, csv_upload("r.csv", upload))
        self.assertEqual(again.summary["unchanged"], 1, self.describe(again))

    def test_new_accounts_and_editor_assignment_are_changes(self):
        job = self.check_kind(records.REVIEWS, csv_upload("r.csv", review_row(self.article)))
        fields = [(c["field"], c["new"]) for c in job.items.get().changes]
        self.assertIn(("Editor assignment", "ed@example.org"), fields)
        self.assertIn(("Account", "New account for ed@example.org, without a name"), fields)
        self.assertIn(("Account", "New account for kim@example.org, without a name"), fields)

    def test_words_for_numbers_are_problems_not_crashes(self):
        job = self.check_kind(records.REVIEWS, csv_upload("r.csv", REVIEW_HEADER + (
            "id,abc,kim@example.org,ed@example.org,first,accept,,,,,,open\n"
        )))
        problems = " ".join(self.problems(job))
        self.assertIn("A Janeway ID must be a whole number", problems)
        self.assertIn("Review round number must be a whole number", problems)


class PeopleFixTests(RecordsTestCase):
    def setUp(self):
        super().setUp()
        core_models.Role.objects.get_or_create(slug="reviewer", defaults={"name": "Reviewer"})

    def test_long_salutation_is_a_problem_at_the_check(self):
        job = self.check_kind(records.REVIEWERS, csv_upload("r.csv", REVIEWER_HEADER + (
            "Professor Dr,Ada,,Lovelace,ada@example.org,,,,\n"
        )))
        self.assertIn("Salutation can be at most 10 characters.", self.problems(job))

    def test_interests_split_on_semicolons_only(self):
        job = self.check_kind(records.REVIEWERS, csv_upload("r.csv", REVIEWER_HEADER + (
            ',Ada,,Lovelace,ada@example.org,,,,"Ecology, marine; Climate"\n'
        )))
        self.apply(job)
        account = core_models.Account.objects.get(email="ada@example.org")
        self.assertEqual(sorted(account.interest.values_list("name", flat=True)), ["Climate", "Ecology, marine"])

    def test_one_contact_per_email(self):
        job = self.check_kind(records.CONTACTS, csv_upload("contacts.csv", (
            "name, email_address, role\n"
            "Ada Lovelace,ada@example.org,Managing editor\n"
            "Ada Lovelace,ada@example.org,Editor in chief\n"
        )))
        self.assertIn("ada@example.org is also on row 2. Each can only be listed once.", self.problems(job))


def public_dns(*args, **kwargs):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]


class ImageFixTests(RecordsTestCase):
    def image_job(self, url="https://example.org/a.png", header="id_type,id,url"):
        return self.check_kind(records.IMAGES, csv_upload("images.csv", "{}\nid,{},{}\n".format(
            header, self.article.pk, url,
        )))

    def test_reimporting_the_same_link_changes_nothing(self):
        open_pool, _calls = fake_pools(FakeResponse(body=png_bytes()))
        with mock.patch("socket.getaddrinfo", public_dns), \
                mock.patch.object(records, "open_pool", open_pool), \
                mock.patch.object(records, "resize_large_image") as resize:
            self.apply(self.image_job())
        resize.assert_called_once()
        self.article.refresh_from_db()
        self.assertTrue(self.article.large_image_file.description.startswith("https://example.org/a.png|"))
        again = self.image_job()
        self.assertEqual(again.summary["unchanged"], 1, self.describe(again))

    def test_internal_addresses_are_refused(self):
        def internal(*args, **kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 80))]

        job = self.image_job("http://metadata.example/latest")
        open_pool, calls = fake_pools()
        with mock.patch("socket.getaddrinfo", internal), mock.patch.object(records, "open_pool", open_pool):
            problems = self.failed_apply_problems(job)
        self.assertEqual(calls, [])
        self.assertIn("Couldn't download", problems)

    def test_redirect_to_internal_address_is_refused(self):
        def resolve(host, *args, **kwargs):
            address = "127.0.0.1" if host == "localhost" else "93.184.216.34"
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 80))]

        job = self.image_job()
        open_pool, calls = fake_pools(FakeResponse(302, headers={"location": "http://localhost:5432/"}))
        with mock.patch("socket.getaddrinfo", resolve), mock.patch.object(records, "open_pool", open_pool):
            problems = self.failed_apply_problems(job)
        self.assertEqual(len(calls), 1)
        self.assertIn("Couldn't download", problems)

    def test_problem_uses_the_header_as_written_and_hides_the_status(self):
        job = self.image_job(header="id_type,id,url")
        open_pool, _calls = fake_pools(FakeResponse(503))
        with mock.patch("socket.getaddrinfo", public_dns), mock.patch.object(records, "open_pool", open_pool):
            plan = records.build_plan(records.kind_for(records.IMAGES), self.journal, self.workbook_of(job))
            records.download_images(plan, self.files_root)
        self.assertEqual(len(plan.prepare), 1, [i.problems for i in plan.items])
        problem = plan.items[0].problems[0]
        self.assertEqual(problem["column"], "url")
        self.assertNotIn("503", problem["message"])

    def failed_apply_problems(self, job):
        from plugins.batch import jobs

        self.assertTrue(job.can_apply, self.describe(job))
        jobs.start_apply(job)
        job.refresh_from_db()
        self.assertFalse(job.is_applied)
        return " ".join(self.problems(job))

    def workbook_of(self, job):
        from plugins.batch import jobs

        return jobs.read_workbook(job)


class PublicUrlTests(SimpleTestCase):
    def test_schemes_and_addresses(self):
        for url in ("ftp://example.org/a.png", "file:///etc/passwd", "https:///nohost"):
            with self.assertRaises(records.DownloadRefused):
                records.check_public_url(url)
        for address in ("10.0.0.1", "192.168.1.1", "127.0.0.1", "::1", "fd00::1", "::ffff:127.0.0.1", "0.0.0.0"):
            family = socket.AF_INET6 if ":" in address else socket.AF_INET
            answer = [(family, socket.SOCK_STREAM, 6, "", (address, 80))]
            with mock.patch("socket.getaddrinfo", return_value=answer), self.assertRaises(records.DownloadRefused):
                records.check_public_url("http://somewhere.example/")
        with mock.patch("socket.getaddrinfo", public_dns):
            records.check_public_url("https://example.org/a.png")
