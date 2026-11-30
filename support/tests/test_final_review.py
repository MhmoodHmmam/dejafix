"""Week 21: the independent security review before submission. Each test reproduces one finding."""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

from django.conf import settings
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone

from dejafix.llm import MAX_RETRIES, REQUEST_TIMEOUT_SECONDS
from support import auth, gaps, progress, runner, services
from support.models import Resolution, Ticket
from support.services import approve_resolution, reject_resolution, retire_fix
from support.tests.test_gaps import GapTestCase
from support.tests.test_views import ViewTestCase

PASSWORD = "the-right-password-123"


class LoginFindingTests(TestCase):
    """S1 (admin login not throttled, bursts) and S7 (failed logins left no trace)."""

    @classmethod
    def setUpTestData(cls):
        get_user_model().objects.create_superuser("lead", password=PASSWORD)

    def setUp(self):
        cache.clear()

    def test_admin_login_goes_through_the_throttled_login(self):
        response = self.client.get("/admin/login/?next=/admin/")
        self.assertRedirects(response, "/login/?next=/admin/", fetch_redirect_response=False)
        for _ in range(10):  # a password guess posted to the admin's own form signs nobody in
            posted = self.client.post("/admin/login/", {"username": "lead", "password": PASSWORD})
            self.assertEqual(posted.status_code, 302)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_an_attempt_is_counted_before_the_password_is_checked(self):
        # A burst of parallel posts all read the count before any failure was recorded.
        request = RequestFactory().post("/login/", {"username": "lead"})
        counts_seen = []

        def authenticate(*args, **kwargs):
            counts_seen.append(cache.get(auth._key(request)))
            return None

        with mock.patch("django.contrib.auth.forms.authenticate", authenticate), self.assertLogs("dejafix.security", "WARNING"):
            self.client.post("/login/", {"username": "lead", "password": "wrong"})
        self.assertEqual(counts_seen, [1])

    def test_failed_and_throttled_logins_are_logged_without_secrets(self):
        with self.assertLogs("dejafix.security", "WARNING") as logs:
            for _ in range(6):
                self.client.post("/login/", {"username": "lead", "password": "wrong-guess"})
        output = "\n".join(logs.output)
        self.assertIn("Login failed", output)
        self.assertIn("Login throttled", output)
        self.assertIn("127.0.0.1", output)
        self.assertNotIn("wrong-guess", output)
        self.assertNotIn("lead", output)  # usernames are hashed

    def test_django_security_events_reach_the_log(self):
        self.assertIn("django.security", settings.LOGGING["loggers"])


class StuckClaimTests(ViewTestCase):
    """S4: an error that isn't a MekoError left decisions claimed forever."""

    def test_an_unexpected_error_releases_every_review_claim(self):
        resolution = self.resolved_ticket("T1").resolution
        with mock.patch.object(services, "curate_approved_fix", side_effect=RuntimeError("closed stream")):
            with self.assertRaises(RuntimeError):
                approve_resolution(resolution, user=self.staff, note="Looks right.", session_factory=self.factory)
        resolution.refresh_from_db()
        self.assertEqual((resolution.review_status, resolution.reviewed_by, resolution.human_note), ("pending", None, ""))

        with mock.patch.object(services, "record_human_correction", side_effect=RuntimeError("closed stream")):
            with self.assertRaises(RuntimeError):
                reject_resolution(resolution, user=self.staff, note="Wrong date.", session_factory=self.factory)
        resolution.refresh_from_db()
        self.assertEqual((resolution.review_status, resolution.human_note), ("pending", ""))

        shared = approve_resolution(resolution, user=self.staff, session_factory=self.factory)
        with mock.patch.object(services, "retire_shared_fix", side_effect=RuntimeError("closed stream")):
            with self.assertRaises(RuntimeError):
                retire_fix(shared, user=self.staff, note="Outdated.", session_factory=self.factory)
        shared.refresh_from_db()
        self.assertEqual((shared.retired_at, shared.retired_by, shared.retirement_note), (None, None, ""))


class StuckPublishTests(GapTestCase):
    def test_an_unexpected_error_releases_the_publish_claim(self):
        gap = self.drafted_gap()
        with mock.patch.object(gaps, "publish_article", side_effect=RuntimeError("closed stream")):
            with self.assertRaises(RuntimeError):
                self.publish(gap)
        gap.refresh_from_db()
        self.assertEqual((gap.status, gap.published_by), ("drafted", None))


