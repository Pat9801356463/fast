import json
from types import SimpleNamespace

import pytest
from livekit import api as livekit_api
from sqlalchemy import func, select

from app.models import Call, CampaignEvent
from app.services.scheduler import queue
from app.services.scheduler.dispatcher import LiveKitDispatcher, RecordingDispatcher, build_dispatcher
from app.services.scheduler.tick import tick
from tests.scheduler_helpers import NOW, SETTINGS, at, make_policy, run, settings


def count(session, model):
    session.expire_all()
    return session.scalar(select(func.count()).select_from(model))


# ---- modes


def test_the_default_mode_is_a_dry_run_that_keeps_nothing(session):
    make_policy(session, days=5)
    report = tick(session, SETTINGS, RecordingDispatcher(), now=NOW)
    assert report.persisted is False and report.enqueued == 1
    assert (count(session, Call), count(session, CampaignEvent)) == (0, 0)


def test_the_dry_run_report_says_so(session):
    make_policy(session, days=5)
    assert "DRY RUN" in tick(session, SETTINGS, RecordingDispatcher(), now=NOW).lines()[0]


def test_live_mode_keeps_its_writes_and_enforces_the_live_only_gates(session):
    make_policy(session, i=1, days=5, is_synthetic=True)
    make_policy(session, i=2, days=5)
    _, listed = make_policy(session, i=3, days=5)
    cfg = settings(scheduler_mode="live", dial_allowlist="+919000000003")
    d = RecordingDispatcher()
    report = tick(session, cfg, d, now=NOW)
    assert report.persisted and report.enqueued == 1
    assert report.held["synthetic_customer"] == 1 and report.held["not_in_allowlist"] == 1
    assert [c.policy_id for c in session.scalars(select(Call))] == [listed.id]


def test_a_simulation_can_keep_its_writes_without_the_live_only_gates(session):
    make_policy(session, days=5, is_synthetic=True)
    report = tick(session, SETTINGS, RecordingDispatcher(), now=NOW, persist=True, live_gates=False)
    assert report.enqueued == 1 and count(session, Call) == 1


def test_a_phase_that_fails_leaves_nothing_half_done(session, monkeypatch):
    make_policy(session, days=5)

    def boom(session_, settings_, now_, report_, *, live):
        # fail after queueing one call but before the phase finishes
        session_.add(Call(customer_id=1, policy_id=1, idempotency_key="half", status="queued"))
        session_.flush()
        raise RuntimeError("database went away")

    monkeypatch.setattr(queue, "enqueue_due", boom)
    with pytest.raises(RuntimeError):
        run(session)
    # Planning is idempotent and was kept; the failed phase was rolled back whole.
    assert count(session, Call) == 0
    assert session.scalar(select(CampaignEvent.status)) == "pending"
    monkeypatch.undo()
    assert run(session).enqueued == 1  # and the next pass simply carries on


def test_nothing_is_queued_at_night(session):
    make_policy(session, days=5)
    report = run(session, now=at(17, 22))
    assert (report.enqueued, report.planned, report.held["outside_window"]) == (0, 1, 1)
    event = session.scalar(select(CampaignEvent))
    assert event.status == "pending" and event.next_attempt_at == at(18, 9, 5)
    assert run(session, now=at(18, 9, 6)).enqueued == 1


def test_report_lines_are_codes_and_counts_only(session):
    make_policy(session, days=5, name="Priya Sharma", phone="+919812345678")
    text = "\n".join(run(session).lines())
    assert "Priya" not in text and "9812345678" not in text


# ---- choosing a dispatcher


def test_only_a_live_persisting_scheduler_gets_a_real_dispatcher():
    assert isinstance(build_dispatcher(settings(scheduler_mode="dry_run"), persist=True), RecordingDispatcher)
    assert isinstance(build_dispatcher(settings(scheduler_mode="live"), persist=False), RecordingDispatcher)
    assert isinstance(build_dispatcher(settings(scheduler_mode="live"), persist=True), LiveKitDispatcher)


def test_an_unknown_mode_is_a_configuration_error():
    with pytest.raises(ValueError):
        settings(scheduler_mode="yolo")


# ---- the LiveKit request


class FakeLiveKit:
    sent, fail_for = [], set()

    def __init__(self):
        self.agent_dispatch = self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def create_dispatch(self, request):
        FakeLiveKit.sent.append(request)
        if request.room in FakeLiveKit.fail_for:
            raise ConnectionError("secret-host.example:443 refused")


def fake_dispatcher():
    FakeLiveKit.sent, FakeLiveKit.fail_for = [], set()
    d = LiveKitDispatcher("renewal-agent")
    d._api = SimpleNamespace(LiveKitAPI=FakeLiveKit, CreateAgentDispatchRequest=livekit_api.CreateAgentDispatchRequest)
    return d


def test_each_call_becomes_one_agent_dispatch_carrying_only_its_id():
    assert fake_dispatcher().dispatch([5, 6]) == {5: None, 6: None}
    first, second = FakeLiveKit.sent
    assert (first.agent_name, first.room, json.loads(first.metadata)) == ("renewal-agent", "renewal-5", {"call_id": 5})
    assert second.room == "renewal-6"


def test_one_failure_does_not_stop_the_rest_and_never_leaks_the_error_text():
    d = fake_dispatcher()
    FakeLiveKit.fail_for = {"renewal-5"}
    result = d.dispatch([5, 6])
    assert result == {5: "ConnectionError", 6: None}
    assert "secret-host" not in str(result)


def test_nothing_is_sent_for_an_empty_batch(session):
    d = fake_dispatcher()
    assert d.dispatch([]) == {} and FakeLiveKit.sent == []
