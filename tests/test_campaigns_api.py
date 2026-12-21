from datetime import timedelta

from sqlalchemy import select

from app.models import Callback
from tests.scheduler_helpers import NOW, make_call, make_callback, make_event, make_follow_up, make_policy


def test_events_are_listed_with_attempts_and_filters(client, session):
    cust, policy = make_policy(session, days=5)
    done = make_event(session, cust, policy, "d7", status="done")
    make_call(session, cust, policy, status="no_answer", campaign_event_id=done.id, key="a")
    make_call(
        session, cust, policy, status="failed", ended_reason="blocked:no_consent", campaign_event_id=done.id, key="b"
    )
    _, other = make_policy(session, i=2, days=5)
    make_event(session, other.vehicle.customer, other, "d1", status="skipped", skip_reason="do_not_call")

    everything = client.get("/campaign-events").json()
    assert [e["campaign_stage"] for e in everything] == ["d1", "d7"]  # newest first
    seven = next(e for e in everything if e["campaign_stage"] == "d7")
    assert seven["attempts"] == 1  # the call a safety gate stopped never rang
    assert [e["skip_reason"] for e in client.get("/campaign-events?status=skipped").json()] == ["do_not_call"]
    assert len(client.get("/campaign-events?stage=d7").json()) == 1
    assert len(client.get(f"/campaign-events?policy_id={policy.id}").json()) == 1
    assert client.get("/campaign-events?status=nonsense").status_code == 422


def test_a_skipped_reminder_can_be_reopened_but_not_a_live_one(client, session):
    cust, policy = make_policy(session, days=5)
    skipped = make_event(session, cust, policy, "d7", status="skipped", skip_reason="verdict_renewal_claimed")
    body = client.post(f"/campaign-events/{skipped.id}/reopen").json()
    assert (body["status"], body["skip_reason"], body["next_attempt_at"]) == ("pending", None, None)
    assert client.post(f"/campaign-events/{skipped.id}/reopen").status_code == 409
    assert client.post("/campaign-events/999/reopen").status_code == 404


def test_callbacks_are_listed_soonest_first_and_can_be_cancelled(client, session):
    cust, policy = make_policy(session, days=5)
    later = make_callback(session, cust, policy, NOW + timedelta(days=2))
    sooner = make_callback(session, cust, policy, NOW + timedelta(hours=1), status="done")
    rows = client.get("/callbacks").json()
    assert [r["id"] for r in rows] == [later.id]  # pending only by default
    assert [r["id"] for r in client.get("/callbacks?status=done").json()] == [sooner.id]
    cancelled = client.post(f"/callbacks/{later.id}/cancel").json()
    assert (cancelled["status"], cancelled["note"]) == ("cancelled", "cancelled_by_staff")
    assert client.get("/callbacks").json() == []
    assert len(client.get("/callbacks?status=cancelled").json()) == 1
    assert client.post(f"/callbacks/{later.id}/cancel").status_code == 409
    assert client.post("/callbacks/999/cancel").status_code == 404


def test_a_callback_being_dialed_cannot_be_cancelled(client, session):
    cust, policy = make_policy(session, days=5)
    cb = make_callback(session, cust, policy, NOW)
    make_call(session, cust, policy, status="dialing", callback_id=cb.id, key="live")
    assert client.post(f"/callbacks/{cb.id}/cancel").status_code == 409
    assert session.scalar(select(Callback.status).where(Callback.id == cb.id)) == "pending"


def test_a_follow_up_can_be_assigned_reassigned_and_taken_back(client, session):
    cust, policy = make_policy(session, days=5)
    row = make_follow_up(session, make_call(session, cust, policy, key="x"))
    mine = client.patch(f"/follow-ups/{row.id}", json={"assigned_to": "asha"}).json()
    assert mine["assigned_to"] == "asha" and mine["assigned_at"] and mine["status"] == "open"
    assert client.patch(f"/follow-ups/{row.id}", json={"assigned_to": "ravi"}).json()["assigned_to"] == "ravi"
    taken = client.patch(f"/follow-ups/{row.id}", json={"assigned_to": None}).json()
    assert (taken["assigned_to"], taken["assigned_at"]) == (None, None)


def test_follow_ups_can_be_filtered_by_assignee(client, session):
    cust, policy = make_policy(session, days=5)
    a = make_follow_up(session, make_call(session, cust, policy, key="a"))
    make_follow_up(session, make_call(session, cust, policy, key="b"), kind="manual_review")
    client.patch(f"/follow-ups/{a.id}", json={"assigned_to": "asha"})
    assert [f["id"] for f in client.get("/follow-ups?assigned_to=asha").json()] == [a.id]
    assert len(client.get("/follow-ups?unassigned=true").json()) == 1


def test_a_patch_must_do_something_and_closing_still_works(client, session):
    cust, policy = make_policy(session, days=5)
    row = make_follow_up(session, make_call(session, cust, policy, key="x"))
    assert client.patch(f"/follow-ups/{row.id}", json={}).status_code == 422
    assert client.patch(f"/follow-ups/{row.id}", json={"assigned_to": ""}).status_code == 422
    assert client.patch(f"/follow-ups/{row.id}", json={"status": "closed"}).json()["status"] == "closed"


def test_the_new_staff_endpoints_need_the_service_token(session):
    from fastapi.testclient import TestClient

    from app.main import app

    agent = TestClient(app, headers={"Authorization": "Bearer agent-token"})
    for method, path in (
        ("get", "/campaign-events"),
        ("post", "/campaign-events/1/reopen"),
        ("get", "/callbacks"),
        ("post", "/callbacks/1/cancel"),
    ):
        assert getattr(agent, method)(path).status_code in (401, 403)
        assert getattr(TestClient(app), method)(path).status_code in (401, 403)
