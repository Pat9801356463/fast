"""Run the real scheduler for weeks of simulated time against a pretend world, and check the rules.

Usage: python -m scripts.simulate [--customers 500] [--days 35] [--seed 7] [--step-minutes 30]

The pretend world answers or ignores calls, drops workers, opts customers out, renews policies on
its own, revokes consent, and has staff who close follow-ups after a few days. After every call is
handed over, an independent check (plain queries, not the scheduler's own gate code) confirms the
call should have been allowed: inside the calling window, customer reachable, nothing owed to a
person, not too many reminders, and so on. Exit status is 1 if any rule was broken.

It truncates every table, so it only runs on a database named *test* or *replay*. The customers are
synthetic. Outcomes are drawn from made-up odds, so the call volumes say nothing about real
campaigns: what it shows is that the rules hold under churn.
"""

import argparse
import random
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.clock import IST
from app.config import Settings
from app.models import Base, Call, Callback, CampaignEvent, Customer, FollowUp, Policy, Vehicle
from app.services import agent_tools
from app.services.scheduler.dispatcher import RecordingDispatcher
from app.services.scheduler.report import TickReport
from app.services.scheduler.tick import tick

# Odds are invented. Of calls someone picks up: how they end.
OUTCOMES = [("no_answer", 30), ("voicemail", 10), ("failed", 4), ("completed", 56)]
VERDICTS = [
    ("interested", 24), ("price_concern", 14), ("callback_requested", 15), ("not_interested", 10),
    ("renewal_claimed", 8), ("human_required", 7), ("do_not_call", 3), ("wrong_person", 2),
    ("unreachable", 8), ("unknown", 9),
]  # fmt: skip
NEXT = {
    "interested": "agent_followup", "price_concern": "agent_followup", "callback_requested": "schedule_callback",
    "not_interested": "close_campaign", "renewal_claimed": "verify_renewal", "human_required": "assign_agent",
    "do_not_call": "suppress", "wrong_person": "manual_review", "unreachable": "retry_if_permitted",
    "unknown": "manual_review",
}  # fmt: skip
WINDOW = (time(9, 5), time(21, 0))
START = datetime(2026, 12, 17, 0, 0, tzinfo=IST)


class FlakyDispatcher(RecordingDispatcher):
    """Hands calls over like the real one, but sometimes fails."""

    def __init__(self, rng: random.Random, failure_rate: float = 0.03):
        super().__init__()
        self.rng, self.rate = rng, failure_rate

    def dispatch(self, call_ids):
        self.fail = {i for i in call_ids if self.rng.random() < self.rate}
        return super().dispatch(call_ids)


@dataclass
class Result:
    violations: list[str] = field(default_factory=list)
    stats: dict = field(default_factory=dict)
    held: Counter = field(default_factory=Counter)
    skipped: Counter = field(default_factory=Counter)
    swept: Counter = field(default_factory=Counter)


def pick(rng: random.Random, weighted):
    return rng.choices([k for k, _ in weighted], weights=[w for _, w in weighted])[0]


def in_window(moment: datetime) -> bool:
    return WINDOW[0] <= moment.astimezone(IST).time() < WINDOW[1]


