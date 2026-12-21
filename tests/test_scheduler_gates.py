from datetime import timedelta

import pytest

from app.models import Policy
from app.services.scheduler import gates
from tests.scheduler_helpers import (
    NOW,
    at,
    make_call,
    make_callback,
    make_event,
    make_follow_up,
    make_policy,
    settings,
)  # fmt: skip


def stage(session, event, now=NOW, live=False, attempts=0, **cfg):
    return gates.evaluate_stage(session, settings(**cfg), event, now, live=live, attempts=attempts)


def setup(session, days=5, stage_name="d7", **customer):
    cust, policy = make_policy(session, days=days, **customer)
    return cust, policy, make_event(session, cust, policy, stage_name)


def test_a_clean_customer_is_called(session):
    _, _, event = setup(session)
    assert stage(session, event).action == "call"


# ---- reasons never to call


def test_do_not_call_is_a_permanent_skip(session):
    _, _, event = setup(session, do_not_call=True)
    assert (stage(session, event).action, stage(session, event).reason) == ("skip", "do_not_call")


def test_do_not_call_is_reported_even_when_the_stage_is_stale(session):
    _, _, event = setup(session, days=40, do_not_call=True)  # d7 event but 40 days left
    assert stage(session, event).reason == "do_not_call"


def test_do_not_call_wins_outside_the_window_too(session):
    _, _, event = setup(session, do_not_call=True)
    assert stage(session, event, now=at(17, 22)).action == "skip"


@pytest.mark.parametrize("status", ["renewed", "expired", "cancelled"])
def test_a_policy_that_is_no_longer_active_is_skipped(session, status):
    _, policy, event = setup(session)
    policy.status = status
    session.commit()
    assert stage(session, event).reason == "policy_no_longer_needs_renewal"


def test_a_policy_covered_by_a_later_one_is_skipped(session):
    cust, policy, event = setup(session)
    session.add(Policy(vehicle_id=policy.vehicle_id, insurer="Acme", policy_number="NEW", policy_type="comprehensive",
                       status="active", expiry_date=policy.expiry_date + timedelta(days=365)))  # fmt: skip
    session.commit()
    assert stage(session, event).reason == "policy_no_longer_needs_renewal"


def test_a_stale_stage_is_skipped(session):
    _, _, event = setup(session, days=10, stage_name="d30")  # now in d15
    assert stage(session, event).reason == "stage_passed"


def test_the_number_of_someone_else_blocks_every_policy_of_that_customer(session):
    cust, policy, event = setup(session)
    _, other = make_policy(session, i=2, days=5)
    other_event = make_event(session, cust, other, "d7")
    make_call(session, cust, other, verdict="wrong_person")
    assert stage(session, event).reason == "wrong_person_number"
    assert stage(session, other_event).reason == "wrong_person_number"


@pytest.mark.parametrize("verdict", ["not_interested", "renewal_claimed"])
def test_a_final_answer_on_this_policy_stops_the_reminders(session, verdict):
    cust, policy, event = setup(session)
    make_call(session, cust, policy, verdict=verdict)
    assert stage(session, event).reason == f"verdict_{verdict}"


def test_a_final_answer_on_one_policy_does_not_stop_another(session):
    cust, policy, _ = setup(session)
    _, second = make_policy(session, i=2, days=5)
    second.vehicle.customer_id = cust.id
    other = make_event(session, cust, second, "d7")
    talk = make_call(session, cust, policy, verdict="not_interested", ended=NOW - timedelta(hours=2))
    # Not a permanent skip: but the customer has just spoken to us, so the other policy waits a few days.
    assert (stage(session, other).action, stage(session, other).reason) == ("hold", "recent_conversation")
    talk.ended_at = NOW - timedelta(days=5)
    session.commit()
    assert stage(session, other).action == "call"


def test_attempts_are_capped(session):
    _, _, event = setup(session)
    assert stage(session, event, attempts=2).action == "call"
    assert stage(session, event, attempts=3).reason == "attempts_exhausted"
    assert stage(session, event, attempts=1, max_attempts=1).reason == "attempts_exhausted"


# ---- reasons to wait


def test_missing_consent_waits_it_does_not_skip(session):
    _, _, event = setup(session, consent=False)
    g = stage(session, event)
    assert (g.action, g.reason) == ("hold", "no_consent") and g.until > NOW


def test_an_open_follow_up_means_a_person_owns_the_case(session):
    cust, policy, event = setup(session)
    row = make_follow_up(session, make_call(session, cust, policy, verdict="price_concern", key="old"))
    assert stage(session, event).reason == "human_owns_case"
    row.status = "closed"
    session.commit()
    assert stage(session, event).reason != "human_owns_case"


@pytest.mark.parametrize("kind", ["escalation", "renewal_link", "verify_renewal", "manual_review"])
def test_every_kind_of_open_follow_up_blocks_a_reminder(session, kind):
    cust, policy, event = setup(session)
    make_follow_up(session, make_call(session, cust, policy, key="old"), kind=kind)
    assert stage(session, event).reason == "human_owns_case"


def test_a_pending_callback_holds_the_reminder_until_after_it(session):
    cust, policy, event = setup(session)
    when = NOW + timedelta(days=1)
    make_callback(session, cust, policy, when)
    g = stage(session, event)
    assert (g.reason, g.until) == ("callback_pending", when + timedelta(hours=2))


def test_a_recent_conversation_holds_the_reminder(session):
    cust, policy, event = setup(session)
    make_call(session, cust, policy, verdict="interested", ended=NOW - timedelta(days=1), key="talk")
    g = stage(session, event)
    assert g.reason == "recent_conversation"
    assert g.until == at(19, 12)  # three days after the call, which is inside the window


