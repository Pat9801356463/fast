"""What the agency dashboard needs beyond the existing endpoints: a summary, a verdict override, the audit trail."""

from datetime import datetime, time, timedelta

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth import get_api_session, require_service_token
from app.clock import IST
from app.models import VERDICTS, AuditLog, Call, Callback, CampaignEvent, Customer, FollowUp
from app.schemas import CallOut, In

router = APIRouter(tags=["dashboard"], dependencies=[Depends(require_service_token)])


def staff_session(session: Session = Depends(get_api_session), x_staff_name: str | None = Header(None)) -> Session:
    """Changes made from the dashboard are recorded under the staff member's name."""
    name = (x_staff_name or "").strip()[:40]
    session.info["actor"] = f"staff:{name}" if name else "staff"
    return session


class Review(In):
    verdict: str
    note: str = Field(min_length=3, max_length=300)


@router.get("/dashboard/summary")
def summary(session: Session = Depends(get_api_session)):
    start = datetime.combine(datetime.now(IST).date(), time(0), IST)
    week = start - timedelta(days=6)

    def counts(column, *where):
        return dict(session.execute(select(column, func.count()).where(*where).group_by(column)).all())

    unassigned = session.scalar(
        select(func.count()).select_from(FollowUp).where(FollowUp.status == "open", FollowUp.assigned_to.is_(None))
    )
    return {
        "calls_today": session.scalar(select(func.count()).select_from(Call).where(Call.created_at >= start)),
        "verdicts_7d": counts(Call.verdict, Call.verdict.is_not(None), Call.created_at >= week),
        "needs_review": session.scalar(
            select(func.count()).select_from(Call).where(Call.next_action == "manual_review", Call.created_at >= week)
        ),
        "follow_ups_open": counts(FollowUp.kind, FollowUp.status == "open"),
        "follow_ups_unassigned": unassigned,
        "callbacks": counts(Callback.status),
        "campaign": counts(CampaignEvent.status),
        "customers": session.scalar(select(func.count()).select_from(Customer)),
    }


@router.post("/calls/{call_id}/review", response_model=CallOut)
def review(call_id: int, body: Review, session: Session = Depends(staff_session)):
    """A person corrects the verdict. The old value, the new one, who and why are kept in the audit log.

    This changes the record only. It does not re-run the post-call actions; use the follow-up and callback
    controls for those. Marking do_not_call also stops all future calls to the customer.
    """
    if body.verdict not in VERDICTS:
        raise HTTPException(422, f"verdict must be one of: {', '.join(VERDICTS)}")
    call = session.get(Call, call_id, with_for_update=True)
    if call is None:
        raise HTTPException(404, "call not found")
    call.verdict, call.verdict_reason = body.verdict, f"staff review: {body.note.strip()}"
    if body.verdict == "do_not_call":
        session.get(Customer, call.customer_id).do_not_call = True
    session.commit()
    session.refresh(call)
    return call


@router.get("/audit")
def audit(
    entity: str | None = None,
    entity_id: int | None = None,
    limit: int = Query(50, ge=1, le=200),
    session: Session = Depends(get_api_session),
):
    query = select(AuditLog).order_by(AuditLog.id.desc()).limit(limit)
    if entity:
        query = query.where(AuditLog.entity == entity)
    if entity_id is not None:
        query = query.where(AuditLog.entity_id == entity_id)
    return [
        {"id": r.id, "at": r.created_at, "actor": r.actor, "action": r.action, "entity": r.entity,
         "entity_id": r.entity_id, "changes": r.changes}
        for r in session.scalars(query)
    ]  # fmt: skip
