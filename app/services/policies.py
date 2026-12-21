from datetime import date, timedelta

from sqlalchemy import and_, exists, or_, select
from sqlalchemy.orm import Session, aliased, contains_eager

from app.models import Customer, Policy, Vehicle


def superseded():
    """True when the same vehicle already holds a later policy covering this one.

    Catches renewals where the old row was never marked "renewed". Policies of a
    different type (separate third-party and own-damage covers) do not replace
    each other, but a comprehensive policy replaces either.
    """
    later = aliased(Policy)
    return exists().where(
        later.vehicle_id == Policy.vehicle_id,
        later.id != Policy.id,
        later.expiry_date > Policy.expiry_date,
        later.status.in_(("active", "renewed")),
        or_(
            later.policy_type == Policy.policy_type,
            later.policy_type == "comprehensive",
        ),
    )


def expiring_policies(
    session: Session,
    *,
    as_of: date,
    days: list[int] | None = None,
    within_days: int = 30,
    contactable_only: bool = True,
    limit: int = 500,
    offset: int = 0,
) -> list[Policy]:
    if days:
        window = Policy.expiry_date.in_([as_of + timedelta(days=d) for d in days])
    else:
        window = Policy.expiry_date.between(as_of, as_of + timedelta(days=within_days))

    stmt = (
        select(Policy)
        .join(Policy.vehicle)
        .join(Vehicle.customer)
        .options(contains_eager(Policy.vehicle).contains_eager(Vehicle.customer))
        .where(Policy.status == "active", window, ~superseded())
        .order_by(Policy.expiry_date, Policy.id)
        .limit(limit)
        .offset(offset)
    )
    if contactable_only:
        stmt = stmt.where(and_(Customer.consent.is_(True), Customer.do_not_call.is_(False)))
    return list(session.scalars(stmt).unique())


def is_superseded(session: Session, policy_id: int) -> bool:
    return session.scalar(select(Policy.id).where(Policy.id == policy_id, superseded())) is not None
