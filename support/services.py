"""Ticket workflow services: run the agents, persist their outcome, apply human review.

Meko and Claude are called outside database transactions. Local writes happen afterwards in
one atomic block, so a failure halfway leaves no half-written ticket.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass

from asgiref.sync import async_to_sync
from django.conf import settings
from django.contrib.auth.models import AbstractBaseUser
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from dejafix.agents.casefile import CASE_FILE_STEP_FIELDS, build_case_file
from dejafix.agents.pipeline import (
    PipelineOutcome,
    StepRecord,
    TicketInput,
    curate_approved_fix,
    record_human_correction,
    retire_shared_fix,
    run_pipeline,
)
from dejafix.llm import LLMError, StructuredLLM
from dejafix.meko import MekoCallRecord, MekoConfig, MekoError, MekoSession
from support import progress
from support.models import MAX_NOTE_LENGTH, AgentRun, Resolution, Ticket

logger = logging.getLogger("dejafix.support")
# A fix the reviewer agent escalated (an injection attempt, low confidence, a policy issue) can still
# be approved, but not with one click: the person must say why. The note goes into the case file.
ESCALATED_VERDICT = "escalate"
ESCALATED_NEEDS_NOTE = "The reviewer agent escalated this fix: write why you approve it."

MAX_FAILURE_REASON = 300

SessionFactory = Callable[[list[MekoCallRecord]], MekoSession]


def default_session_factory(calls: list[MekoCallRecord]) -> MekoSession:
    return MekoSession(MekoConfig.from_settings(), observer=calls.append)


def _factory(session_factory: SessionFactory | None) -> SessionFactory:
    # Looked up at call time so tests (and the admin) can swap the module-level default.
    return session_factory or default_session_factory


class ReviewError(Exception):
    """A review action is not allowed in the resolution's current state (maps to HTTP 409)."""


@dataclass(frozen=True)
class ResolveResult:
    ticket: Ticket
    ran: bool
    error: str = ""


def claim_ticket(ticket: Ticket) -> bool:
    """Mark the ticket RUNNING with one conditional UPDATE, so only one run can start.

    New and failed tickets can be claimed, and so can a RUNNING one whose run went stale (the
    server stopped mid-run)."""
    stale_before = timezone.now() - Ticket.STALE_RUN_AFTER
    claimable = Q(status__in=[Ticket.Status.NEW, Ticket.Status.FAILED])
    if not progress.recently_active(ticket.pk):  # a slow run that still reports steps is not taken over
        claimable |= Q(status=Ticket.Status.RUNNING, updated_at__lt=stale_before)
    claimed = Ticket.objects.filter(claimable, pk=ticket.pk).update(
        status=Ticket.Status.RUNNING, failure_reason="", updated_at=timezone.now()
    )
    if claimed:
        progress.start(ticket.pk)
    return bool(claimed)


def _report_step(ticket_pk: int):
    def report(step: StepRecord) -> None:
        usage = step.usage
        progress.add_step(
            ticket_pk, step=step.step, label=step.step.replace("_", " ").capitalize(), agent=step.agent,
            tokens=(usage.input_tokens + usage.output_tokens) if usage else 0, ms=usage.latency_ms if usage else 0,
            meko_calls=step.meko_calls,
        )

    return report


def resolve_ticket(
    ticket: Ticket,
    *,
    llm: StructuredLLM,
    resolver: str = "a",
    session_factory: SessionFactory | None = None,
    already_claimed: bool = False,
) -> ResolveResult:
    """Run the agents on one ticket. Re-running a resolved (or running) ticket is a no-op.

    `already_claimed`: the caller (the background runner) has marked the ticket RUNNING."""
    if not already_claimed and not claim_ticket(ticket):
        return ResolveResult(ticket=ticket, ran=False)

    calls: list[MekoCallRecord] = []
    retired = retired_fix_ids()

    async def run() -> PipelineOutcome:
        async with _factory(session_factory)(calls) as meko:
            return await run_pipeline(
                meko,
                llm,
                TicketInput(ticket.external_id, ticket.subject, ticket.body),
                resolver=resolver,
                trusted_curator=settings.DEJAFIX_CURATOR_AGENT,
                calls=calls,
                on_step=_report_step(ticket.pk),
                retired_fix_ids=retired,
            )

    try:
        outcome = async_to_sync(run)()
    except (MekoError, LLMError) as exc:
        reason = f"{type(exc).__name__}: {exc}"[:MAX_FAILURE_REASON]
        logger.warning("Ticket %s failed: %s", ticket.external_id, reason)
        # Conditional: only this run's claim is released; anything else that happened stays.
        Ticket.objects.filter(pk=ticket.pk, status=Ticket.Status.RUNNING).update(
            status=Ticket.Status.FAILED, failure_reason=reason
        )
        ticket.refresh_from_db()
        return ResolveResult(ticket=ticket, ran=True, error=reason)

    _persist_outcome(ticket, outcome)
    ticket.refresh_from_db()
    return ResolveResult(ticket=ticket, ran=True)


