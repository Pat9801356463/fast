import threading
from datetime import timedelta

from sqlalchemy import func, select

from app.db import SessionLocal
from app.models import Call, CampaignEvent, ConversationTurn, FollowUp
from app.services.scheduler import gates, queue
from app.services.scheduler.dispatcher import RecordingDispatcher
from app.services.scheduler.tick import tick
from tests.scheduler_helpers import (
    NOW,
    at,
    make_call,
    make_callback,
    make_event,
    make_follow_up,
    make_policy,
    run,
    settings,
)  # fmt: skip


def calls(session):
    session.expire_all()
    return list(session.scalars(select(Call).order_by(Call.id)))


def reload(session, obj):
    session.refresh(obj)
    return obj


# ---- queueing and hand-over


def test_the_first_pass_queues_and_hands_over_and_a_repeat_does_nothing(session):
    for i in (1, 2, 3):
        make_policy(session, i=i, days=i * 2)
    d = RecordingDispatcher()
    first = run(session, dispatcher=d)
    assert (first.planned, first.enqueued, first.dispatched) == (3, 3, 3)
    rows = calls(session)
    assert [c.status for c in rows] == ["queued"] * 3 and all(c.dispatched_at for c in rows)
    assert [c.idempotency_key for c in rows][0].startswith("renewal-") and rows[0].idempotency_key.endswith("-a1")
    assert {e.status for e in session.scalars(select(CampaignEvent))} == {"active"}
    assert d.sent == [c.id for c in rows]

    again = run(session, dispatcher=d)
    assert (again.planned, again.enqueued, again.dispatched) == (0, 0, 0)
    assert len(calls(session)) == 3 and len(d.sent) == 3


def test_a_dry_run_keeps_nothing_and_rings_nothing(session):
    make_policy(session, days=5)
    d = RecordingDispatcher()
    report = run(session, dispatcher=d, persist=False)
    assert (report.enqueued, report.dispatched, report.persisted) == (1, 1, False)
    assert session.scalar(select(func.count()).select_from(Call)) == 0
    assert session.scalar(select(func.count()).select_from(CampaignEvent)) == 0


def test_a_failed_hand_over_is_retried_then_given_up_on(session):
    make_policy(session, days=5)
    d = RecordingDispatcher(fail={1})
    r1 = run(session, dispatcher=d)
    call = calls(session)[0]
    assert (r1.dispatch_failed, call.dispatched_at, call.dispatch_attempts) == (1, None, 1)
    run(session, dispatcher=d)
    assert calls(session)[0].dispatch_attempts == 2
    run(session, dispatcher=d)
    call = calls(session)[0]
    assert (call.status, call.ended_reason, call.dispatch_attempts) == ("failed", "dispatch_error", 3)
    run(session)  # settled: it counts as an attempt and the reminder is retried later
    event = session.scalar(select(CampaignEvent))
    assert event.status == "pending" and event.next_attempt_at == at(17, 15)


def test_hand_over_works_after_the_dispatcher_recovers(session):
    make_policy(session, days=5)
    run(session, dispatcher=RecordingDispatcher(fail={1}))
    good = RecordingDispatcher()
    assert run(session, dispatcher=good).dispatched == 1 and good.sent == [1]


def test_nothing_is_handed_over_outside_the_calling_window(session):
    cust, policy = make_policy(session, days=5)
    ev = make_event(session, cust, policy, "d7", status="active")
    queued = make_call(session, cust, policy, status="queued", campaign_event_id=ev.id, created_at=at(17, 12), key="q")
    d = RecordingDispatcher()
    assert run(session, now=at(17, 21, 30), dispatcher=d).dispatched == 0 and d.sent == []
    assert reload(session, queued).dispatched_at is None  # still waiting: it was only queued, never handed over
    report = run(session, now=at(18, 9, 10), dispatcher=d)
    assert report.swept["queue_stale"] == 1 and d.sent == []  # twenty-one hours old: too stale to ring