class World:
    def __init__(self, session: Session, cfg: Settings, rng: random.Random, result: Result):
        self.s, self.cfg, self.rng, self.result = session, cfg, rng, result
        self.finishing: dict[int, tuple[datetime, str, str | None]] = {}
        self.scoring: dict[int, datetime] = {}
        self.pending_verdict: dict[int, str | None] = {}
        self.close_at: dict[int, datetime] = {}
        self.seen_sent = 0
        self.tainted: set[int] = set()  # customers who were never expected to be called
        self.last_day: date | None = None

    # ---- the population

    def populate(self, n: int) -> None:
        for i in range(1, n + 1):
            cust = Customer(
                name=f"Sim {i}", phone=f"+9170{i:08d}", consent=self.rng.random() > 0.04,
                do_not_call=self.rng.random() < 0.03, is_synthetic=True,
            )  # fmt: skip
            for k in range(2 if self.rng.random() < 0.06 else 1):
                vehicle = Vehicle(customer=cust, registration_number=f"SM{i:05d}{k}")
                expiry = (START + timedelta(days=self.rng.randint(-5, 40))).date()
                self.s.add(
                    Policy(
                        vehicle=vehicle,
                        insurer="Sim",
                        policy_number=f"S{i}-{k}",
                        policy_type="comprehensive",
                        status="active",
                        expiry_date=expiry,
                    )  # fmt: skip
                )
            if not cust.consent or cust.do_not_call:
                self.tainted.add(i)
        self.s.commit()
        for c in self.s.scalars(select(Customer)):
            if not c.consent or c.do_not_call:
                self.tainted.add(c.id)

    # ---- one step of the world, before the scheduler looks

    def advance(self, t: datetime) -> None:
        for call_id, (when, status, verdict) in sorted(self.finishing.items()):
            if t >= when:
                self._finish(call_id, when, status, verdict)
                del self.finishing[call_id]
        for call_id, when in sorted(self.scoring.items()):
            if t >= when:
                self._score(call_id, t)
                del self.scoring[call_id]
        self._staff(t)
        if self.last_day != t.date():
            self.last_day = t.date()
            self._daily_life()
        self.s.commit()

    def _finish(self, call_id: int, when: datetime, status: str, verdict: str | None) -> None:
        call = self.s.get(Call, call_id)
        call.status, call.ended_at, call.started_at = status, when, when - timedelta(minutes=2)
        call.ended_reason = "done" if status == "completed" else f"sip_{status}"
        if status == "completed":
            self.scoring[call_id] = when + timedelta(minutes=self.rng.randint(5, 25))
            self.pending_verdict[call_id] = verdict

    def _score(self, call_id: int, t: datetime) -> None:
        call, verdict = self.s.get(Call, call_id), self.pending_verdict.pop(call_id)
        call.verdict, call.next_action, call.processed_at, call.confidence = verdict, NEXT[verdict], t, 0.9
        if verdict == "callback_requested":
            days = self.rng.randint(0, 3)
            hour, minute = self.rng.randint(9, 20), self.rng.randint(0, 59)
            when = datetime.combine((t + timedelta(days=days)).date(), time(hour, minute), tzinfo=IST)
            if in_window(when) and when > t:
                agent_tools.upsert_callback(self.s, call, when)
        elif verdict in ("interested", "price_concern", "human_required"):
            agent_tools._follow_up(self.s, call, "escalation", "sim")
        elif verdict == "renewal_claimed":
            agent_tools._follow_up(self.s, call, "verify_renewal", "sim")
        elif verdict in ("wrong_person", "unknown"):
            agent_tools._follow_up(self.s, call, "manual_review", "sim")
        elif verdict == "do_not_call":
            agent_tools._opt_out(self.s, call)
        if verdict in ("wrong_person", "do_not_call", "not_interested", "renewal_claimed", "human_required",
                       "price_concern", "interested", "unknown", "callback_requested"):  # fmt: skip
            self.tainted.add(call.customer_id)

    def _staff(self, t: datetime) -> None:
        for fid in self.s.scalars(select(FollowUp.id).where(FollowUp.status == "open")):
            self.close_at.setdefault(fid, t + timedelta(days=self.rng.randint(1, 4), hours=self.rng.randint(0, 20)))
        for fid, when in sorted(self.close_at.items()):
            if t >= when:
                row = self.s.get(FollowUp, fid)
                row.status = "closed"
                del self.close_at[fid]

    def _daily_life(self) -> None:
        for policy in self.s.scalars(select(Policy).where(Policy.status == "active")):
            if self.rng.random() < 0.015:
                policy.status = "renewed"  # the customer renewed without us
                self.tainted.add(policy.vehicle.customer_id)
        for cust in self.s.scalars(select(Customer).where(Customer.consent.is_(True))):
            if self.rng.random() < 0.004:
                cust.consent = False
                self.tainted.add(cust.id)

    # ---- after the scheduler has acted

    def after_tick(self, t: datetime, dispatcher: FlakyDispatcher) -> None:
        new = dispatcher.sent[self.seen_sent :]
        self.seen_sent = len(dispatcher.sent)
        for call_id in new:
            self.audit(call_id, t)
            call = self.s.get(Call, call_id)
            roll = self.rng.random()
            if roll < 0.01:
                continue  # the worker never picks it up: stays queued until swept
            call.status = "dialing"  # the worker claimed it
            if roll < 0.02:
                continue  # and then died: stays dialing until swept
            status = pick(self.rng, OUTCOMES)
            verdict = pick(self.rng, VERDICTS) if status == "completed" else None
            self.finishing[call_id] = (t + timedelta(minutes=self.rng.randint(1, 8)), status, verdict)
        self.s.commit()

    # ---- the independent check

    def audit(self, call_id: int, t: datetime) -> None:
        s, cfg, bad = self.s, self.cfg, self.result.violations
        call = s.get(Call, call_id)
        cust, policy = s.get(Customer, call.customer_id), s.get(Policy, call.policy_id)
        tag = f"call {call.id} (customer {cust.id}, policy {policy.id}) at {t:%m-%d %H:%M}"
        callback = call.callback_id is not None

        def fail(why: str) -> None:
            bad.append(f"{tag}: {why}")

        if not in_window(t):
            fail("handed over outside the calling window")
        if cust.do_not_call:
            fail("customer is on do-not-call")
        if not cust.consent:
            fail("customer has not consented")
        if policy.status != "active":
            fail(f"policy is {policy.status}")
        others = Call.id != call.id
        if s.scalar(select(Call.id).where(Call.customer_id == cust.id, Call.verdict == "wrong_person").limit(1)):
            fail("the number belongs to someone else")
        if s.scalar(
            select(Call.id)
            .where(Call.policy_id == policy.id, Call.verdict.in_(("not_interested", "renewal_claimed")))
            .limit(1)
        ):
            fail("the customer already gave a final answer on this policy")
        open_kinds = set(
            s.scalars(
                select(FollowUp.kind)
                .join(Call, FollowUp.call_id == Call.id)
                .where(Call.customer_id == cust.id, FollowUp.status == "open")
            )
        )
        if callback:
            if open_kinds & {"manual_review", "verify_renewal"}:
                fail(f"a callback was made while {sorted(open_kinds)} was open")
            cb = s.get(Callback, call.callback_id)
            if t < cb.scheduled_at or t > cb.scheduled_at + timedelta(hours=cfg.callback_grace_hours):
                fail("a callback outside its time")
            attempts = s.scalar(
                select(func.count()).where(
                    Call.callback_id == cb.id, others, ~func.coalesce(Call.ended_reason, "").like("blocked:%")
                )
            )
        else:
            if open_kinds:
                fail(f"a reminder was made while {sorted(open_kinds)} was open")
            if s.scalar(
                select(Callback.id)
                .where(Callback.customer_id == cust.id, Callback.policy_id == policy.id, Callback.status == "pending")
                .limit(1)
            ):
                fail("a reminder was made while a callback was pending")
            last = s.scalar(
                select(func.max(Call.ended_at)).where(
                    Call.customer_id == cust.id,
                    others,
                    Call.status == "completed",
                    (Call.verdict.is_(None)) | (Call.verdict != "unreachable"),
                )
            )
            if last and t < last + timedelta(days=cfg.min_days_after_conversation):
                fail("a reminder too soon after a conversation")
            day = datetime.combine(t.date(), time(0), tzinfo=IST)
            today = s.scalar(
                select(func.count()).where(
                    Call.customer_id == cust.id,
                    others,
                    Call.campaign_event_id.is_not(None),
                    Call.created_at >= day,
                    Call.created_at < day + timedelta(days=1),
                )
            )
            if today >= cfg.max_calls_per_customer_per_day:
                fail("more reminders in a day than allowed")
            event = s.get(CampaignEvent, call.campaign_event_id)
            left = (policy.expiry_date - t.date()).days
            if left < 0:
                fail("the policy had already expired")
            elif {"d1": left <= 1, "d7": 1 < left <= 7, "d15": 7 < left <= 15, "d30": 15 < left <= 30}[
                event.campaign_stage
            ] is False:
                fail(f"stage {event.campaign_stage} with {left} days left")
            attempts = s.scalar(
                select(func.count()).where(
                    Call.campaign_event_id == event.id, others, ~func.coalesce(Call.ended_reason, "").like("blocked:%")
                )
            )
        if attempts >= cfg.max_attempts:
            fail(f"attempt {attempts + 1} of at most {cfg.max_attempts}")

    def check_step(self, t: datetime) -> int:
        """No customer has two scheduled calls active, and capacity holds. Returns calls in flight."""
        scheduled = or_scheduled()
        doubled = self.s.execute(
            select(Call.customer_id)
            .where(scheduled, Call.status.in_(("queued", "dialing", "in_progress")))
            .group_by(Call.customer_id)
            .having(func.count() > 1)
        ).all()
        if doubled:
            self.result.violations.append(f"{t:%m-%d %H:%M}: customers {[d[0] for d in doubled]} have two active calls")
        flight = self.s.scalar(
            select(func.count()).where(scheduled, Call.status.in_(("queued", "dialing", "in_progress")))
        )
        if flight > self.cfg.max_concurrent_calls:
            self.result.violations.append(
                f"{t:%m-%d %H:%M}: {flight} calls in flight, capacity is {self.cfg.max_concurrent_calls}"
            )
        return flight