@transaction.atomic
def _persist_outcome(ticket: Ticket, outcome: PipelineOutcome) -> None:
    locked = Ticket.objects.select_for_update().get(pk=ticket.pk)
    if locked.status != Ticket.Status.RUNNING:  # the claim was lost (taken over after going stale)
        return
    for step in outcome.steps:
        AgentRun.objects.update_or_create(
            ticket=locked,
            step=step.step,
            defaults={
                "agent": step.agent,
                "meko_conversation_id": step.conversation_id,
                "decision": step.decision,
                "reasoning": step.reasoning,
                "model": step.usage.model if step.usage else "",
                "input_tokens": step.usage.input_tokens if step.usage else 0,
                "output_tokens": step.usage.output_tokens if step.usage else 0,
                "latency_ms": step.usage.latency_ms if step.usage else 0,
                "meko_calls": step.meko_calls,
            },
        )
    # A retry after FAILED may run fewer steps (e.g. reuse instead of solve): drop stale ones.
    AgentRun.objects.filter(ticket=locked).exclude(step__in=[step.step for step in outcome.steps]).delete()

    reused = outcome.source == Resolution.Source.REUSED
    now = timezone.now()
    Resolution.objects.update_or_create(
        ticket=locked,
        defaults={
            "resolver_agent": outcome.resolver_agent,
            "source": outcome.source,
            "category": outcome.triage.category,
            "problem_signature": outcome.triage.problem_signature,
            "fix_summary": outcome.fix_summary,
            "fix_steps": outcome.fix_steps,
            "customer_reply": outcome.customer_reply,
            "confidence": outcome.confidence,
            "reused_memory_id": outcome.reused_memory_id,
            "reviewer_verdict": outcome.reviewer_verdict,
            "reviewer_reason": outcome.reviewer_reason,
            # A reused fix was approved by a human when it was first curated.
            "review_status": Resolution.Review.APPROVED if reused else Resolution.Review.PENDING,
            "reviewed_at": now if reused else None,
            "reviewed_by": None,
            "human_note": "",
            "promoted_memory_id": "",
        },
    )
    if reused:
        locked.status = Ticket.Status.CLOSED
    elif outcome.escalated:
        locked.status = Ticket.Status.ESCALATED
    else:
        locked.status = Ticket.Status.AWAITING_REVIEW
    locked.failure_reason = ""
    locked.save(update_fields=["status", "failure_reason", "updated_at"])


def approve_resolution(
    resolution: Resolution,
    *,
    user: AbstractBaseUser,
    note: str = "",
    session_factory: SessionFactory | None = None,
) -> Resolution:
    """Human approves a new fix: the curator stores it and promotes it to collective memory."""
    if resolution.source != Resolution.Source.NEW:
        raise ReviewError("Only newly solved fixes need approval.")
    note = note.strip()[:MAX_NOTE_LENGTH]
    if resolution.reviewer_verdict == ESCALATED_VERDICT and not note:
        raise ReviewError(ESCALATED_NEEDS_NOTE)
    # Claim the decision with a conditional UPDATE so two reviewers can't both curate it.
    claimed = Resolution.objects.filter(pk=resolution.pk, review_status=Resolution.Review.PENDING).update(
        review_status=Resolution.Review.APPROVED, reviewed_by=user, reviewed_at=timezone.now(), human_note=note
    )
    if not claimed:
        raise ReviewError("This fix was already reviewed.")

    calls: list[MekoCallRecord] = []
    case_file = _case_file(resolution, decision="approved", note=note)

    async def curate():
        async with _factory(session_factory)(calls) as meko:
            return await curate_approved_fix(
                meko,
                curator_agent=settings.DEJAFIX_CURATOR_AGENT,
                ticket_ref=resolution.ticket.external_id,
                signature=resolution.problem_signature,
                category=resolution.category,
                summary=resolution.fix_summary,
                steps=resolution.fix_steps,
                case_file=case_file,
            )

    try:
        result = async_to_sync(curate)()
    except Exception:
        # Release the claim so the reviewer can retry once Meko is back; the note goes too, as in a rejection.
        # Any failure releases it, not only a MekoError, or the fix would stay claimed for good; it is raised again.
        Resolution.objects.filter(pk=resolution.pk).update(
            review_status=Resolution.Review.PENDING, reviewed_by=None, reviewed_at=None, human_note=""
        )
        raise

    with transaction.atomic():
        Resolution.objects.filter(pk=resolution.pk).update(
            promoted_memory_id=result.memory_id, case_file_hash=result.case_file_hash
        )
        Ticket.objects.filter(pk=resolution.ticket_id).update(status=Ticket.Status.CLOSED, updated_at=timezone.now())
    resolution.refresh_from_db()
    return resolution