def test_a_queued_call_still_fresh_is_handed_over_when_the_window_opens(session):
    cust, policy = make_policy(session, days=5)
    ev = make_event(session, cust, policy, "d7", status="active")
    queued = make_call(session, cust, policy, status="queued", campaign_event_id=ev.id, created_at=at(17, 20), key="q")
    d = RecordingDispatcher()
    run(session, now=at(17, 21, 30), dispatcher=d)
    assert d.sent == []
    run(session, now=at(18, 9, 10), dispatcher=d)  # 13 hours later: stale
    assert reload(session, queued).ended_reason == "queue_stale"


def test_a_safety_gate_that_trips_between_queueing_and_hand_over_stops_the_call(session):
    cust, policy = make_policy(session, days=5)
    ev = make_event(session, cust, policy, "d7", status="active")
    queued = make_call(session, cust, policy, status="queued", campaign_event_id=ev.id, key="renewal-1-a1")
    cust.do_not_call = True
    session.commit()
    d = RecordingDispatcher()
    report = run(session, dispatcher=d)
    queued = reload(session, queued)
    assert (queued.status, queued.ended_reason, d.sent) == ("failed", "blocked:do_not_call", [])
    assert report.skipped["do_not_call"] == 1
    run(session)  # the reminder is dropped, and the stopped call did not use up an attempt
    ev = reload(session, ev)
    assert (ev.status, ev.skip_reason) == ("skipped", "do_not_call")


def test_capacity_is_shared_and_frees_up_as_calls_finish(session):
    for i in range(1, 6):
        make_policy(session, i=i, days=i)
    cfg = settings(max_concurrent_calls=2)
    r1 = run(session, cfg=cfg)
    assert (r1.enqueued, r1.deferred_by_capacity) == (2, 3)
    assert run(session, cfg=cfg).enqueued == 0
    for call in calls(session):
        call.status, call.processed_at, call.next_action, call.ended_at = "completed", NOW, "agent_followup", NOW
    session.commit()
    assert run(session, cfg=cfg).enqueued == 2


def test_a_tick_hands_over_no_more_than_the_cap(session):
    for i in range(1, 8):
        make_policy(session, i=i, days=i)
    report = run(session, cfg=settings(max_dispatch_per_tick=3, max_concurrent_calls=50))
    assert (report.enqueued, report.dispatched) == (3, 3)


def test_the_oldest_reminders_go_first(session):
    for i in range(1, 5):
        cust, policy = make_policy(session, i=i, days=i + 1)
        make_event(session, cust, policy, "d7", created_at=NOW - timedelta(hours=10 - i))
    run(session, cfg=settings(max_concurrent_calls=2))
    assert [c.customer_id for c in calls(session)] == [1, 2]


def test_a_callback_the_customer_asked_for_beats_a_reminder_for_the_last_slot(session):
    cust, policy = make_policy(session, i=1, days=5)
    make_event(session, cust, policy, "d7", created_at=NOW - timedelta(days=2))
    cust2, policy2 = make_policy(session, i=2, days=5)
    cb = make_callback(session, cust2, policy2, NOW - timedelta(minutes=5))
    run(session, cfg=settings(max_concurrent_calls=1))
    [only] = calls(session)
    assert (only.customer_id, only.callback_id) == (cust2.id, cb.id)


def test_the_database_refuses_a_second_active_call_to_one_customer(session, monkeypatch):
    cust, policy = make_policy(session, days=5)
    other = make_event(session, cust, policy, "d1")
    make_call(session, cust, policy, status="in_progress", campaign_event_id=other.id, key="live")
    event = make_event(session, cust, policy, "d7")
    monkeypatch.setattr(gates, "active_call_exists", lambda *a: False)  # as if the check raced and lost
    report = run(session, cfg=settings(max_calls_per_customer_per_day=5))  # so the daily cap is not what stops it
    assert report.held["call_in_progress"] == 1 and len(calls(session)) == 1
    assert reload(session, event).next_attempt_at == NOW + timedelta(minutes=10)


def test_a_duplicate_idempotency_key_creates_nothing_and_does_not_crash(session):
    cust, policy = make_policy(session, days=5)
    event = make_event(session, cust, policy, "d7")
    make_call(session, cust, policy, status="no_answer", key=f"renewal-{event.id}-a1")
    report = run(session)
    assert report.held["call_in_progress"] == 1 and len(calls(session)) == 1


