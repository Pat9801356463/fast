"""Turn a decision into effects. Every action is safe to repeat.

The model never gets here. It only influenced the signals, and the decision engine already
demoted anything doubtful to "manual_review". Reprocessing a call re-runs this and must not
create a second callback, a second follow-up or a second message.
"""

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.models import Call, Callback, Customer, FollowUp, Policy
from app.services import agent_tools
from app.services.agent_tools import IST, PRICE_CONCERN_REASON, in_call_window, resolve_when
from app.services.policies import is_superseded
from app.services.postcall.schema import Decision, Merged

# Follow-ups the pipeline writes itself carry this prefix, so reprocessing never mistakes one for a
# request the customer made through the agent's tools.
AUTO = "[auto] "
_DAYPART_TIME = {"morning": "10:00", "afternoon": "14:00", "evening": "18:00"}
_FOLLOW_UP_REASON = {
    "price_objection": PRICE_CONCERN_REASON,
    "wants_person": AUTO + "customer asked for a person",
    "interested_link_not_confirmed": AUTO + "interested; link not confirmed, send options",
    "renewal_claimed": AUTO + "customer says the policy is already renewed; verify with the insurer",
}


def callback_time(merged: Merged | None, reference: datetime) -> datetime | None:
    """The requested callback as an IST time, or None when it was not stated clearly enough.
    "kal dopahar" becomes 14:00 tomorrow; a day with no time of day is not guessed."""
    ex = merged.extraction if merged else None
    if ex is None or not ex.callback_day:
        return None
    clock = ex.callback_time or _DAYPART_TIME.get(ex.callback_daypart or "")
    if clock is None:
        return None
    try:
        return resolve_when(ex.callback_day, clock, reference.astimezone(IST))
    except ValueError:
        return None


def execute(
    session: Session, call: Call, decision: Decision, merged: Merged | None, settings: Settings, now: datetime
) -> list[str]:
    """Returns what was done, as short codes."""
    action = decision.next_action
    done: list[str] = []

    if action == "suppress":
        if not session.get(Customer, call.customer_id).do_not_call:
            agent_tools._opt_out(session, call)
            done.append("do_not_call_set")
        # A link the customer asked for earlier must not go out after they opted out.
        for row in session.scalars(
            select(FollowUp).where(FollowUp.call_id == call.id, FollowUp.kind == "renewal_link")
        ):
            if row.status == "open":
                row.status, row.reason = "closed", f"{row.reason}; not sent: do_not_call"[:500]
                done.append("link_blocked:do_not_call")

    elif action == "schedule_callback":
        done += _callback(session, call, merged, now)

    elif action == "send_renewal_link":
        done += _link(session, call, settings)

    elif action in ("assign_agent", "agent_followup", "verify_renewal"):
        kind = "verify_renewal" if action == "verify_renewal" else "escalation"
        reason = _FOLLOW_UP_REASON.get(decision.reason, AUTO + decision.reason)
        before = _has_follow_up(session, call, kind)
        agent_tools._follow_up(session, call, kind, reason)
        done.append(f"{kind}_exists" if before else f"{kind}_created")

    elif action == "manual_review":
        before = _has_follow_up(session, call, "manual_review")
        agent_tools._follow_up(session, call, "manual_review", AUTO + decision.reason)
        done.append("manual_review_exists" if before else "manual_review_created")

    return done  # close_campaign and retry_if_permitted change no rows; the Phase 4 scheduler reads the verdict


def _has_follow_up(session: Session, call: Call, kind: str) -> bool:
    return session.scalar(select(FollowUp.id).where(FollowUp.call_id == call.id, FollowUp.kind == kind)) is not None


def _callback(session: Session, call: Call, merged: Merged | None, now: datetime) -> list[str]:
    if session.scalar(select(Callback.id).where(Callback.source_call_id == call.id, Callback.status == "pending")):
        return ["callback_exists"]  # the agent already booked it on the call
    reference = call.ended_at or call.started_at or now
    when = callback_time(merged, reference)
    # Same rules as the agent's own tool: future, within 30 days, inside the calling window.
    if when is None or not now < when <= now + timedelta(days=30) or not in_call_window(when):
        agent_tools._follow_up(session, call, "manual_review", AUTO + "callback_time_unclear")
        return ["manual_review_created:callback_time"]
    agent_tools.upsert_callback(session, call, when)
    return ["callback_created"]


def _link(session: Session, call: Call, settings: Settings) -> list[str]:
    row = session.scalar(select(FollowUp).where(FollowUp.call_id == call.id, FollowUp.kind == "renewal_link"))
    if row is None or row.status != "open":
        return ["link_already_handled"]
    customer, policy = session.get(Customer, call.customer_id), session.get(Policy, call.policy_id)
    # Re-checked now, not at call time: the customer may have renewed or opted out since.
    blocked = [
        reason
        for failed, reason in (
            (customer.do_not_call, "do_not_call"),
            (policy.status != "active" or is_superseded(session, policy.id), "policy_no_longer_needs_renewal"),
            (call.price_objection, "open_price_objection"),
        )
        if failed
    ]
    if blocked:
        row.status, row.reason = "closed", f"{row.reason}; not sent: {', '.join(blocked)}"[:500]
        return ["link_blocked:" + ",".join(blocked)]
    return ["link_sent"] if agent_tools.deliver_renewal_link(session, call, row, settings) else ["link_left_for_staff"]
