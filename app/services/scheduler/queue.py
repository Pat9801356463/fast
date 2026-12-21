"""The scheduler's moving parts: queue calls, hand them over, clean up stuck ones, settle finished ones.

Every function here is safe to repeat and safe to run in two schedulers at once: rows are claimed with
FOR UPDATE SKIP LOCKED, and the database refuses a duplicate reminder or two active calls to one customer.
"""

import logging
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timedelta

from sqlalchemy import exists, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import Settings
from app.models import Call, Callback, CampaignEvent, ConversationTurn, FollowUp
from app.services import agent_tools
from app.services.agent_tools import in_call_window
from app.services.postcall.executor import AUTO
from app.services.scheduler import gates
from app.services.scheduler.dispatcher import Dispatcher
from app.services.scheduler.gates import ACTIVE
from app.services.scheduler.report import TickReport
from app.services.scheduler.windows import after, next_window_start

log = logging.getLogger(__name__)
SCHEDULED = or_(Call.campaign_event_id.is_not(None), Call.callback_id.is_not(None))
BLOCKED = "blocked:"
MAX_DISPATCH_TRIES = 3
QUEUE_STALE = timedelta(hours=12)
BATCH = 50
# Cancelling a promised callback for these reasons must not happen silently.
NEEDS_A_PERSON = {"callback_too_late", "attempts_exhausted"}


# ---- shared helpers


def _attempts(session: Session, *, event_id: int | None = None, callback_id: int | None = None) -> int:
    """Calls made for this reminder or callback. A call stopped by a safety gate never rang, so it does not count."""
    column, value = (Call.campaign_event_id, event_id) if event_id else (Call.callback_id, callback_id)
    return session.scalar(
        select(func.count()).where(column == value, ~func.coalesce(Call.ended_reason, "").like(f"{BLOCKED}%"))
    )


def _latest_call(session: Session, *, event_id: int | None = None, callback_id: int | None = None) -> Call | None:
    column, value = (Call.campaign_event_id, event_id) if event_id else (Call.callback_id, callback_id)
    return session.scalar(select(Call).where(column == value).order_by(Call.id.desc()).limit(1))


def _outcome(call: Call) -> str:
    if call.status in ACTIVE:
        return "active"
    if call.status == "completed":
        if call.processed_at is None:
            return "unscored"  # the post-call scorer has not looked at it yet
        return "missed" if call.next_action == "retry_if_permitted" else "reached"
    return "blocked" if (call.ended_reason or "").startswith(BLOCKED) else "missed"


def _retry_time(settings: Settings, attempts: int, call: Call, now: datetime) -> datetime:
    waits = settings.backoff_hours
    base = call.ended_at or now
    return after(next_window_start(base + timedelta(hours=waits[min(attempts, len(waits)) - 1])), now)


def _finish(call: Call, status: str, reason: str, now: datetime) -> None:
    call.status, call.ended_reason, call.ended_at = status, reason, now


def _in_flight(session: Session) -> int:
    return session.scalar(select(func.count()).where(SCHEDULED, Call.status.in_(ACTIVE)))


# ---- queueing


def _due_callbacks(session: Session, now: datetime) -> list[Callback]:
    in_flight = exists().where(Call.callback_id == Callback.id, Call.status.in_(ACTIVE))
    unscored = exists().where(Call.callback_id == Callback.id, Call.status == "completed", Call.processed_at.is_(None))
    return list(
        session.scalars(
            select(Callback)
            .where(
                Callback.status == "pending",
                Callback.scheduled_at <= now,
                or_(Callback.next_attempt_at.is_(None), Callback.next_attempt_at <= now),
                ~in_flight,
                ~unscored,
            )
            .order_by(Callback.scheduled_at, Callback.id)
            .limit(BATCH)
            .with_for_update(skip_locked=True)
        )
    )


def _due_events(session: Session, now: datetime) -> list[CampaignEvent]:
    return list(
        session.scalars(
            select(CampaignEvent)
            .where(
                CampaignEvent.status == "pending",
                or_(CampaignEvent.next_attempt_at.is_(None), CampaignEvent.next_attempt_at <= now),
            )
            .order_by(CampaignEvent.created_at, CampaignEvent.id)
            .limit(BATCH)
            .with_for_update(skip_locked=True)
        )
    )


def _create_call(
    session: Session, now: datetime, *, customer_id: int, policy_id: int, key: str, event=None, callback=None
):
    call = Call(
        customer_id=customer_id, policy_id=policy_id, idempotency_key=key, status="queued", created_at=now,
        campaign_event_id=event.id if event else None, callback_id=callback.id if callback else None,
    )  # fmt: skip
    try:
        with session.begin_nested():
            session.add(call)
            session.flush()
    except IntegrityError:
        return None  # another scheduler got there, or the customer already has a call in flight
    return call


