from datetime import UTC, datetime

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.models import AuditLog, Callback, CampaignEvent, Customer, Policy


def _callback(policy, status="pending"):
    return Callback(
        customer_id=policy.vehicle.customer_id,
        policy_id=policy.id,
        scheduled_at=datetime.now(UTC),
        status=status,
    )


def test_policy_is_unique_per_insurer(session, make_policy):
    first = make_policy()
    session.add(
        Policy(
            vehicle_id=first.vehicle_id,
            insurer=first.insurer,
            policy_number=first.policy_number,
            policy_type="comprehensive",
            expiry_date=first.expiry_date,
        )
    )
    with pytest.raises(IntegrityError, match="uq_policies_insurer_number"):
        session.commit()


def test_only_one_pending_callback(session, make_policy):
    policy = make_policy()
    session.add_all([_callback(policy, "done"), _callback(policy)])
    session.commit()
    session.add(_callback(policy))
    with pytest.raises(IntegrityError, match="uq_callbacks_one_pending"):
        session.commit()


def test_campaign_stage_cannot_repeat(session, make_policy):
    policy = make_policy()
    event = dict(customer_id=policy.vehicle.customer_id, policy_id=policy.id, campaign_stage="d15")
    session.add(CampaignEvent(**event))
    session.commit()
    session.add(CampaignEvent(**event))
    with pytest.raises(IntegrityError, match="uq_campaign_events_stage"):
        session.commit()


def test_database_rejects_non_e164_phone(session):
    session.add(Customer(name="x", phone="9876543210"))
    with pytest.raises(IntegrityError, match="ck_customers_phone_e164"):
        session.commit()


def test_audit_log_records_changes_without_pii(session, make_policy):
    policy = make_policy()
    policy.status = "renewed"
    session.commit()
    entry = session.scalar(select(AuditLog).where(AuditLog.entity == "policies", AuditLog.action == "update"))
    assert entry.changes["status"] == ["active", "renewed"]
    created = session.scalar(select(AuditLog).where(AuditLog.entity == "customers"))
    assert created.changes["phone"] == "[redacted]"


def test_audit_log_is_append_only(session, make_policy):
    make_policy()
    with pytest.raises(DBAPIError, match="append-only"):
        session.execute(text("DELETE FROM audit_log"))
