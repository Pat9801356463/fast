"""Backend logic behind the voice agent's tools and dialing gates.

The LLM only asks. Every rule is checked here.
"""

import logging
from datetime import date, datetime, time, timedelta

import httpx
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.clock import IST
from app.config import Settings
from app.models import Call, Callback, ConversationMemory, ConversationTurn, Customer, FollowUp, Policy
from app.phone import normalize_phone
from app.services import intents
from app.services.policies import is_superseded

log = logging.getLogger(__name__)

CALL_WINDOW = (time(9, 5), time(21, 0))
PRICE_CONCERN_REASON = "price concern"  # the post-call pipeline tells a price escalation from a human request by this
FINISHED = {"completed", "failed", "no_answer", "voicemail"}


def now_ist() -> datetime:
    return datetime.now(IST)


def in_call_window(moment: datetime) -> bool:
    return CALL_WINDOW[0] <= moment.astimezone(IST).time() < CALL_WINDOW[1]


def gate_failures(session: Session, call: Call, settings: Settings) -> list[str]:
    """Reasons this call must not ring a phone. Empty means it may."""
    customer = session.get(Customer, call.customer_id)
    policy = session.get(Policy, call.policy_id)
    allowed = {normalize_phone(p) for p in settings.dial_allowlist.split(",") if p.strip()}
    checks = [
        (call.status != "queued", f"call is already {call.status}"),
        (customer.do_not_call, "customer is on do-not-call"),
        (not customer.consent, "customer has not consented"),
        (policy.status != "active" or is_superseded(session, policy.id), "policy does not need renewal"),
        (customer.is_synthetic, "synthetic customer: never dialed"),
        (not in_call_window(now_ist()), "outside calling hours (09:05-21:00 IST)"),
        (customer.phone not in allowed, "number is not in DIAL_ALLOWLIST"),
    ]
    return [reason for failed, reason in checks if failed]


def context(session: Session, call: Call) -> dict:
    customer = session.get(Customer, call.customer_id)
    last_seq = session.scalar(select(func.max(ConversationTurn.seq)).where(ConversationTurn.call_id == call.id))
    return {
        "call_id": call.id,
        "status": call.status,
        "next_seq": 0 if last_seq is None else last_seq + 1,
        "customer": {"name": customer.name, "phone": customer.phone},
        "policy": get_customer_policy(session, call),
        "previous": get_previous_context(session, call),
    }


def add_turn(session: Session, call: Call, seq: int, speaker: str, text: str) -> tuple[ConversationTurn, bool]:
    """Store a turn once. Customer turns also drive the opt-out and price flags."""
    existing = session.scalar(
        select(ConversationTurn).where(ConversationTurn.call_id == call.id, ConversationTurn.seq == seq)
    )
    if existing:
        if (existing.speaker, existing.text) != (speaker, text):
            raise HTTPException(409, "a different turn already has this seq")
        return existing, False
    turn = ConversationTurn(call_id=call.id, seq=seq, speaker=speaker, text=text)
    session.add(turn)
    if speaker == "customer":
        if intents.is_opt_out(text):
            _opt_out(session, call)
        if intents.is_price_objection(text):
            call.price_objection = True
        elif call.price_objection and intents.asks_for_link(text):
            call.price_objection = False
    return turn, True


def get_customer_policy(session: Session, call: Call) -> dict:
    policy = session.get(Policy, call.policy_id)
    vehicle = policy.vehicle
    return {
        "insurer": policy.insurer,
        "policy_type": policy.policy_type.replace("_", " "),
        "premium": None if policy.premium is None else float(policy.premium),
        "expiry_date": policy.expiry_date.isoformat(),
        "days_to_expiry": (policy.expiry_date - now_ist().date()).days,
        "status": policy.status,
        "vehicle": " ".join(filter(None, [vehicle.make, vehicle.model])) or "gaadi",
        "registration_last4": vehicle.registration_number[-4:],
    }


def get_previous_context(session: Session, call: Call) -> dict:
    summaries = session.scalars(
        select(ConversationMemory.summary)
        .where(ConversationMemory.customer_id == call.customer_id, ConversationMemory.call_id != call.id)
        .order_by(ConversationMemory.id.desc())
        .limit(5)
    ).all()
    previous = session.scalars(
        select(Call)
        .where(Call.customer_id == call.customer_id, Call.id < call.id, Call.status.in_(FINISHED))
        .order_by(Call.id.desc())
        .limit(3)
    ).all()
    pending = session.scalars(
        select(Callback).where(Callback.customer_id == call.customer_id, Callback.status == "pending")
    ).all()
    open_follow_ups = session.scalars(
        select(FollowUp.kind)
        .join(Call, FollowUp.call_id == Call.id)
        .where(Call.customer_id == call.customer_id, Call.id != call.id, FollowUp.status == "open")
        .distinct()
    ).all()
    return {
        "summaries": list(summaries),
        "previous_calls": [
            {"date": c.created_at.astimezone(IST).date().isoformat(), "status": c.status, "verdict": c.verdict}
            for c in previous
        ],
        "last_verdict": next((c.verdict for c in previous if c.verdict), None),
        "open_follow_ups": sorted(open_follow_ups),
        "pending_callbacks": [c.scheduled_at.astimezone(IST).isoformat(timespec="minutes") for c in pending],
    }