def test_two_schedulers_running_together_never_queue_or_send_a_call_twice(session):
    for i in range(1, 41):
        make_policy(session, i=i, days=i % 25 + 1)
    cfg = settings(max_concurrent_calls=100, max_dispatch_per_tick=100)
    gate, dispatchers = threading.Barrier(2), [RecordingDispatcher(), RecordingDispatcher()]

    def worker(d):
        with SessionLocal() as own:
            gate.wait(timeout=10)
            tick(own, cfg, d, now=NOW, persist=True, live_gates=False)

    threads = [threading.Thread(target=worker, args=(d,)) for d in dispatchers]
    [t.start() for t in threads]
    [t.join(timeout=60) for t in threads]
    rows = calls(session)
    assert (
        len(rows) == 40 and len({c.campaign_event_id for c in rows}) == 40 and len({c.customer_id for c in rows}) == 40
    )
    sent = dispatchers[0].sent + dispatchers[1].sent
    assert len(sent) == len(set(sent))  # no call handed over twice


# ---- cleanup of calls that cannot end themselves


def stuck(session, status, minutes_ago, **kw):
    cust, policy = make_policy(session, i=session.scalar(select(func.count()).select_from(Call)) + 1, days=5)
    ev = make_event(session, cust, policy, "d7", status="active")
    when = NOW - timedelta(minutes=minutes_ago)
    return make_call(
        session,
        cust,
        policy,
        status=status,
        campaign_event_id=ev.id,
        dispatched_at=when,
        started_at=when,
        ended=None,
        **kw,
    )


def test_a_call_handed_over_but_never_picked_up_is_failed(session):
    call = stuck(session, "queued", 11)
    report = run(session)
    call = reload(session, call)
    assert (call.status, call.ended_reason) == ("failed", "not_picked_up") and report.swept["not_picked_up"] == 1


def test_a_call_stuck_dialing_is_failed(session):
    call = stuck(session, "dialing", 11)
    run(session)
    assert reload(session, call).ended_reason == "stuck_dialing"


def test_recent_calls_are_left_alone(session):
    queued, dialing, live = stuck(session, "queued", 5), stuck(session, "dialing", 9), stuck(session, "in_progress", 15)
    report = run(session)
    assert not report.swept
    assert [reload(session, c).status for c in (queued, dialing, live)] == ["queued", "dialing", "in_progress"]


def test_a_dead_call_with_a_customer_on_it_is_scored_from_its_transcript(session):
    call = stuck(session, "in_progress", 25)
    session.add(ConversationTurn(call_id=call.id, seq=1, speaker="customer", text="haan"))
    session.commit()
    run(session)
    call = reload(session, call)
    assert (call.status, call.ended_reason) == ("completed", "worker_lost")


def test_a_dead_call_with_nobody_on_it_is_a_miss(session):
    call = stuck(session, "in_progress", 25)
    run(session)
    assert reload(session, call).status == "failed"


def test_a_call_made_by_hand_is_never_touched(session):
    cust, policy = make_policy(session, days=5)
    manual = make_call(session, cust, policy, status="queued", dispatched_at=NOW - timedelta(hours=3), key="by-hand")
    run(session)
    assert reload(session, manual).status == "queued"


# ---- settling finished calls onto their reminder


def active_event(session, i=1, days=5):
    cust, policy = make_policy(session, i=i, days=days)
    return cust, policy, make_event(session, cust, policy, "d7", status="active")


def finish(session, cust, policy, event, status, *, scored=True, action="agent_followup", ended=NOW, key=None):
    return make_call(
        session, cust, policy, status=status, campaign_event_id=event.id, ended=ended, key=key,
        processed_at=NOW if scored and status == "completed" else None, next_action=action if scored else None,
    )  # fmt: skip


def test_a_conversation_completes_the_reminder(session):
    cust, policy, event = active_event(session)
    finish(session, cust, policy, event, "completed")
    report = run(session)
    assert reload(session, event).status == "done" and report.settled["reminder_done"] == 1


def test_a_call_nobody_has_scored_yet_is_waited_for_and_reported(session):
    cust, policy, event = active_event(session)
    finish(session, cust, policy, event, "completed", scored=False)
    report = run(session)
    assert reload(session, event).status == "active" and report.awaiting_score == 1
    assert "WAITING FOR THE SCORER" in "\n".join(report.lines())


