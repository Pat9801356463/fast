"""Create each policy's reminder for the stage it is in now."""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.clock import IST
from app.models import CampaignEvent
from app.services.policies import expiring_policies
from app.services.scheduler.windows import stage_for

PAGE = 500


def plan(session: Session, now: datetime) -> int:
    """Insert one pending event per (customer, policy, stage). Safe to run on every pass: the unique
    key makes a repeat a no-op, so a restart or a second scheduler cannot create a reminder twice."""
    today = now.astimezone(IST).date()
    created, offset = 0, 0
    while page := expiring_policies(
        session, as_of=today, within_days=30, contactable_only=True, limit=PAGE, offset=offset
    ):
        wanted = {p.id: (p, stage_for((p.expiry_date - today).days)) for p in page}
        have = set(
            session.execute(
                select(CampaignEvent.policy_id, CampaignEvent.campaign_stage).where(CampaignEvent.policy_id.in_(wanted))
            )
        )
        for policy, stage in wanted.values():
            if stage is None or (policy.id, stage) in have:
                continue  # already planned: the common case on every pass after the first
            # ON CONFLICT is still the safety net when two schedulers plan at the same moment.
            result = session.execute(
                insert(CampaignEvent)
                .values(
                    customer_id=policy.vehicle.customer_id,
                    policy_id=policy.id,
                    campaign_stage=stage,
                    status="pending",
                    created_at=now,
                    updated_at=now,
                )  # fmt: skip
                .on_conflict_do_nothing(constraint="uq_campaign_events_stage")
                .returning(CampaignEvent.id)
            )
            created += len(result.all())
        offset += PAGE
    return created