def or_scheduled():
    return Call.campaign_event_id.is_not(None) | Call.callback_id.is_not(None)


def run(
    session: Session, *, customers: int, days: int, seed: int, step_minutes: int, cfg: Settings | None = None
) -> Result:
    cfg = cfg or Settings(service_token="sim", scheduler_mode="dry_run", max_concurrent_calls=10)
    rng, result = random.Random(seed), Result()
    world, dispatcher = World(session, cfg, rng, result), FlakyDispatcher(random.Random(seed + 1))
    world.populate(customers)
    t, end, peak, ticks = START, START + timedelta(days=days), 0, 0
    while t < end:
        world.advance(t)
        report: TickReport = tick(session, cfg, dispatcher, now=t, persist=True, live_gates=False)
        for name in ("held", "skipped", "swept"):
            getattr(result, name).update(getattr(report, name))
        world.after_tick(t, dispatcher)
        peak = max(peak, world.check_step(t))
        t += timedelta(minutes=step_minutes)
        ticks += 1
    result.stats = summarise(session, world, customers, days, ticks, peak, end)
    result.violations += liveness(session, world, end)
    return result


def liveness(session: Session, world: World, end: datetime) -> list[str]:
    """A customer who stayed reachable and whose policy ran its course must have been called at least once."""
    out = []
    for policy in session.scalars(select(Policy).join(Vehicle).join(Customer)):
        cust = policy.vehicle.customer
        if cust.id in world.tainted or policy.status != "active":
            continue
        if not (START.date() <= policy.expiry_date < end.date() - timedelta(days=1)):
            continue
        called = session.scalar(
            select(Call.id).where(Call.policy_id == policy.id, Call.campaign_event_id.is_not(None)).limit(1)
        )
        if not called:
            out.append(
                f"policy {policy.id} (customer {cust.id}) expired {policy.expiry_date} without ever being called"
            )
    return out