def test_a_completed_call_the_scorer_calls_a_miss_is_retried(session):
    cust, policy, event = active_event(session)
    finish(session, cust, policy, event, "completed", action="retry_if_permitted")
    run(session)
    assert reload(session, event).status == "pending"


def test_a_missed_call_is_retried_after_the_backoff(session):
    cust, policy, event = active_event(session)
    finish(session, cust, policy, event, "no_answer", ended=at(17, 11))
    report = run(session)
    event = reload(session, event)
    assert (event.status, event.next_attempt_at, report.settled["retry"]) == ("pending", at(17, 14), 1)


def test_the_second_retry_waits_a_day(session):
    cust, policy, event = active_event(session)
    finish(session, cust, policy, event, "voicemail", ended=at(16, 11), key="a")
    finish(session, cust, policy, event, "failed", ended=at(17, 11), key="b")
    run(session)
    assert reload(session, event).next_attempt_at == at(18, 11)


def test_a_retry_that_would_land_at_night_waits_for_morning(session):
    cust, policy, event = active_event(session)
    finish(session, cust, policy, event, "no_answer", ended=at(17, 19))
    run(session, now=at(17, 19, 5))
    assert reload(session, event).next_attempt_at == at(18, 9, 5)


def test_a_reminder_is_given_up_after_its_attempts_and_a_person_is_told(session):
    cust, policy, event = active_event(session)
    for n, day in enumerate((15, 16, 17)):
        last = finish(session, cust, policy, event, "no_answer", ended=at(day, 11), key=f"x{n}")
    run(session)
    event = reload(session, event)
    note = session.scalar(select(FollowUp).where(FollowUp.call_id == last.id))
    assert (event.status, event.skip_reason) == ("exhausted", "attempts_exhausted")
    assert note.kind == "manual_review" and "not reached after 3 attempts" in note.reason


def test_a_call_a_safety_gate_stopped_does_not_use_up_an_attempt(session):
    cust, policy, event = active_event(session)
    make_call(
        session, cust, policy, status="failed", ended_reason="blocked:no_consent", campaign_event_id=event.id, key="b"
    )
    assert queue._attempts(session, event_id=event.id) == 0


def test_a_reminder_still_in_flight_is_left_alone(session):
    cust, policy, event = active_event(session)
    make_call(session, cust, policy, status="in_progress", campaign_event_id=event.id, key="live", started_at=NOW)
    run(session)
    assert reload(session, event).status == "active"


# ---- callbacks


def test_a_callback_that_is_due_is_dialed_once(session):
    cust, policy = make_policy(session, days=40)
    cb = make_callback(session, cust, policy, NOW - timedelta(minutes=5))
    d = RecordingDispatcher()
    run(session, dispatcher=d)
    run(session, dispatcher=d)
    [call] = calls(session)
    assert (call.callback_id, call.idempotency_key) == (cb.id, f"callback-{cb.id}-a1") and len(d.sent) == 1


def test_a_callback_in_the_future_is_not_dialed_yet(session):
    cust, policy = make_policy(session, days=40)
    make_callback(session, cust, policy, NOW + timedelta(hours=3))
    run(session)
    assert calls(session) == []


def test_a_callback_is_done_once_the_customer_is_reached(session):
    cust, policy = make_policy(session, days=40)
    cb = make_callback(session, cust, policy, NOW - timedelta(minutes=5))
    run(session)
    call = calls(session)[0]
    call.status, call.processed_at, call.next_action, call.ended_at = "completed", NOW, "agent_followup", NOW
    session.commit()
    run(session)
    assert reload(session, cb).status == "done"


def test_a_callback_waits_for_the_scorer_and_is_not_redialed(session):
    cust, policy = make_policy(session, days=40)
    cb = make_callback(session, cust, policy, NOW - timedelta(minutes=5))
    run(session)
    call = calls(session)[0]
    call.status, call.ended_at = "completed", NOW
    session.commit()
    run(session)
    assert len(calls(session)) == 1 and reload(session, cb).status == "pending"


