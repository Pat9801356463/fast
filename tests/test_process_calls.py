from datetime import timedelta

from sqlalchemy import select

from app.models import Call
from scripts import process_calls, replay
from tests.postcall_helpers import SETTINGS, finished_call, talk

NOW = replay.NOON + timedelta(minutes=5)


def run(session, **kw):
    return process_calls.run_once(session, SETTINGS, None, None, now=NOW, **kw)


def test_scores_every_finished_call_once(session):
    for i in (1, 2, 3):
        finished_call(session, talk("haan renew karna hai"), index=i)
    finished_call(session, talk("haan"), status="in_progress", index=4)
    assert run(session) == {"processed": 3, "failed": 0, "skipped": 0}
    assert run(session) == {"processed": 0, "failed": 0, "skipped": 0}
    unscored = session.scalars(select(Call.id).where(Call.processed_at.is_(None))).all()
    assert len(unscored) == 1  # only the call still in progress


def test_a_call_that_just_ended_is_left_for_its_last_turns(session):
    finished_call(session, talk("haan renew karna hai"))
    assert run(session, min_age=600)["processed"] == 0
    assert run(session, min_age=1)["processed"] == 1


def test_the_batch_is_limited(session):
    for i in (1, 2, 3):
        finished_call(session, talk("haan"), index=i)
    assert run(session, limit=2)["processed"] == 2
    assert run(session, limit=2)["processed"] == 1


def test_one_poison_call_does_not_stop_the_others_and_is_given_up_on(session, monkeypatch):
    bad = finished_call(session, talk("haan"), index=1)
    finished_call(session, talk("haan renew karna hai"), index=2)
    real = process_calls.process_call

    def flaky(session, call_id, **kw):
        if call_id == bad.id:
            raise RuntimeError("boom")
        return real(session, call_id, **kw)

    monkeypatch.setattr(process_calls, "process_call", flaky)
    failures: dict[int, int] = {}
    assert run(session, failures=failures) == {"processed": 1, "failed": 1, "skipped": 0}
    run(session, failures=failures)
    run(session, failures=failures)
    assert failures[bad.id] == process_calls.MAX_TRIES
    assert run(session, failures=failures) == {"processed": 0, "failed": 0, "skipped": 1}
