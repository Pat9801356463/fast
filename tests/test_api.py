import io

from sqlalchemy import func, select

from app.config import Settings, get_settings
from app.main import app
from app.models import AuditLog, Customer, Policy
from app.services.importer import import_csv
from scripts.seed import rows, to_csv
from tests.conftest import AS_OF


def _expiring(client, **params):
    response = client.get("/policies/expiring", params={"as_of": AS_OF.isoformat(), **params})
    assert response.status_code == 200, response.text
    return response.json()


def test_auth(client):
    assert client.get("/customers", headers={"Authorization": "Bearer wrong"}).status_code == 401
    app.dependency_overrides[get_settings] = lambda: Settings(service_token="")
    try:
        assert client.get("/customers").status_code == 503
    finally:
        app.dependency_overrides.clear()


def test_expiring_returns_the_right_set(client, make_policy):
    due = make_policy(days=15)
    today = make_policy(days=0)
    make_policy(days=31)
    make_policy(days=-1)
    make_policy(status="renewed")
    make_policy(dnc=True)
    make_policy(consent=False)
    stale = make_policy(days=7)  # renewed, but the old row was never marked
    renewal = make_policy(days=372, vehicle=stale.vehicle)

    ids = [item["policy"]["id"] for item in _expiring(client)]
    assert ids == [today.id, due.id]
    assert renewal.id not in ids
    assert [i["policy"]["id"] for i in _expiring(client, days=[15, 7])] == [due.id]
    assert len(_expiring(client, contactable_only=False)) == 4


def test_split_covers_do_not_replace_each_other(client, make_policy):
    third_party = make_policy(days=10, policy_type="third_party")
    make_policy(days=70, policy_type="own_damage", vehicle=third_party.vehicle)
    assert [i["policy"]["id"] for i in _expiring(client)] == [third_party.id]


def test_call_creation_is_gated_and_idempotent(client, make_policy):
    policy = make_policy()
    body = {"policy_id": policy.id, "idempotency_key": "campaign-d15-1"}
    first = client.post("/calls", json=body)
    again = client.post("/calls", json=body)
    assert (first.status_code, again.status_code) == (201, 200)
    assert first.json()["id"] == again.json()["id"]
    assert first.json()["verdict"] is None

    for blocked in (make_policy(dnc=True), make_policy(consent=False), make_policy(status="renewed")):
        response = client.post("/calls", json={"policy_id": blocked.id, "idempotency_key": f"key-{blocked.id:05d}"})
        assert response.status_code == 409


def test_turns_and_finished_calls(client, make_policy):
    call = client.post("/calls", json={"policy_id": make_policy().id, "idempotency_key": "turns-key-1"}).json()
    url = f"/calls/{call['id']}"
    turn = {"seq": 0, "speaker": "agent", "text": "Namaste"}
    assert client.post(f"{url}/turns", json=turn).status_code == 201
    assert client.post(f"{url}/turns", json=turn).status_code == 200
    assert client.post(f"{url}/turns", json=turn | {"text": "other"}).status_code == 409
    assert client.patch(url, json={"status": "completed"}).status_code == 200
    assert client.patch(url, json={"status": "dialing"}).status_code == 409
    assert [t["text"] for t in client.get(url).json()["turns"]] == ["Namaste"]


def test_customer_policy_endpoints(client, session):
    customer = client.post("/customers", json={"name": "Asha", "phone": "60000 12345", "consent": True}).json()
    assert customer["phone"] == "+916000012345"
    vehicle = client.post(f"/customers/{customer['id']}/vehicles", json={"registration_number": "br 01 ab 1234"})
    assert vehicle.json()["registration_number"] == "BR01AB1234"
    policy = {
        "vehicle_id": vehicle.json()["id"],
        "insurer": "Demo",
        "policy_number": "A1",
        "policy_type": "comprehensive",
        "expiry_date": "2027-01-01",
    }
    assert client.post("/policies", json=policy).status_code == 201
    duplicate = client.post("/policies", json=policy)
    assert duplicate.status_code == 409
    assert duplicate.json()["constraint"] == "uq_policies_insurer_number"

    url = f"/customers/{customer['id']}"
    assert client.patch(url, json={"do_not_call": True}).status_code == 200
    assert client.patch(url, json={"do_not_call": False}).status_code == 409
    assert session.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.actor == "service")) >= 4


HEADER = "name,phone,consent,do_not_call,registration_number,insurer,policy_number,policy_type,expiry_date\n"


def _load(session, *lines):
    report = import_csv(session, io.StringIO(HEADER + "".join(f"{line}\n" for line in lines)))
    session.commit()
    return report


def test_importer_rejects_bad_rows_and_keeps_good_ones(session):
    with open("data/sample_import.csv", newline="") as handle:
        report = import_csv(session, handle)
    session.commit()
    assert report.imported == 2
    assert [line for line, _ in report.rejected] == [4, 5, 6]
    # The rejected duplicate-policy row must not leave its customer behind.
    assert session.scalar(select(func.count()).select_from(Customer)) == 2


def test_reimport_is_idempotent_and_respects_opt_out(session):
    row = "Asha,6000012345,yes,no,BR01AB1234,Demo,A1,comprehensive,2027-01-01"
    _load(session, row)
    before = session.scalar(select(func.count()).select_from(AuditLog))
    _load(session, row)
    assert session.scalar(select(func.count()).select_from(AuditLog)) == before

    customer = session.scalar(select(Customer))
    _load(session, row.replace("yes,no", "no,yes"))
    report = _load(session, row)
    session.refresh(customer)
    assert (customer.consent, customer.do_not_call) == (False, True)
    assert report.warnings


def test_seed_edge_cases(client, session):
    report = import_csv(session, io.StringIO(to_csv(rows(300, AS_OF))), synthetic=True)
    session.commit()
    assert report.rejected == []
    assert session.scalar(select(func.count()).select_from(Customer)) == 300
    assert session.scalar(select(func.count()).select_from(Policy)) == 345

    found = _expiring(client, days=[30, 15, 7, 1])
    assert found
    assert all(i["customer"]["consent"] and not i["customer"]["do_not_call"] for i in found)
    # Customers 5 (DNC), 6 (no consent), 7 and 8 (renewed) of every 20 never show up.
    excluded = {f"+9160000{i:05d}" for i in range(300) if i % 20 in (5, 6, 7)}
    assert not excluded & {i["customer"]["phone"] for i in found}
    stale = {f"SYN-{i:05d}-A" for i in range(300) if i % 20 == 8}
    assert not stale & {i["policy"]["policy_number"] for i in found}
