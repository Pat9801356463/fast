from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import Field
from sqlalchemy.orm import Session

from app.auth import get_api_session, require_service_token
from app.clock import today_ist
from app.models import Policy, Vehicle
from app.schemas import CustomerOut, ExpiringPolicy, PolicyIn, PolicyOut, PolicyPatch, VehicleOut
from app.services.policies import expiring_policies

router = APIRouter(prefix="/policies", tags=["policies"], dependencies=[Depends(require_service_token)])


def _get(session: Session, policy_id: int) -> Policy:
    policy = session.get(Policy, policy_id)
    if policy is None:
        raise HTTPException(404, "policy not found")
    return policy


@router.post("", response_model=PolicyOut, status_code=201)
def create_policy(body: PolicyIn, session: Session = Depends(get_api_session)):
    if session.get(Vehicle, body.vehicle_id) is None:
        raise HTTPException(404, "vehicle not found")
    policy = Policy(**body.model_dump())
    session.add(policy)
    session.commit()
    session.refresh(policy)
    return policy


# Declared before /{policy_id} so "expiring" is not parsed as an id.
@router.get("/expiring", response_model=list[ExpiringPolicy])
def expiring(
    days: list[Annotated[int, Field(ge=0, le=365)]] | None = Query(
        None, description="Exact days to expiry, e.g. days=30&days=15&days=7&days=1"
    ),
    within_days: int = Query(30, ge=0, le=365, description="Used when days is not given"),
    as_of: date | None = Query(None, description="Defaults to today in IST"),
    contactable_only: bool = True,
    limit: int = Query(500, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    session: Session = Depends(get_api_session),
):
    as_of = as_of or today_ist()
    rows = expiring_policies(
        session,
        as_of=as_of,
        days=days,
        within_days=within_days,
        contactable_only=contactable_only,
        limit=limit,
        offset=offset,
    )
    return [
        ExpiringPolicy(
            days_to_expiry=(p.expiry_date - as_of).days,
            policy=PolicyOut.model_validate(p),
            vehicle=VehicleOut.model_validate(p.vehicle),
            customer=CustomerOut.model_validate(p.vehicle.customer),
        )
        for p in rows
    ]


@router.get("/{policy_id}", response_model=PolicyOut)
def get_policy(policy_id: int, session: Session = Depends(get_api_session)):
    return _get(session, policy_id)


@router.patch("/{policy_id}", response_model=PolicyOut)
def update_policy(policy_id: int, body: PolicyPatch, session: Session = Depends(get_api_session)):
    policy = _get(session, policy_id)
    policy.status = body.status
    session.commit()
    session.refresh(policy)
    return policy
