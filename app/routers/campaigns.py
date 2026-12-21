from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import exists, func, select
from sqlalchemy.orm import Session

from app.auth import get_api_session, require_service_token
from app.models import Call, Callback, CampaignEvent
from app.schemas import CallbackOut, CampaignEventOut
from app.services.scheduler.gates import ACTIVE

router = APIRouter(tags=["campaigns"], dependencies=[Depends(require_service_token)])


def _event_out(session: Session, event: CampaignEvent) -> CampaignEventOut:
    attempts = session.scalar(
        select(func.count()).where(
            Call.campaign_event_id == event.id, ~func.coalesce(Call.ended_reason, "").like("blocked:%")
        )
    )
    return CampaignEventOut(
        **{c: getattr(event, c) for c in CampaignEventOut.model_fields if c != "attempts"}, attempts=attempts
    )


@router.get("/campaign-events", response_model=list[CampaignEventOut])
def list_events(
    status: Literal["pending", "active", "done", "skipped", "exhausted"] | None = None,
    stage: Literal["d30", "d15", "d7", "d1"] | None = None,
    customer_id: int | None = None,
    policy_id: int | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    session: Session = Depends(get_api_session),
):
    """Every reminder the scheduler planned, and where it stands. skip_reason says why one was dropped."""
    query = select(CampaignEvent)
    for column, value in ((CampaignEvent.status, status), (CampaignEvent.campaign_stage, stage),
                          (CampaignEvent.customer_id, customer_id), (CampaignEvent.policy_id, policy_id)):  # fmt: skip
        if value is not None:
            query = query.where(column == value)
    rows = session.scalars(
        query.order_by(CampaignEvent.created_at.desc(), CampaignEvent.id.desc()).limit(limit).offset(offset)
    )
    return [_event_out(session, e) for e in rows]


@router.post("/campaign-events/{event_id}/reopen", response_model=CampaignEventOut)
def reopen_event(event_id: int, session: Session = Depends(get_api_session)):
    """Give a skipped or exhausted reminder another chance, for example after a person has checked a
    claimed renewal. The gates still apply: if the reason it was skipped is still true, it is skipped again."""
    event = session.get(CampaignEvent, event_id)
    if event is None:
        raise HTTPException(404, "campaign event not found")
    if event.status not in ("skipped", "exhausted"):
        raise HTTPException(409, f"only a skipped or exhausted reminder can be reopened, this one is {event.status}")
    event.status, event.skip_reason, event.next_attempt_at = "pending", None, None
    session.commit()
    return _event_out(session, event)


@router.get("/callbacks", response_model=list[CallbackOut])
def list_callbacks(
    status: Literal["pending", "done", "cancelled"] | None = "pending",
    customer_id: int | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    session: Session = Depends(get_api_session),
):
    """Callbacks customers asked for, soonest first."""
    query = select(Callback)
    if status:
        query = query.where(Callback.status == status)
    if customer_id:
        query = query.where(Callback.customer_id == customer_id)
    return session.scalars(query.order_by(Callback.scheduled_at, Callback.id).limit(limit).offset(offset)).all()


@router.post("/callbacks/{callback_id}/cancel", response_model=CallbackOut)
def cancel_callback(callback_id: int, session: Session = Depends(get_api_session)):
    callback = session.get(Callback, callback_id)
    if callback is None:
        raise HTTPException(404, "callback not found")
    if callback.status != "pending":
        raise HTTPException(409, f"callback is already {callback.status}")
    in_flight = exists().where(Call.callback_id == callback.id, Call.status.in_(ACTIVE))
    if session.scalar(select(in_flight)):
        raise HTTPException(409, "a call for this callback is in progress; it cannot be cancelled now")
    callback.status, callback.note = "cancelled", "cancelled_by_staff"
    session.commit()
    return callback