class RetiredFixToLibrarianTests(GapTestCase):
    """S2: a retired fix still reached the librarian as "human-approved", then the docs."""

    def test_a_retired_fix_is_not_given_to_the_librarian(self):
        fix = self.approve_ticket_fix()
        Resolution.objects.filter(pk=fix.pk).update(promoted_memory_id="mem-1", retired_at=timezone.now(), retirement_note="Outdated.")
        gap = self.make_gap()
        self.assertEqual(gaps.approved_fixes_for(gap), [])
        gap = gaps.draft_gap(gap, llm=self.llm, session_factory=self.factory).gap
        self.assertEqual(gap.status, "needs_author")
        self.assertEqual(self.llm.calls, [])


class ActiveRunTests(ViewTestCase):
    """S5: a run still reporting steps could be taken over once `updated_at` was 5 minutes old."""

    def setUp(self):
        super().setUp()
        cache.clear()
        self.ticket = Ticket.objects.create(external_id="T9", subject="Where is my payout?", body="Pending.", customer="Shop")

    def age_claim(self, minutes: int) -> None:
        Ticket.objects.filter(pk=self.ticket.pk).update(updated_at=timezone.now() - timedelta(minutes=minutes))

    def test_a_run_that_reported_a_step_recently_is_not_taken_over(self):
        self.assertTrue(runner.claim(self.ticket))
        progress.add_step(self.ticket.pk, step="triage", label="Triage", agent="dejafix-triage", tokens=10, ms=5, meko_calls=3)
        self.age_claim(6)
        self.assertFalse(runner.claim(self.ticket))
        self.assertEqual(Ticket.objects.get(pk=self.ticket.pk).status, Ticket.Status.RUNNING)

    def test_the_activity_window_outlasts_the_slowest_claude_call(self):
        slowest_call = timedelta(seconds=REQUEST_TIMEOUT_SECONDS * (MAX_RETRIES + 1))
        self.assertGreater(progress.ACTIVE_RUN_WINDOW, slowest_call)

    def test_a_run_with_no_step_inside_the_window_is_stale(self):
        self.assertTrue(runner.claim(self.ticket))
        progress.add_step(self.ticket.pk, step="triage", label="Triage", agent="dejafix-triage", tokens=10, ms=5, meko_calls=3)
        self.age_claim(30)
        with mock.patch.object(progress.time, "time", return_value=progress.time.time() + 3600):
            self.assertTrue(runner.claim(self.ticket))


class ReviewerNoteTests(TestCase):
    """S6: the reviewer's note could be rewritten in the admin after the decision."""

    @classmethod
    def setUpTestData(cls):
        cls.admin_user = get_user_model().objects.create_superuser("lead", password=PASSWORD)
        ticket = Ticket.objects.create(external_id="T1", subject="s", body="b", customer="c")
        cls.resolution = Resolution.objects.create(ticket=ticket, resolver_agent="a", source="new", confidence=0.9, review_status="pending")

    def readonly(self, status: str) -> tuple[str, ...]:
        reviewed_at = None if status == "pending" else timezone.now()
        Resolution.objects.filter(pk=self.resolution.pk).update(review_status=status, reviewed_at=reviewed_at)
        self.resolution.refresh_from_db()
        request = RequestFactory().get("/admin/")
        request.user = self.admin_user
        return tuple(admin.site._registry[Resolution].get_readonly_fields(request, self.resolution))

    def test_the_note_is_locked_once_the_fix_is_reviewed(self):
        self.assertNotIn("human_note", self.readonly("pending"))
        for status in ("approved", "rejected"):
            with self.subTest(status=status):
                self.assertIn("human_note", self.readonly(status))

    def test_a_locked_note_is_not_changed_by_a_posted_form(self):
        Resolution.objects.filter(pk=self.resolution.pk).update(review_status="approved", reviewed_at=timezone.now(), human_note="Original reason.")
        self.client.force_login(self.admin_user)
        url = reverse("admin:support_resolution_change", args=[self.resolution.pk])
        self.client.post(url, {"human_note": "Rewritten later."})
        self.assertEqual(Resolution.objects.get().human_note, "Original reason.")
