from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import get_api_session, require_service_token
from app.models import Call, FollowUp
from app.schemas import FollowUpOut, FollowUpPatch
from app.services.agent_tools import now_ist

router = APIRouter(prefix="/follow-ups", tags=["follow-ups"], dependencies=[Depends(require_service_token)])


def _out(row: FollowUp, call: Call) -> FollowUpOut:
    return FollowUpOut(
        id=row.id, call_id=row.call_id, customer_id=call.customer_id, policy_id=call.policy_id,
        kind=row.kind, reason=row.reason, status=row.status, assigned_to=row.assigned_to,
        assigned_at=row.assigned_at, created_at=row.created_at,
    )  # fmt: skip


@router.get("", response_model=list[FollowUpOut])
def list_follow_ups(
    status: Literal["open", "closed"] = "open",
    kind: Literal["escalation", "renewal_link", "verify_renewal", "manual_review"] | None = None,
    customer_id: int | None = None,
    assigned_to: str | None = None,
    unassigned: bool = False,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    session: Session = Depends(get_api_session),
):
    """What humans owe after calls, oldest first so nothing waits behind newer work."""
    query = select(FollowUp, Call).join(Call, FollowUp.call_id == Call.id).where(FollowUp.status == status)
    if kind:
        query = query.where(FollowUp.kind == kind)
    if customer_id:
        query = query.where(Call.customer_id == customer_id)
    if assigned_to:
        query = query.where(FollowUp.assigned_to == assigned_to)
    if unassigned:
        query = query.where(FollowUp.assigned_to.is_(None))
    rows = session.execute(query.order_by(FollowUp.created_at, FollowUp.id).limit(limit).offset(offset)).all()
    return [_out(f, c) for f, c in rows]


@router.patch("/{follow_up_id}", response_model=FollowUpOut)
def close_follow_up(follow_up_id: int, body: FollowUpPatch, session: Session = Depends(get_api_session)):
    row = session.get(FollowUp, follow_up_id)
    if row is None:
        raise HTTPException(404, "follow-up not found")
    if body.status:
        row.status = body.status
    if "assigned_to" in body.model_fields_set:
        row.assigned_to = body.assigned_to
        row.assigned_at = now_ist() if body.assigned_to else None
    session.commit()
    return _out(row, session.get(Call, row.call_id))