def _follow_up_for(session: Session, call_id: int | None, reason: str) -> None:
    if call_id and (call := session.get(Call, call_id)):
        agent_tools._follow_up(session, call, "manual_review", AUTO + reason)


def _exhaust_event(session: Session, event: CampaignEvent, attempts: int, last: Call | None) -> None:
    event.status, event.skip_reason = "exhausted", "attempts_exhausted"
    if last:
        agent_tools._follow_up(session, last, "manual_review", AUTO + f"not reached after {attempts} attempts")


def _cancel_callback(session: Session, callback: Callback, reason: str) -> None:
    callback.status, callback.note = "cancelled", reason[:64]
    if reason in NEEDS_A_PERSON:
        _follow_up_for(session, callback.source_call_id, f"callback not made: {reason}")


def _enqueue_one(session, settings, kind, item, now, report, live) -> bool:
    if kind == "callback":
        attempts = _attempts(session, callback_id=item.id)
        gate = gates.evaluate_callback(session, settings, item, now, live=live, attempts=attempts)
        key, ids = f"callback-{item.id}-a{attempts + 1}", dict(callback=item)
    else:
        attempts = _attempts(session, event_id=item.id)
        gate = gates.evaluate_stage(session, settings, item, now, live=live, attempts=attempts)
        key, ids = f"renewal-{item.id}-a{attempts + 1}", dict(event=item)

    if gate.action == "skip":
        report.skipped[gate.reason] += 1
        if kind == "callback":
            _cancel_callback(session, item, gate.reason)
        elif gate.reason == "attempts_exhausted":
            _exhaust_event(session, item, attempts, _latest_call(session, event_id=item.id))
        else:
            item.status, item.skip_reason = "skipped", gate.reason
        return False
    if gate.action == "hold":
        report.held[gate.reason] += 1
        item.next_attempt_at = gate.until
        return False

    call = _create_call(session, now, customer_id=item.customer_id, policy_id=item.policy_id, key=key, **ids)
    if call is None:
        report.held["call_in_progress"] += 1
        item.next_attempt_at = now + timedelta(minutes=10)
        return False
    item.next_attempt_at = None
    if kind == "stage":
        item.status = "active"
    return True


def enqueue_due(session: Session, settings: Settings, now: datetime, report: TickReport, *, live: bool) -> None:
    """Queue calls for what is due, callbacks first because the customer asked for them. Capacity is
    shared: no more calls in flight than the voice workers and SIP trunk can take."""
    room = min(settings.max_concurrent_calls - _in_flight(session), settings.max_dispatch_per_tick)
    made = 0
    for kind, fetch in (("callback", _due_callbacks), ("stage", _due_events)):
        while made < room and (batch := fetch(session, now)):
            for item in batch:
                if made >= room:
                    report.deferred_by_capacity += 1
                    continue
                made += _enqueue_one(session, settings, kind, item, now, report, live)
    report.enqueued += made


# ---- hand-over


def dispatch_queued(
    session: Session,
    settings: Settings,
    now: datetime,
    dispatcher: Dispatcher,
    report: TickReport,
    *,
    live: bool,
    checkpoint: Callable[[], None],
) -> None:
    if not in_call_window(now):
        return  # nothing is handed over outside the calling window, even if it was queued inside it
    ids = list(
        session.scalars(
            select(Call.id)
            .where(Call.status == "queued", Call.dispatched_at.is_(None), SCHEDULED)
            .order_by(Call.id)
            .limit(settings.max_dispatch_per_tick)
            .with_for_update(skip_locked=True)
        )
    )
    if not ids:
        return
    session.execute(update(Call).where(Call.id.in_(ids)).values(dispatched_at=now))
    checkpoint()  # claimed: another scheduler will not pick these up while we hand them over

    to_send = []
    for call in session.scalars(select(Call).where(Call.id.in_(ids)).order_by(Call.id)):
        if blockers := gates.dispatch_blockers(session, settings, call, live):
            _finish(call, "failed", BLOCKED + blockers[0], now)
            report.skipped[blockers[0]] += 1
        else:
            to_send.append(call.id)
    results = dispatcher.dispatch(to_send) if to_send else {}
    for call in session.scalars(select(Call).where(Call.id.in_(to_send)).order_by(Call.id)):
        if results.get(call.id) is None:
            report.dispatched += 1
            continue
        call.dispatched_at, call.dispatch_attempts = None, call.dispatch_attempts + 1
        report.dispatch_failed += 1
        if call.dispatch_attempts >= MAX_DISPATCH_TRIES:
            _finish(call, "failed", "dispatch_error", now)
    checkpoint()


# ---- cleanup