def test_an_old_conversation_does_not_hold_it(session):
    cust, policy, event = setup(session)
    make_call(session, cust, policy, verdict="interested", ended=NOW - timedelta(days=4), key="talk")
    assert stage(session, event).action == "call"


def test_a_missed_call_is_not_a_conversation(session):
    cust, policy, event = setup(session)
    make_call(session, cust, policy, verdict="unreachable", ended=NOW - timedelta(hours=1), key="miss")
    assert stage(session, event).action == "call"


def test_a_completed_call_nobody_has_scored_yet_counts_as_a_conversation(session):
    cust, policy, event = setup(session)
    make_call(session, cust, policy, verdict=None, ended=NOW - timedelta(hours=1), key="unscored")
    assert stage(session, event).reason == "recent_conversation"


def test_one_reminder_a_day(session):
    cust, policy, event = setup(session)
    earlier = make_event(session, cust, policy, "d1")
    make_call(
        session, cust, policy, status="no_answer", campaign_event_id=earlier.id, created_at=at(17, 9, 30), key="a"
    )
    g = stage(session, event)
    assert (g.reason, g.until) == ("daily_cap", at(18, 9, 5))
    assert stage(session, event, max_calls_per_customer_per_day=2).action == "call"


def test_yesterdays_reminder_does_not_count_today(session):
    cust, policy, event = setup(session)
    earlier = make_event(session, cust, policy, "d1")
    make_call(session, cust, policy, status="no_answer", campaign_event_id=earlier.id, created_at=at(16, 15), key="a")
    assert stage(session, event).action == "call"


def test_a_call_already_in_flight_holds_it(session):
    cust, policy, event = setup(session)
    make_call(session, cust, policy, status="in_progress", key="live")
    assert stage(session, event).reason == "call_in_progress"


def test_outside_the_window_waits_for_it(session):
    _, _, event = setup(session)
    assert stage(session, event, now=at(17, 21)).until == at(18, 9, 5)
    assert stage(session, event, now=at(17, 8, 59)).until == at(17, 9, 5)
    assert stage(session, event, now=at(17, 20, 59)).action == "call"


def test_live_mode_holds_synthetic_customers_and_numbers_not_on_the_allowlist(session):
    cust, _, event = setup(session, is_synthetic=True)
    assert stage(session, event, live=True).reason == "synthetic_customer"
    assert stage(session, event, live=False).action == "call"  # dry runs and simulations may use them
    cust.is_synthetic = False
    session.commit()
    assert stage(session, event, live=True).reason == "not_in_allowlist"
    assert stage(session, event, live=True, dial_allowlist=cust.phone).action == "call"


@pytest.mark.parametrize("hh", [0, 3, 8, 21, 23])
def test_a_hold_is_never_due_again_immediately(session, hh):
    _, _, event = setup(session)
    g = stage(session, event, now=at(17, hh))
    assert g.action == "hold" and g.until > at(17, hh)


# ---- callbacks


def cb_gate(session, cb, now=NOW, live=False, attempts=0, **cfg):
    return gates.evaluate_callback(session, settings(**cfg), cb, now, live=live, attempts=attempts)


def test_a_due_callback_is_called(session):
    cust, policy = make_policy(session)
    assert cb_gate(session, make_callback(session, cust, policy, NOW)).action == "call"


def test_a_callback_the_customer_asked_for_ignores_the_daily_cap_and_conversation_gaps(session):
    cust, policy = make_policy(session)
    ev = make_event(session, cust, policy, "d7")
    make_call(
        session,
        cust,
        policy,
        verdict="callback_requested",
        ended=NOW - timedelta(hours=1),
        campaign_event_id=ev.id,
        created_at=NOW - timedelta(hours=1),
        key="talk",
    )
    assert cb_gate(session, make_callback(session, cust, policy, NOW)).action == "call"


def test_an_escalation_does_not_block_a_callback_but_doubt_does(session):
    cust, policy = make_policy(session)
    source = make_call(session, cust, policy, key="src")
    cb = make_callback(session, cust, policy, NOW, source)
    escalation = make_follow_up(session, source, "escalation")
    assert cb_gate(session, cb).action == "call"
    escalation.status = "closed"
    make_follow_up(session, source, "manual_review")
    assert cb_gate(session, cb).reason == "needs_review_first"


def test_a_callback_for_an_opted_out_customer_is_dropped(session):
    cust, policy = make_policy(session, do_not_call=True)
    assert cb_gate(session, make_callback(session, cust, policy, NOW)).reason == "do_not_call"


def test_a_callback_far_too_late_is_handed_to_a_person_not_dialed(session):
    cust, policy = make_policy(session)
    cb = make_callback(session, cust, policy, NOW - timedelta(days=3))
    assert cb_gate(session, cb).reason == "callback_too_late"
    assert cb_gate(session, cb, callback_grace_hours=100).action == "call"


def test_a_callback_outside_the_window_waits(session):
    cust, policy = make_policy(session)
    cb = make_callback(session, cust, policy, at(17, 8))
    assert cb_gate(session, cb, now=at(17, 8, 30)).until == at(17, 9, 5)


def test_dispatch_blockers_are_checked_again_at_hand_over(session):
    cust, policy = make_policy(session, is_synthetic=True)
    call = make_call(session, cust, policy, status="queued", key="q")
    assert gates.dispatch_blockers(session, settings(), call, live=False) == []
    assert gates.dispatch_blockers(session, settings(), call, live=True) == ["synthetic_customer", "not_in_allowlist"]
    cust.do_not_call, cust.consent = True, False
    session.commit()
    assert gates.dispatch_blockers(session, settings(), call, live=False) == ["do_not_call", "no_consent"]
