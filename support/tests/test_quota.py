"""Week 20: Meko's plan limits, named clearly (live, week 19: the free tier's quota ran out mid-run).

A quota error is not a passing outage: the limit stays until the Meko plan changes. So the app says
so in plain words, keeps the ticket retryable with nothing half-stored, and the docs say how many
Meko requests each action costs.
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

from django.conf import settings
from django.urls import reverse

from support.models import AgentRun, Resolution, Ticket
from support.services import approve_resolution
from support.tests.test_views import ViewTestCase

# conversation_add_message is the request type the free tier caps (1000 for the account's lifetime).
QUOTA_TOOL, QUOTA_CODE = "conversation_add_message", "free_tier_limit_reached"
PLAN_MESSAGE = "plan limit was reached"


class QuotaOnThePageTests(ViewTestCase):
    def reach_quota(self, tool: str = QUOTA_TOOL, code: str = QUOTA_CODE) -> None:
        self.world.fail_tool, self.world.fail_code = tool, code

    def test_ticket_failed_on_quota_shows_plan_message_and_stays_retryable(self):
        Ticket.objects.create(external_id="T9", subject="Where is my payout?", body="Pending since Friday.", customer="Shop")
        url = reverse("support:ticket_resolve", args=["T9"])
        self.reach_quota()
        with self.assertLogs("dejafix", "WARNING"):
            response = self.client.post(url)
        self.assertContains(response, PLAN_MESSAGE, status_code=503)
        ticket = Ticket.objects.get(external_id="T9")
        self.assertEqual(ticket.status, Ticket.Status.FAILED)
        self.assertTrue(ticket.failed_on_meko_quota)
        self.assertTrue(ticket.is_resolvable)
        self.assertFalse(AgentRun.objects.filter(ticket=ticket).exists())
        self.assertFalse(Resolution.objects.exists())
        # The ticket page says it too, for runs that finished in the background.
        self.assertContains(self.client.get(reverse("support:ticket_detail", args=["T9"])), PLAN_MESSAGE)

        self.world.fail_tool = None
        self.assertRedirects(self.client.post(url), reverse("support:ticket_detail", args=["T9"]))
        self.assertEqual(Ticket.objects.get(external_id="T9").status, Ticket.Status.AWAITING_REVIEW)

    def test_other_failures_keep_the_general_message(self):
        Ticket.objects.create(external_id="T9", subject="s", body="b", customer="c")
        self.reach_quota(code="internal_error")
        with self.assertLogs("dejafix", "WARNING"):
            response = self.client.post(reverse("support:ticket_resolve", args=["T9"]))
        self.assertContains(response, "The agents failed", status_code=502)
        self.assertNotContains(response, PLAN_MESSAGE, status_code=502)
        self.assertFalse(Ticket.objects.get(external_id="T9").failed_on_meko_quota)

    def test_review_actions_on_quota_return_503_and_change_nothing(self):
        self.resolved_ticket("T1")
        for action, tool in (("resolution_approve", "memory_promote"), ("resolution_reject", "memory_add")):
            with self.subTest(action=action):
                self.reach_quota(tool, "FREE_TIER_MEMORY_LIMIT")
                with self.assertLogs("dejafix", "WARNING"):
                    response = self.client.post(reverse(f"support:{action}", args=["T1"]), {"note": "Check the calendar."})
                self.assertContains(response, PLAN_MESSAGE, status_code=503)
                resolution = Resolution.objects.get(ticket__external_id="T1")
                self.assertEqual((resolution.review_status, resolution.human_note), ("pending", ""))
                self.assertEqual(Ticket.objects.get(external_id="T1").status, Ticket.Status.AWAITING_REVIEW)

        self.world.fail_tool = None
        resolution = approve_resolution(Resolution.objects.get(), user=self.staff, session_factory=self.factory)
        self.reach_quota("memory_add")
        with self.assertLogs("dejafix", "WARNING"):
            response = self.client.post(reverse("support:memory_retire", args=[resolution.promoted_memory_id]),
                                        {"note": "Outdated since December."})
        self.assertContains(response, PLAN_MESSAGE, status_code=503)
        self.assertIsNone(Resolution.objects.get().retired_at)


class MekoBudgetTests(ViewTestCase):
    """How many Meko requests each action costs, so a judge knows what a plan's quota allows.

    Counted against the stateful fake, which runs the same pipeline code as live; the table in
    docs/meko-usage.md must match, so the docs can't drift from the code.
    """

    def requests_for(self, action) -> Counter:
        before = len(self.world.events)
        action()
        return Counter(event.removeprefix("meko:") for event in self.world.events[before:] if event.startswith("meko:"))

    def row(self, label: str, requests: Counter) -> str:
        return f"| {label} | {requests[QUOTA_TOOL]} | {sum(requests.values())} |"

    def docs(self) -> str:
        return (Path(settings.BASE_DIR) / "docs" / "meko-usage.md").read_text(encoding="utf-8")

    def test_meko_calls_for_a_new_fix_its_approval_and_a_repeat_match_the_docs(self):
        new = self.requests_for(lambda: self.resolved_ticket("T1"))
        approve = self.requests_for(lambda: self.client.post(reverse("support:resolution_approve", args=["T1"])))
        repeat = self.requests_for(lambda: self.resolved_ticket("T2", body="Weekend bookings not paid out yet."))
        self.assertEqual(Resolution.objects.get(ticket__external_id="T2").source, Resolution.Source.REUSED)
        for line in (
            self.row("Run the agents on a new ticket", new),
            self.row("Approve a fix (shared as collective memory)", approve),
            self.row("Run the agents on a repeat ticket (reuses a shared fix)", repeat),
        ):
            with self.subTest(line=line):
                self.assertIn(line, self.docs())

    def test_meko_calls_for_a_rejection_match_the_docs(self):
        self.resolved_ticket("T1")
        reject = self.requests_for(lambda: self.client.post(
            reverse("support:resolution_reject", args=["T1"]), {"note": "Check the bank holiday calendar first."}))
        self.assertEqual(Resolution.objects.get().review_status, Resolution.Review.REJECTED)
        self.assertIn(self.row("Reject a fix (stored as a correction)", reject), self.docs())