def sweep(session: Session, settings: Settings, now: datetime, report: TickReport) -> None:
    """End calls that can no longer end themselves: handed over but never picked up, or worker died."""
    gone = now - timedelta(minutes=settings.dispatch_timeout_minutes)
    stuck = session.scalars(
        select(Call)
        .where(SCHEDULED, Call.status.in_(("queued", "dialing")), Call.dispatched_at < gone)
        .with_for_update(skip_locked=True)
    )
    for call in stuck:
        reason = "not_picked_up" if call.status == "queued" else "stuck_dialing"
        _finish(call, "failed", reason, now)
        report.swept[reason] += 1

    dead = now - timedelta(minutes=settings.stuck_in_progress_minutes)
    for call in session.scalars(
        select(Call)
        .where(SCHEDULED, Call.status == "in_progress", func.coalesce(Call.started_at, Call.dispatched_at) < dead)
        .with_for_update(skip_locked=True)
    ):
        spoke = session.scalar(
            select(func.count()).where(ConversationTurn.call_id == call.id, ConversationTurn.speaker == "customer")
        )
        # A call the customer took part in is scored from its transcript; one with nobody on it is a miss.
        _finish(call, "completed" if spoke else "failed", "worker_lost", now)
        report.swept["worker_lost"] += 1

    for call in session.scalars(
        select(Call)
        .where(SCHEDULED, Call.status == "queued", Call.dispatched_at.is_(None), Call.created_at < now - QUEUE_STALE)
        .with_for_update(skip_locked=True)
    ):
        _finish(call, "failed", "queue_stale", now)
        report.swept["queue_stale"] += 1


# ---- settling finished calls back onto their reminder or callback


def settle(session: Session, settings: Settings, now: datetime, report: TickReport) -> None:
    for event in session.scalars(
        select(CampaignEvent).where(CampaignEvent.status == "active").with_for_update(skip_locked=True)
    ):
        call = _latest_call(session, event_id=event.id)
        if call is None:
            event.status = "pending"
            continue
        outcome = _outcome(call)
        if outcome == "unscored":
            report.awaiting_score += 1
        elif outcome == "reached":
            event.status = "done"
            report.settled["reminder_done"] += 1
        elif outcome == "blocked":
            event.status, event.next_attempt_at = "pending", None  # the gates decide what happens next
            report.settled["blocked"] += 1
        elif outcome == "missed":
            attempts = _attempts(session, event_id=event.id)
            if attempts >= settings.max_attempts:
                _exhaust_event(session, event, attempts, call)
                report.settled["exhausted"] += 1
            else:
                event.status, event.next_attempt_at = "pending", _retry_time(settings, attempts, call, now)
                report.settled["retry"] += 1

    called = exists().where(Call.callback_id == Callback.id)
    for callback in session.scalars(
        select(Callback).where(Callback.status == "pending", called).with_for_update(skip_locked=True)
    ):
        call = _latest_call(session, callback_id=callback.id)
        outcome = _outcome(call)
        if outcome == "unscored":
            report.awaiting_score += 1
        elif outcome == "reached":
            callback.status = "done"
            report.settled["callback_done"] += 1
        elif outcome == "blocked":
            callback.next_attempt_at = None
        elif outcome == "missed":
            attempts = _attempts(session, callback_id=callback.id)
            if attempts >= settings.max_attempts:
                callback.status, callback.note = "cancelled", "not_reached"
                _follow_up_for(session, callback.source_call_id, f"callback not reached after {attempts} attempts")
                report.settled["callback_exhausted"] += 1
            elif callback.next_attempt_at is None:
                # Set once. Settle looks at this callback on every pass until the retry is queued, and
                # moving the time again each pass would keep pushing the retry a minute into the future.
                callback.next_attempt_at = _retry_time(settings, attempts, call, now)


# ---- people


def assign_follow_ups(session: Session, settings: Settings, now: datetime, report: TickReport) -> None:
    """Give each unassigned open follow-up to whoever has the fewest. Does nothing without ESCALATION_ASSIGNEES."""
    people = settings.assignees
    if not people:
        return
    load = Counter({p: 0 for p in people})
    rows = session.execute(
        select(FollowUp.assigned_to, func.count())
        .where(FollowUp.status == "open", FollowUp.assigned_to.in_(people))
        .group_by(FollowUp.assigned_to)
    )
    load.update(dict(rows.all()))
    for row in session.scalars(
        select(FollowUp)
        .where(FollowUp.status == "open", FollowUp.assigned_to.is_(None))
        .order_by(FollowUp.created_at, FollowUp.id)
        .with_for_update(skip_locked=True)
    ):
        name = min(people, key=lambda p: (load[p], p))
        row.assigned_to, row.assigned_at = name, now
        load[name] += 1
        report.assigned += 1
