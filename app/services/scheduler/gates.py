"""Should this customer be called now? One answer per piece of work: call, skip for good, or hold.

Order matters. Permanent reasons come first, so a customer who opted out is never merely "held".
The voice worker re-checks the safety gates when it claims the call; these decide what to offer it.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.clock import IST
from app.config import Settings
from app.models import Call, Callback, CampaignEvent, Customer, FollowUp, Policy
from app.phone import normalize_phone
from app.services.agent_tools import in_call_window
from app.services.policies import is_superseded
from app.services.scheduler.windows import after, day_bounds, next_window_start, stage_for

ACTIVE = ("queued", "dialing", "in_progress")
# A callback is something the customer asked for, so a person who is merely handling the case
# (an escalation, a link) does not block it. Doubt about the number or the renewal does.
BLOCKS_CALLBACK = {"manual_review", "verify_renewal"}


@dataclass(frozen=True)
class Gate:
    action: Literal["call", "skip", "hold"]
    reason: str = ""
    until: datetime | None = None


CALL = Gate("call")


def skip(reason: str) -> Gate:
    return Gate("skip", reason)


def hold(reason: str, until: datetime) -> Gate:
    return Gate("hold", reason, until)


def allowlist(settings: Settings) -> set[str]:
    return {normalize_phone(p) for p in settings.dial_allowlist.split(",") if p.strip()}


def _has_verdict(
    session: Session, verdicts: tuple[str, ...], *, policy_id: int | None = None, customer_id: int | None = None
) -> bool:
    query = select(Call.id).where(Call.verdict.in_(verdicts)).limit(1)
    if policy_id is not None:
        query = query.where(Call.policy_id == policy_id)
    if customer_id is not None:
        query = query.where(Call.customer_id == customer_id)
    return session.scalar(query) is not None


def _open_follow_up_kinds(session: Session, customer_id: int) -> set[str]:
    query = (
        select(FollowUp.kind)
        .join(Call, FollowUp.call_id == Call.id)
        .where(Call.customer_id == customer_id, FollowUp.status == "open")
    )
    return set(session.scalars(query))


def _last_conversation(session: Session, customer_id: int) -> datetime | None:
    """When the customer last really talked to us. A completed call that is not yet scored counts: wait."""
    return session.scalar(
        select(func.max(Call.ended_at)).where(
            Call.customer_id == customer_id,
            Call.status == "completed",
            (Call.verdict.is_(None)) | (Call.verdict != "unreachable"),
        )
    )


def _reminders_today(session: Session, customer_id: int, now: datetime) -> int:
    start, end = day_bounds(now)
    return session.scalar(
        select(func.count()).where(
            Call.customer_id == customer_id,
            Call.campaign_event_id.is_not(None),
            Call.created_at >= start,
            Call.created_at < end,
        )
    )


def active_call_exists(session: Session, customer_id: int) -> bool:
    return (
        session.scalar(select(Call.id).where(Call.customer_id == customer_id, Call.status.in_(ACTIVE)).limit(1))
        is not None
    )


def _shared(
    session: Session, settings: Settings, customer: Customer, policy: Policy, now: datetime, attempts: int
) -> Gate | None:
    if customer.do_not_call:
        return skip("do_not_call")
    if policy.status != "active" or is_superseded(session, policy.id):
        return skip("policy_no_longer_needs_renewal")
    if _has_verdict(session, ("wrong_person",), customer_id=customer.id):
        return skip("wrong_person_number")  # the number belongs to someone else, for every policy
    for verdict in ("not_interested", "renewal_claimed"):
        if _has_verdict(session, (verdict,), policy_id=policy.id):
            return skip(f"verdict_{verdict}")
    if attempts >= settings.max_attempts:
        return skip("attempts_exhausted")
    if not customer.consent:
        return hold("no_consent", now + timedelta(hours=6))
    return None


def _last_gates(session: Session, settings: Settings, customer: Customer, now: datetime, live: bool) -> Gate:
    if live and customer.is_synthetic:
        return hold("synthetic_customer", now + timedelta(days=1))
    if live and customer.phone not in allowlist(settings):
        return hold("not_in_allowlist", now + timedelta(days=1))
    if active_call_exists(session, customer.id):
        return hold("call_in_progress", now + timedelta(minutes=10))
    if not in_call_window(now):
        return hold("outside_window", next_window_start(now))
    return CALL


def evaluate_stage(
    session: Session, settings: Settings, event: CampaignEvent, now: datetime, *, live: bool, attempts: int
) -> Gate:
    customer, policy = session.get(Customer, event.customer_id), session.get(Policy, event.policy_id)
    if customer.do_not_call or policy.status != "active":
        return _shared(session, settings, customer, policy, now, attempts)
    if stage_for((policy.expiry_date - now.astimezone(IST).date()).days) != event.campaign_stage:
        return skip("stage_passed")  # the policy has moved on; the next stage has its own event
    if gate := _shared(session, settings, customer, policy, now, attempts):
        return gate
    if _open_follow_up_kinds(session, customer.id):
        return hold("human_owns_case", now + timedelta(hours=1))
    pending = session.scalar(
        select(Callback).where(
            Callback.customer_id == customer.id, Callback.policy_id == policy.id, Callback.status == "pending"
        )
    )
    if pending:
        return hold("callback_pending", after(pending.scheduled_at + timedelta(hours=2), now))
    last = _last_conversation(session, customer.id)
    if last and now < last + timedelta(days=settings.min_days_after_conversation):
        return hold(
            "recent_conversation",
            after(next_window_start(last + timedelta(days=settings.min_days_after_conversation)), now),
        )
    if _reminders_today(session, customer.id, now) >= settings.max_calls_per_customer_per_day:
        return hold("daily_cap", after(next_window_start(day_bounds(now)[1]), now))
    return _last_gates(session, settings, customer, now, live)


def evaluate_callback(
    session: Session, settings: Settings, callback: Callback, now: datetime, *, live: bool, attempts: int
) -> Gate:
    customer, policy = session.get(Customer, callback.customer_id), session.get(Policy, callback.policy_id)
    if gate := _shared(session, settings, customer, policy, now, attempts):
        return gate
    if now > callback.scheduled_at + timedelta(hours=settings.callback_grace_hours):
        return skip("callback_too_late")  # too stale to dial; a person decides
    if _open_follow_up_kinds(session, customer.id) & BLOCKS_CALLBACK:
        return hold("needs_review_first", now + timedelta(hours=1))
    return _last_gates(session, settings, customer, now, live)


def dispatch_blockers(session: Session, settings: Settings, call: Call, live: bool) -> list[str]:
    """Checked again at the moment of hand-over, because minutes may have passed since the call was queued."""
    customer, policy = session.get(Customer, call.customer_id), session.get(Policy, call.policy_id)
    checks = [
        (customer.do_not_call, "do_not_call"),
        (not customer.consent, "no_consent"),
        (policy.status != "active" or is_superseded(session, policy.id), "policy_no_longer_needs_renewal"),
        (live and customer.is_synthetic, "synthetic_customer"),
        (live and customer.phone not in allowlist(settings), "not_in_allowlist"),
    ]
    return [code for failed, code in checks if failed]