def summarise(session, world, customers, days, ticks, peak, end) -> dict:
    count = lambda stmt: session.scalar(stmt)  # noqa: E731
    by = lambda col, model: dict(session.execute(select(col, func.count()).select_from(model).group_by(col)).all())  # noqa: E731
    per_day = Counter(
        c.created_at.astimezone(IST).date()
        for c in session.scalars(select(Call).where(Call.campaign_event_id.is_not(None)))
    )
    return {
        "customers": customers, "days": days, "ticks": ticks, "peak calls in flight": peak,
        "policies": count(select(func.count()).select_from(Policy)),
        "calls": count(select(func.count()).select_from(Call)),
        "busiest day (calls)": max(per_day.values(), default=0),
        "call status": by(Call.status, Call), "verdicts": by(Call.verdict, Call),
        "reminder events": by(CampaignEvent.status, CampaignEvent), "callbacks": by(Callback.status, Callback),
        "follow-ups": by(FollowUp.status, FollowUp),
    }  # fmt: skip


def render(result: Result) -> str:
    lines = [""]
    for key, value in result.stats.items():
        lines.append(f"  {key:22} {value}")
    for name in ("held", "skipped", "swept"):
        lines.append(f"  {name:22} {dict(getattr(result, name).most_common())}")
    lines.append("")
    if result.violations:
        lines.append(f"  BROKEN RULES: {len(result.violations)}")
        lines += [f"    {v}" for v in result.violations[:25]]
    else:
        lines.append("  No rule was broken.")
    return "\n".join(lines + [""])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--customers", type=int, default=500)
    parser.add_argument("--days", type=int, default=35)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--step-minutes", type=int, default=30)
    args = parser.parse_args()

    from app.config import get_settings
    from app.db import SessionLocal, engine

    name = get_settings().database_url.rsplit("/", 1)[-1].split("?")[0].lower()
    if "test" not in name and "replay" not in name:
        sys.exit(f"refusing to truncate database {name!r}: simulate only runs on a database named *test* or *replay*")
    with engine.begin() as conn:
        conn.execute(
            text("TRUNCATE " + ", ".join(t.name for t in Base.metadata.sorted_tables) + " RESTART IDENTITY CASCADE")
        )
    with SessionLocal() as session:
        result = run(session, customers=args.customers, days=args.days, seed=args.seed, step_minutes=args.step_minutes)
    print(render(result))
    sys.exit(1 if result.violations else 0)


if __name__ == "__main__":
    main()