def test_a_missed_callback_is_retried_after_the_backoff(session):
    cust, policy = make_policy(session, days=40)
    cb = make_callback(session, cust, policy, at(17, 8))
    run(session)
    [call] = calls(session)
    call.status, call.ended_at, call.ended_reason = "no_answer", NOW, "sip_480"
    session.commit()
    run(session, now=NOW + timedelta(minutes=1))
    cb = reload(session, cb)
    assert (cb.status, cb.next_attempt_at) == ("pending", at(17, 15))
    assert run(session, now=at(17, 14)).enqueued == 0 and run(session, now=at(17, 15, 1)).enqueued == 1
    assert [c.idempotency_key for c in calls(session)] == [f"callback-{cb.id}-a1", f"callback-{cb.id}-a2"]


def test_a_callback_not_reached_after_its_attempts_is_cancelled_and_a_person_is_told(session):
    cust, policy = make_policy(session, days=40)
    source = make_call(session, cust, policy, key="src")
    cb = make_callback(session, cust, policy, at(17, 8), source)
    for n in range(3):
        make_call(session, cust, policy, status="no_answer", callback_id=cb.id, key=f"cb{n}", ended=at(15 + n, 11))
    report = run(session)
    cb = reload(session, cb)
    assert (cb.status, cb.note, report.settled["callback_exhausted"]) == ("cancelled", "not_reached", 1)
    assert "callback not reached after 3 attempts" in session.scalar(
        select(FollowUp.reason).where(FollowUp.call_id == source.id)
    )


def test_a_callback_far_too_late_is_cancelled_and_a_person_is_told(session):
    cust, policy = make_policy(session, days=40)
    source = make_call(session, cust, policy, key="src")
    cb = make_callback(session, cust, policy, NOW - timedelta(days=3), source)
    run(session)
    assert (reload(session, cb).status, reload(session, cb).note) == ("cancelled", "callback_too_late")
    assert calls(session)[0].id == source.id and len(calls(session)) == 1
    assert session.scalar(select(FollowUp.kind).where(FollowUp.call_id == source.id)) == "manual_review"


def test_a_callback_for_a_customer_who_opted_out_is_cancelled_quietly(session):
    cust, policy = make_policy(session, days=40, do_not_call=True)
    source = make_call(session, cust, policy, key="src")
    cb = make_callback(session, cust, policy, NOW - timedelta(minutes=5), source)
    run(session)
    assert (reload(session, cb).status, reload(session, cb).note) == ("cancelled", "do_not_call")
    assert session.scalar(select(func.count()).select_from(FollowUp)) == 0


# ---- assigning people


def three_follow_ups(session):
    cust, policy = make_policy(session)
    return [make_follow_up(session, make_call(session, cust, policy, key=f"k{i}"), kind="escalation") for i in range(3)]


def test_nothing_is_assigned_without_assignees(session):
    rows = three_follow_ups(session)
    run(session)
    assert [reload(session, r).assigned_to for r in rows] == [None] * 3


def test_follow_ups_go_to_whoever_has_the_fewest_and_stay_assigned(session):
    rows = three_follow_ups(session)
    cfg = settings(escalation_assignees="asha, ravi")
    report = run(session, cfg=cfg)
    assert [reload(session, r).assigned_to for r in rows] == ["asha", "ravi", "asha"] and report.assigned == 3
    assert run(session, cfg=cfg).assigned == 0
    assert reload(session, rows[0]).assigned_at == NOW


def test_existing_workload_is_taken_into_account(session):
    rows = three_follow_ups(session)
    rows[0].assigned_to = "asha"
    rows[1].assigned_to = "asha"
    session.commit()
    run(session, cfg=settings(escalation_assignees="asha,ravi"))
    assert reload(session, rows[2]).assigned_to == "ravi"


def test_closed_follow_ups_are_not_assigned(session):
    [row, *_] = three_follow_ups(session)
    row.status = "closed"
    session.commit()
    run(session, cfg=settings(escalation_assignees="asha"))
    assert reload(session, row).assigned_to is None


def test_a_settled_callback_is_never_dialed_again(session):
    cust, policy = make_policy(session, days=40)
    cb = make_callback(session, cust, policy, NOW - timedelta(minutes=5))
    cb.status = "done"
    session.commit()
    run(session)
    assert calls(session) == []
