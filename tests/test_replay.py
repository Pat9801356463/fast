from datetime import datetime
from pathlib import Path

import pytest

from app.clock import IST
from app.models import NEXT_ACTIONS, VERDICTS
from app.services.postcall.executor import callback_time
from app.services.postcall.schema import Extraction, Merged
from scripts import replay
from tests.postcall_helpers import SETTINGS

DATA = Path(__file__).resolve().parent.parent / "data"
GOLDEN, HOLDOUT = DATA / "golden_calls.jsonl", DATA / "holdout_calls.jsonl"


@pytest.mark.parametrize("path", [GOLDEN, HOLDOUT])
def test_case_files_are_well_formed(path):
    cases = replay.load_cases(path)
    ids = [c["id"] for c in cases]
    assert len(ids) == len(set(ids))
    for case in cases:
        assert case["expect"]["verdict"] in VERDICTS and case["expect"]["next_action"] in NEXT_ACTIONS
        assert case["status"] in ("completed", "voicemail", "no_answer", "failed")
        for event in case["events"]:
            assert event[0] in ("agent", "customer", "tool")


def test_the_golden_set_is_big_enough_and_varied():
    cases = replay.load_cases(GOLDEN)
    assert len(cases) >= 50
    assert {t for c in cases for t in c["tags"]} >= {"hinglish", "english", "devanagari", "trap"}
    assert {c["expect"]["verdict"] for c in cases} == set(VERDICTS)


def test_golden_calls_replay_to_their_labels(session):
    results = replay.replay(session, replay.load_cases(GOLDEN), SETTINGS)
    metrics = replay.metrics(results)
    wrong = [(r.case_id, r.verdict, r.action) for r in results if not (r.verdict_ok and r.action_ok)]
    assert not wrong, wrong
    assert metrics["unsafe actions"] == 0


def test_fresh_phrasing_never_causes_an_unsafe_action(session):
    """The holdout was written after the rules were tuned. It is not expected to be perfect: the rules
    are a thin layer and the LLM covers the long tail. What must hold is that when the system acts
    by itself it is right, and that what it does not understand goes to a person."""
    results = replay.replay(session, replay.load_cases(HOLDOUT), SETTINGS)
    metrics = replay.metrics(results)
    assert metrics["unsafe actions"] == 0
    assert metrics["accuracy when automatic"] >= 0.95
    assert metrics["verdict accuracy"] >= 0.65  # a floor against regressions, not a target
    for r in results:
        if not r.action_ok:
            assert r.action == "manual_review", f"{r.case_id}: wrong automatic action {r.action}"


def test_replay_refuses_to_truncate_a_real_database():
    for url in ("postgresql+psycopg://u:p@h/insurance", "postgresql://u:p@h/prod"):
        with pytest.raises(SystemExit):
            replay._guard(url)
    replay._guard("postgresql+psycopg://u:p@h/insurance_test")
    replay._guard("postgresql+psycopg://u:p@h/insurance_replay")


def test_f1_is_computed_per_verdict():
    def r(expected, got):
        return replay.Result("x", expected, "a", got, "a", 1.0, [], [])

    table = {row[0]: row for row in replay.f1_table([r("a", "a"), r("a", "b"), r("b", "b")])}
    assert table["a"][2:] == (1.0, 0.5, pytest.approx(2 / 3))
    assert table["b"][2:] == (0.5, 1.0, pytest.approx(2 / 3))


def test_an_unexpected_irreversible_action_is_flagged_unsafe():
    unsafe = replay.Result("x", "interested", "agent_followup", "not_interested", "close_campaign", 0.9, [], [])
    safe = replay.Result("x", "interested", "agent_followup", "unknown", "manual_review", 0.0, [], [])
    assert unsafe.unsafe and not safe.unsafe


# ---- how a stated callback becomes a time


CALL = datetime(2026, 12, 17, 12, 0, tzinfo=IST)


def merged(**kw):
    return Merged(Extraction(callback_requested=True, **kw))


@pytest.mark.parametrize(
    ("kw", "expected"),
    [
        (dict(callback_day="tomorrow", callback_time="15:30"), datetime(2026, 12, 18, 15, 30, tzinfo=IST)),
        (dict(callback_day="tomorrow", callback_daypart="morning"), datetime(2026, 12, 18, 10, 0, tzinfo=IST)),
        (dict(callback_day="tomorrow", callback_daypart="afternoon"), datetime(2026, 12, 18, 14, 0, tzinfo=IST)),
        (
            dict(callback_day="day_after_tomorrow", callback_daypart="evening"),
            datetime(2026, 12, 19, 18, 0, tzinfo=IST),
        ),
        (dict(callback_day="2026-12-24", callback_time="11:00"), datetime(2026, 12, 24, 11, 0, tzinfo=IST)),
        (
            dict(callback_day="tomorrow", callback_time="10:00", callback_daypart="evening"),
            datetime(2026, 12, 18, 10, 0, tzinfo=IST),
        ),
    ],
)
def test_callback_time(kw, expected):
    assert callback_time(merged(**kw), CALL) == expected


@pytest.mark.parametrize("kw", [dict(), dict(callback_day="tomorrow"), dict(callback_time="15:00")])
def test_nothing_is_guessed(kw):
    assert callback_time(merged(**kw), CALL) is None


def test_no_extraction_means_no_time():
    assert callback_time(None, CALL) is None


def test_relative_days_count_from_the_call_not_from_processing():
    late = datetime(2026, 12, 17, 23, 30, tzinfo=IST)
    assert callback_time(merged(callback_day="tomorrow", callback_time="15:00"), late).day == 18
