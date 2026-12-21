import threading
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from app.db import SessionLocal
from app.models import CampaignEvent, Policy
from app.services.scheduler import planner
from tests.scheduler_helpers import NOW, make_policy


def events(session):
    return [
        (e.policy_id, e.campaign_stage, e.status)
        for e in session.scalars(select(CampaignEvent).order_by(CampaignEvent.policy_id))
    ]


@pytest.mark.parametrize(
    ("days", "stage"),
    [(30, "d30"), (16, "d30"), (15, "d15"), (8, "d15"), (7, "d7"), (2, "d7"), (1, "d1"), (0, "d1")],
)
def test_each_policy_gets_the_stage_it_is_in(session, days, stage):
    make_policy(session, days=days)
    assert planner.plan(session, NOW) == 1
    assert events(session) == [(1, stage, "pending")]


@pytest.mark.parametrize("days", [31, 90, -1, -30])
def test_policies_far_off_or_expired_get_nothing(session, days):
    make_policy(session, days=days)
    assert planner.plan(session, NOW) == 0


def test_planning_twice_creates_nothing_new(session):
    for i in range(1, 6):
        make_policy(session, i=i, days=i * 5)
    first = planner.plan(session, NOW)
    session.commit()
    assert first == 5 and planner.plan(session, NOW) == 0
    assert session.scalar(select(func.count()).select_from(CampaignEvent)) == 5


def test_customers_who_cannot_be_called_are_not_planned(session):
    make_policy(session, i=1, do_not_call=True)
    make_policy(session, i=2, consent=False)
    make_policy(session, i=3)
    planner.plan(session, NOW)
    assert [e[0] for e in events(session)] == [3]


def test_policies_that_are_not_active_or_are_covered_by_a_later_one_are_not_planned(session):
    _, renewed = make_policy(session, i=1)
    renewed.status = "renewed"
    _, old = make_policy(session, i=2)
    session.add(Policy(vehicle_id=old.vehicle_id, insurer="Acme", policy_number="NEW", policy_type="comprehensive",
                       status="active", expiry_date=old.expiry_date + timedelta(days=365)))  # fmt: skip
    session.commit()
    assert planner.plan(session, NOW) == 0
    assert events(session) == []


def test_a_policy_imported_late_gets_only_the_stage_it_is_in(session):
    make_policy(session, days=5)
    planner.plan(session, NOW)
    assert [e[1] for e in events(session)] == ["d7"]


def test_a_new_stage_gets_its_own_event_as_the_policy_ages(session):
    make_policy(session, days=20)
    planner.plan(session, NOW)
    session.commit()
    planner.plan(session, NOW + timedelta(days=6))  # 14 days left: d15
    planner.plan(session, NOW + timedelta(days=13))  # 7 days left: d7
    session.commit()
    assert [e[1] for e in events(session)] == ["d30", "d15", "d7"]


def test_every_page_of_policies_is_planned(session, monkeypatch):
    monkeypatch.setattr(planner, "PAGE", 2)
    for i in range(1, 8):
        make_policy(session, i=i, days=i)
    assert planner.plan(session, NOW) == 7


def test_two_schedulers_planning_at_once_create_each_event_once(session):
    for i in range(1, 31):
        make_policy(session, i=i, days=i % 25 + 1)
    gate, made = threading.Barrier(2), []

    def worker():
        with SessionLocal() as own:
            gate.wait(timeout=10)
            made.append(planner.plan(own, NOW))
            own.commit()

    threads = [threading.Thread(target=worker) for _ in range(2)]
    [t.start() for t in threads]
    [t.join(timeout=30) for t in threads]
    assert sum(made) == 30
    assert session.scalar(select(func.count()).select_from(CampaignEvent)) == 30
