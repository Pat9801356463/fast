import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.main import app
from app.models import ConversationMemory, FollowUp
from app.services.postcall import pipeline
from app.services.postcall.embedder import HashingEmbedder
from app.services.postcall.providers import get_embedding_model, get_llm
from scripts import replay
from tests.postcall_helpers import another_call, finished_call, talk


@pytest.fixture(autouse=True)
def providers(monkeypatch):
    # The endpoint reads the clock itself; pin it to the day the test data is built around.
    monkeypatch.setattr(pipeline, "now_ist", lambda: replay.NOON)
    app.dependency_overrides[get_llm] = lambda: None
    app.dependency_overrides[get_embedding_model] = lambda: HashingEmbedder()
    yield
    app.dependency_overrides.clear()


def test_process_scores_a_call(client, session):
    call = finished_call(session, talk("mujhe kisi insaan se baat karni hai"))
    body = client.post(f"/calls/{call.id}/process").json()
    assert (body["verdict"], body["next_action"], body["already_processed"]) == (
        "human_required",
        "assign_agent",
        False,
    )
    assert body["actions"] == ["escalation_created"]


def test_process_is_idempotent_and_force_rescores(client, session):
    call = finished_call(session, talk("haan renew karna hai"))
    client.post(f"/calls/{call.id}/process")
    assert client.post(f"/calls/{call.id}/process").json()["already_processed"] is True
    forced = client.post(f"/calls/{call.id}/process?force=true").json()
    assert forced["already_processed"] is False and forced["verdict"] == "interested"


def test_process_errors(client, session):
    assert client.post("/calls/999/process").status_code == 404
    live = finished_call(session, talk("haan"), status="in_progress")
    assert client.post(f"/calls/{live.id}/process").status_code == 409


def test_the_call_resource_shows_the_outcome(client, session):
    call = finished_call(session, talk("mehenga hai"))
    assert client.get(f"/calls/{call.id}").json()["verdict"] is None  # not scored yet: NULL, not "false"
    client.post(f"/calls/{call.id}/process")
    body = client.get(f"/calls/{call.id}").json()
    assert (body["verdict"], body["next_action"], body["intent"]) == ("price_concern", "agent_followup", "negotiate")
    assert body["processed_at"] and body["verdict_reason"] == "price_objection" and 0 < body["confidence"] <= 1


def test_staff_endpoints_need_the_service_token(session):
    call = finished_call(session, talk("haan"))
    anonymous = TestClient(app)
    agent = TestClient(app, headers={"Authorization": "Bearer agent-token"})
    for caller in (anonymous, agent):
        assert caller.post(f"/calls/{call.id}/process").status_code in (401, 403)
        assert caller.get(f"/memory/{call.customer_id}").status_code in (401, 403)
        assert caller.post("/memory/search", json={"customer_id": 1, "query": "price"}).status_code in (401, 403)
        assert caller.get("/follow-ups").status_code in (401, 403)
        assert caller.patch("/follow-ups/1", json={"status": "closed"}).status_code in (401, 403)


# ---- memory


def three_calls(session):
    first = finished_call(session, talk("mehenga hai"))
    second = another_call(session, first, talk("mujhe kisi insaan se baat karni hai"), index=11)
    third = another_call(session, first, talk("kal 3 baje call karna"), index=12)
    return first, second, third


def test_recent_memory_is_newest_first_and_limited(client, session):
    first, second, third = three_calls(session)
    for call in (first, second, third):
        client.post(f"/calls/{call.id}/process")
    rows = client.get(f"/memory/{first.customer_id}").json()
    assert [r["call_id"] for r in rows] == [third.id, second.id, first.id]
    assert len(client.get(f"/memory/{first.customer_id}?limit=2").json()) == 2
    assert client.get("/memory/999").status_code == 404


def test_search_finds_the_closest_summary_for_one_customer(client, session):
    first, second, third = three_calls(session)
    stranger = finished_call(session, talk("mehenga hai"), index=2)
    for call in (first, second, third, stranger):
        client.post(f"/calls/{call.id}/process")
    hits = client.post(
        "/memory/search", json={"customer_id": first.customer_id, "query": "customer raised a price concern", "k": 2}
    ).json()
    assert hits[0]["call_id"] == first.id
    assert hits[0]["distance"] <= hits[1]["distance"]
    assert stranger.id not in [h["call_id"] for h in hits]


def test_search_ignores_vectors_from_another_model(client, session):
    first, *_ = three_calls(session)
    client.post(f"/calls/{first.id}/process")
    row = session.scalar(select(ConversationMemory).where(ConversationMemory.call_id == first.id))
    row.embedding_model = "some-other-model"
    session.commit()
    body = {"customer_id": first.customer_id, "query": "price concern"}
    assert client.post("/memory/search", json=body).json() == []


def test_search_validation_and_switches(client, session):
    first, *_ = three_calls(session)
    assert client.post("/memory/search", json={"customer_id": 999, "query": "price"}).status_code == 404
    assert client.post("/memory/search", json={"customer_id": first.customer_id, "query": "p"}).status_code == 422
    assert (
        client.post("/memory/search", json={"customer_id": first.customer_id, "query": "price", "k": 99}).status_code
        == 422
    )
    app.dependency_overrides[get_embedding_model] = lambda: None
    assert client.post("/memory/search", json={"customer_id": first.customer_id, "query": "price"}).status_code == 503


# ---- follow-ups


def test_follow_ups_list_filter_and_close(client, session):
    first, second, third = three_calls(session)
    for call in (first, second, third):
        client.post(f"/calls/{call.id}/process")
    everything = client.get("/follow-ups").json()
    assert {f["kind"] for f in everything} == {"escalation"} and len(everything) == 2
    assert everything[0]["id"] < everything[1]["id"]  # oldest first
    assert {"customer_id", "policy_id", "call_id", "reason", "status"} <= set(everything[0])
    assert client.get("/follow-ups?kind=manual_review").json() == []
    assert len(client.get(f"/follow-ups?customer_id={first.customer_id}").json()) == 2

    closed = client.patch(f"/follow-ups/{everything[0]['id']}", json={"status": "closed"}).json()
    assert closed["status"] == "closed"
    assert len(client.get("/follow-ups").json()) == 1
    assert len(client.get("/follow-ups?status=closed").json()) == 1
    assert session.get(FollowUp, everything[0]["id"]).status == "closed"


def test_follow_up_errors(client):
    assert client.patch("/follow-ups/999", json={"status": "closed"}).status_code == 404
    assert client.patch("/follow-ups/1", json={"status": "open"}).status_code == 422
    assert client.get("/follow-ups?kind=nonsense").status_code == 422
