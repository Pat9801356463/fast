from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth import get_api_session, require_service_token
from app.config import Settings, get_settings
from app.models import Call, ConversationTurn, Policy
from app.schemas import CallDetail, CallIn, CallOut, CallPatch, OutcomeOut, TurnIn, TurnOut
from app.services.agent_tools import add_turn as add_turn_once
from app.services.policies import is_superseded
from app.services.postcall.embedder import Embedder
from app.services.postcall.llm import LLMClient
from app.services.postcall.pipeline import NotFinished, process_call
from app.services.postcall.providers import get_embedding_model, get_llm

router = APIRouter(prefix="/calls", tags=["calls"], dependencies=[Depends(require_service_token)])

_FINISHED = {"completed", "failed", "no_answer", "voicemail"}


def _get(session: Session, call_id: int, *, lock: bool = False) -> Call:
    call = session.get(Call, call_id, with_for_update=lock)
    if call is None:
        raise HTTPException(404, "call not found")
    return call


def _by_key(session: Session, key: str) -> Call | None:
    return session.scalar(select(Call).where(Call.idempotency_key == key))


def _replay(call: Call, policy_id: int, response: Response) -> Call:
    if call.policy_id != policy_id:
        raise HTTPException(409, "idempotency key already used for another policy")
    response.status_code = 200
    return call


@router.post("", response_model=CallOut, status_code=201)
def create_call(body: CallIn, response: Response, session: Session = Depends(get_api_session)):
    if existing := _by_key(session, body.idempotency_key):
        return _replay(existing, body.policy_id, response)

    policy = session.get(Policy, body.policy_id)
    if policy is None:
        raise HTTPException(404, "policy not found")
    customer = policy.vehicle.customer
    if customer.do_not_call:
        raise HTTPException(409, "customer is on do-not-call")
    if not customer.consent:
        raise HTTPException(409, "customer has not consented")
    if policy.status != "active" or is_superseded(session, policy.id):
        raise HTTPException(409, "policy does not need renewal")

    call = Call(customer_id=customer.id, policy_id=policy.id, idempotency_key=body.idempotency_key)
    session.add(call)
    try:
        session.commit()
    except IntegrityError:
        # A concurrent request with the same key won the race.
        session.rollback()
        if existing := _by_key(session, body.idempotency_key):
            return _replay(existing, body.policy_id, response)
        raise
    session.refresh(call)
    return call


@router.get("", response_model=list[CallOut])
def list_calls(
    customer_id: int | None = None,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    session: Session = Depends(get_api_session),
):
    stmt = select(Call).order_by(Call.id.desc()).limit(limit).offset(offset)
    if customer_id is not None:
        stmt = stmt.where(Call.customer_id == customer_id)
    return list(session.scalars(stmt))


def _turns(session: Session, call_id: int) -> list[ConversationTurn]:
    stmt = select(ConversationTurn).where(ConversationTurn.call_id == call_id).order_by(ConversationTurn.seq)
    return list(session.scalars(stmt))


@router.get("/{call_id}", response_model=CallDetail)
def get_call(call_id: int, session: Session = Depends(get_api_session)):
    call = _get(session, call_id)
    return CallDetail(
        **CallOut.model_validate(call).model_dump(),
        turns=[TurnOut.model_validate(t) for t in _turns(session, call_id)],
    )


@router.patch("/{call_id}", response_model=CallOut)
def update_call(call_id: int, body: CallPatch, session: Session = Depends(get_api_session)):
    call = _get(session, call_id, lock=True)
    changes = body.model_dump(exclude_unset=True, exclude_none=True)
    if call.status in _FINISHED and changes.get("status", call.status) != call.status:
        raise HTTPException(409, "call already finished")
    for name, value in changes.items():
        setattr(call, name, value)
    session.commit()
    session.refresh(call)
    return call


@router.post("/{call_id}/turns", response_model=TurnOut, status_code=201)
def add_turn(call_id: int, body: TurnIn, response: Response, session: Session = Depends(get_api_session)):
    """Persist one utterance as it happens. Retrying the same turn is safe."""
    call = _get(session, call_id, lock=True)
    turn, created = add_turn_once(session, call, body.seq, body.speaker, body.text)
    session.commit()
    session.refresh(turn)
    if not created:
        response.status_code = 200
    return turn


@router.post("/{call_id}/process", response_model=OutcomeOut)
def process(
    call_id: int,
    force: bool = Query(False, description="Re-score a call that was already processed"),
    session: Session = Depends(get_api_session),
    settings: Settings = Depends(get_settings),
    llm: LLMClient | None = Depends(get_llm),
    embedder: Embedder | None = Depends(get_embedding_model),
):
    """Score a finished call: verdict, next action, follow-ups and memory. Safe to repeat."""
    try:
        return process_call(session, call_id, llm=llm, embedder=embedder, settings=settings, force=force)
    except LookupError:
        raise HTTPException(404, "call not found") from None
    except NotFinished as exc:
        raise HTTPException(409, str(exc)) from None