def reject_resolution(
    resolution: Resolution,
    *,
    user: AbstractBaseUser,
    note: str,
    session_factory: SessionFactory | None = None,
) -> Resolution:
    """Human rejects a fix with a reason; the reason becomes a learning for future resolvers."""
    note = note.strip()[:MAX_NOTE_LENGTH]
    if not note:
        raise ReviewError("A rejection needs a note explaining what was wrong.")
    claimed = Resolution.objects.filter(pk=resolution.pk, review_status=Resolution.Review.PENDING).update(
        review_status=Resolution.Review.REJECTED, reviewed_by=user, reviewed_at=timezone.now(), human_note=note
    )
    if not claimed:
        raise ReviewError("This fix was already reviewed.")

    calls: list[MekoCallRecord] = []
    case_file = _case_file(resolution, decision="rejected", note=note)

    async def correct():
        async with _factory(session_factory)(calls) as meko:
            return await record_human_correction(
                meko,
                ticket_ref=resolution.ticket.external_id,
                signature=resolution.problem_signature,
                rejected_summary=resolution.fix_summary,
                note=note,
                case_file=case_file,
            )

    try:
        result = async_to_sync(correct)()
    except Exception:  # any failure releases the claim, then is raised again
        Resolution.objects.filter(pk=resolution.pk).update(
            review_status=Resolution.Review.PENDING, reviewed_by=None, reviewed_at=None, human_note=""
        )
        raise

    with transaction.atomic():
        Resolution.objects.filter(pk=resolution.pk).update(case_file_hash=result.case_file_hash)
        Ticket.objects.filter(pk=resolution.ticket_id).update(status=Ticket.Status.ESCALATED, updated_at=timezone.now())
    resolution.refresh_from_db()
    return resolution


def retired_fix_ids() -> frozenset[str]:
    """Meko memory IDs of the shared fixes a human retired; retrieval never offers them."""
    return frozenset(
        Resolution.objects.filter(retired_at__isnull=False).values_list("promoted_memory_id", flat=True)
    )


def retire_fix(
    resolution: Resolution,
    *,
    user: AbstractBaseUser,
    note: str,
    session_factory: SessionFactory | None = None,
) -> Resolution:
    """A human retires a shared fix that turned out wrong or outdated, saying why.

    From then on no resolver reuses it, and the reason is a human correction in Meko that the next
    resolver with the same problem reads. Tickets that already reused it are flagged on their page."""
    note = note.strip()[:MAX_NOTE_LENGTH]
    if not note:
        raise ReviewError("Retiring a fix needs a reason.")
    if resolution.review_status != Resolution.Review.APPROVED or not resolution.promoted_memory_id:
        raise ReviewError("Only a fix in shared memory can be retired.")
    # Claimed with a conditional UPDATE, so two people can't both retire it.
    claimed = Resolution.objects.filter(pk=resolution.pk, retired_at__isnull=True).update(
        retired_at=timezone.now(), retired_by=user, retirement_note=note
    )
    if not claimed:
        raise ReviewError("This fix was already retired.")

    memory_id = resolution.promoted_memory_id
    reused_by = list(
        Resolution.objects.filter(reused_memory_id=memory_id).order_by("id").values_list("ticket__external_id", flat=True)
    )
    case_file = _case_file(
        resolution, decision="retired", note=note, extra={"retired_memory_id": memory_id, "reused_by": reused_by}
    )
    calls: list[MekoCallRecord] = []

    async def retire():
        async with _factory(session_factory)(calls) as meko:
            return await retire_shared_fix(
                meko,
                ticket_ref=resolution.ticket.external_id,
                memory_id=memory_id,
                signature=resolution.problem_signature,
                retired_summary=resolution.fix_summary,
                note=note,
                case_file=case_file,
            )

    try:
        result = async_to_sync(retire)()
    except Exception:
        # Release the claim on any failure, then raise it again: the fix stays shared and can be retired later.
        Resolution.objects.filter(pk=resolution.pk).update(retired_at=None, retired_by=None, retirement_note="")
        raise

    Resolution.objects.filter(pk=resolution.pk).update(retirement_case_file_hash=result.case_file_hash)
    logger.info("Shared fix from ticket %s retired by user %s.", resolution.ticket.external_id, user.pk)
    resolution.refresh_from_db()
    return resolution


def _case_file(resolution: Resolution, *, decision: str, note: str, extra: dict | None = None) -> bytes:
    """The decision record for Meko's artifact store: agent steps and the fix, no ticket text."""
    steps = AgentRun.objects.filter(ticket_id=resolution.ticket_id).order_by("id").values(*CASE_FILE_STEP_FIELDS)
    return build_case_file(
        ticket_ref=resolution.ticket.external_id,
        decision=decision,
        fix={
            "source": resolution.source,
            "category": resolution.category,
            "problem_signature": resolution.problem_signature,
            "fix_summary": resolution.fix_summary,
            "fix_steps": resolution.fix_steps,
            "confidence": resolution.confidence,
            "resolver_agent": resolution.resolver_agent,
            "reviewer_verdict": resolution.reviewer_verdict,
            "reviewer_reason": resolution.reviewer_reason,
        },
        steps=list(steps),
        human_note=note,
        extra=extra,
    )
