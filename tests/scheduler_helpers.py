import itertools
from datetime import datetime, timedelta

from app.clock import IST
from app.config import Settings
from app.models import Call, Callback, CampaignEvent, Customer, FollowUp, Policy, Vehicle
from app.services.scheduler.dispatcher import RecordingDispatcher
from app.services.scheduler.tick import tick
from scripts import replay

_keys = itertools.count(1)
NOW = replay.NOON  # 2026-12-17 12:00 IST, inside the calling window
SETTINGS = Settings(service_token="test-token", scheduler_mode="dry_run")


def settings(**kw) -> Settings:
    return Settings(service_token="test-token", **kw)


def at(day: int, hh: int, mm: int = 0) -> datetime:
    return datetime(2026, 12, day, hh, mm, tzinfo=IST)


def make_policy(session, i: int = 1, days: int = 10, *, now: datetime = NOW, policy_type="comprehensive", **customer):
    """A customer with one vehicle and one active policy expiring `days` from `now`."""
    fields = dict(name=f"Cust {i}", phone=f"+91900000{i:04d}", consent=True) | customer
    cust = Customer(**fields)
    vehicle = Vehicle(customer=cust, registration_number=f"MH01AB{i:04d}")
    policy = Policy(
        vehicle=vehicle, insurer="Acme", policy_number=f"P{i}", policy_type=policy_type, status="active",
        expiry_date=(now + timedelta(days=days)).date(),
    )  # fmt: skip
    session.add(policy)
    session.commit()
    return cust, policy


def make_event(session, cust, policy, stage="d7", **kw) -> CampaignEvent:
    event = CampaignEvent(customer_id=cust.id, policy_id=policy.id, campaign_stage=stage, **kw)
    session.add(event)
    session.commit()
    return event


def make_call(session, cust, policy, *, status="completed", verdict=None, ended=None, key=None, **kw) -> Call:
    call = Call(
        customer_id=cust.id, policy_id=policy.id, status=status, verdict=verdict, ended_at=ended or NOW,
        idempotency_key=key or f"test-{next(_keys)}",
        created_at=kw.pop("created_at", NOW), **kw,
    )  # fmt: skip
    session.add(call)
    session.commit()
    return call


def make_follow_up(session, call, kind="escalation", status="open") -> FollowUp:
    row = FollowUp(call_id=call.id, kind=kind, reason="r", status=status)
    session.add(row)
    session.commit()
    return row


def make_callback(session, cust, policy, when, source_call=None, *, status="pending", **kw) -> Callback:
    row = Callback(
        customer_id=cust.id, policy_id=policy.id, scheduled_at=when, status=status,
        source_call_id=source_call.id if source_call else None, **kw,
    )  # fmt: skip
    session.add(row)
    session.commit()
    return row


def run(session, now=NOW, dispatcher=None, cfg=None, **kw):
    """One pass that keeps its writes and rings nothing, with live-only gates off (the default for tests)."""
    kw.setdefault("persist", True)
    kw.setdefault("live_gates", False)
    return tick(session, cfg or SETTINGS, dispatcher or RecordingDispatcher(), now=now, **kw)