def resolve_when(day: str, clock: str, now: datetime) -> datetime:
    """Turn "kal" + "15:30" into an IST timestamp. Date arithmetic never happens in the LLM."""
    offsets = {"today": 0, "aaj": 0, "tomorrow": 1, "kal": 1, "day_after_tomorrow": 2, "parso": 2}
    key = day.strip().lower().replace(" ", "_")
    try:
        target = now.date() + timedelta(days=offsets[key]) if key in offsets else date.fromisoformat(key)
        return datetime.combine(target, time.fromisoformat(clock.strip()).replace(tzinfo=None), IST)
    except ValueError:
        raise ValueError("day must be today, tomorrow, day_after_tomorrow or YYYY-MM-DD; time HH:MM") from None


def schedule_callback(session: Session, call: Call, day: str, clock: str) -> dict:
    now = now_ist()
    try:
        when = resolve_when(day, clock, now)
    except ValueError as exc:
        return {"ok": False, "message": str(exc)}
    if not now < when <= now + timedelta(days=30):
        return {"ok": False, "message": "time must be in the future and within 30 days"}
    if not in_call_window(when):
        return {"ok": False, "message": "we only call between 9:05 AM and 9 PM"}
    upsert_callback(session, call, when)
    return {"ok": True, "scheduled_at": when.isoformat(timespec="minutes"), "message": "callback saved"}


def upsert_callback(session: Session, call: Call, when: datetime) -> Callback:
    """One open callback per customer and policy: a newer request moves it rather than adding a second."""
    pending = session.scalar(
        select(Callback).where(
            Callback.customer_id == call.customer_id,
            Callback.policy_id == call.policy_id,
            Callback.status == "pending",
        )
    )
    if pending:
        pending.scheduled_at, pending.source_call_id = when, call.id
        return pending
    row = Callback(customer_id=call.customer_id, policy_id=call.policy_id, source_call_id=call.id, scheduled_at=when)
    session.add(row)
    return row


def _follow_up(session: Session, call: Call, kind: str, reason: str) -> FollowUp:
    row = session.scalar(select(FollowUp).where(FollowUp.call_id == call.id, FollowUp.kind == kind))
    if row is None:
        row = FollowUp(call_id=call.id, kind=kind, reason=reason[:500], status="open")
        session.add(row)
        session.flush()
    return row


def request_human_agent(session: Session, call: Call, reason: str) -> dict:
    _follow_up(session, call, "escalation", reason)
    return {"ok": True, "message": "a team member will call back"}


def record_price_objection(session: Session, call: Call) -> dict:
    call.price_objection = True
    _follow_up(session, call, "escalation", PRICE_CONCERN_REASON)
    return {"ok": True, "message": "noted; offer a team member and promise no discount"}


def _opt_out(session: Session, call: Call) -> None:
    session.get(Customer, call.customer_id).do_not_call = True
    for row in session.scalars(
        select(Callback).where(Callback.customer_id == call.customer_id, Callback.status == "pending")
    ):
        row.status = "cancelled"


def mark_do_not_call(session: Session, call: Call) -> dict:
    _opt_out(session, call)
    return {"ok": True, "message": "number will not be called again"}


def _confirmed(session: Session, call: Call) -> bool:
    """The last customer turn must ask for the link, or say yes right after we offered it."""
    turns = session.scalars(
        select(ConversationTurn).where(ConversationTurn.call_id == call.id).order_by(ConversationTurn.seq.desc())
    ).all()
    index = next((i for i, t in enumerate(turns) if t.speaker == "customer"), None)
    if index is None:
        return False
    reply = turns[index].text
    if intents.asks_for_link(reply):
        return True
    offer = next((t.text for t in turns[index + 1 :] if t.speaker == "agent"), "")
    return intents.mentions_link(offer) and intents.is_affirmative(reply)


def send_renewal_link(session: Session, call: Call, settings: Settings) -> dict:
    customer = session.get(Customer, call.customer_id)
    policy = session.get(Policy, call.policy_id)
    if customer.do_not_call or policy.status != "active":
        return {"ok": False, "message": "a link cannot be sent for this customer or policy"}
    if call.price_objection:
        return {"ok": False, "message": "price concern is open: offer a team member, promise no discount"}
    if not _confirmed(session, call):
        return {"ok": False, "message": "ask clearly whether to send the renewal link, and wait for a yes"}

    row = _follow_up(session, call, "renewal_link", "customer confirmed on call")
    deliver_renewal_link(session, call, row, settings)
    if row.status == "closed":
        return {"ok": True, "message": "link sent"}
    # Never claim it was sent when it has only been queued.
    return {"ok": True, "message": "request noted; the team will send the link"}


def deliver_renewal_link(session: Session, call: Call, row: FollowUp, settings: Settings) -> bool:
    """Post a confirmed link request to the messaging webhook. Safe to repeat: the receiver gets an
    idempotency key. A follow-up that stays open is for a human to send."""
    customer = session.get(Customer, call.customer_id)
    if row.status != "open" or not settings.renewal_link_webhook_url or customer.is_synthetic:
        return False
    payload = {"call_id": call.id, "policy_id": call.policy_id, "phone": customer.phone}
    try:
        httpx.post(
            settings.renewal_link_webhook_url,
            json=payload,
            headers={"Idempotency-Key": f"renewal-link-{call.id}"},
            timeout=4,
        ).raise_for_status()
    except httpx.HTTPError as exc:
        log.warning("renewal link delivery failed for call %s: %s", call.id, type(exc).__name__)
        return False
    row.status = "closed"
    return True
