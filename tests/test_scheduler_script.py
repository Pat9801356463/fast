import pytest
from sqlalchemy import func, select

from app.models import Call
from scripts import scheduler
from tests.scheduler_helpers import NOW, make_policy, settings


def calls(session):
    session.expire_all()
    return session.scalar(select(func.count()).select_from(Call))


def test_a_dry_run_pass_keeps_nothing(session):
    make_policy(session, days=5)
    report = scheduler.run_pass(settings(scheduler_mode="dry_run"), now=NOW)
    assert not report.persisted and calls(session) == 0


def test_dry_run_flag_under_live_mode_previews_the_live_gates_without_writing(session):
    make_policy(session, i=1, days=5, is_synthetic=True)
    make_policy(session, i=2, days=5)
    cfg = settings(scheduler_mode="live", dial_allowlist="+919000000002")
    preview = scheduler.run_pass(cfg, force_dry_run=True, now=NOW)
    assert not preview.persisted and calls(session) == 0
    assert preview.enqueued == 1 and preview.held["synthetic_customer"] == 1
    # (a real live pass would hand the call to LiveKit; that path is covered with a fake client elsewhere)


def test_the_loop_survives_a_failed_pass_and_stops_when_asked(monkeypatch):
    outcomes = [RuntimeError("db down"), "ok", "ok"]
    seen, slept = [], []

    def fake_pass(cfg, force_dry_run=False):
        item = outcomes.pop(0)
        seen.append(item)
        if isinstance(item, Exception):
            raise item
        from app.services.scheduler.report import TickReport

        return TickReport(persisted=False)

    monkeypatch.setattr(scheduler, "run_pass", fake_pass)
    scheduler.serve(settings(), loop=True, interval=7, sleep=slept.append, max_passes=3)
    assert len(seen) == 3 and slept == [7, 7]


def test_without_loop_it_runs_one_pass(monkeypatch):
    runs = []
    monkeypatch.setattr(
        scheduler,
        "run_pass",
        lambda cfg, force_dry_run=False: (
            runs.append(1) or pytest.importorskip("app.services.scheduler.report").TickReport(False)
        ),
    )
    scheduler.serve(settings(), loop=False, interval=1, sleep=lambda s: pytest.fail("should not sleep"))
    assert runs == [1]
