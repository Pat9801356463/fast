"""Endpoints for the voice worker. They accept AGENT_TOKEN only, which cannot grant consent."""

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import Field
from sqlalchemy.orm import Session

from app.auth import get_agent_session, require_agent_token
from app.config import Settings, get_settings
from app.models import Call
from app.schemas import CallStatus, In, TurnIn
from app.services import agent_tools as tools

router = APIRouter(prefix="/agent/calls/{call_id}", tags=["agent"], dependencies=[Depends(require_agent_token)])


class CallbackArgs(In):
    day: str = Field(max_length=32)
    time: str = Field(max_length=8)


class HumanArgs(In):
    reason: str = Field("requested by customer", max_length=500)


class StatusIn(In):
    status: CallStatus
    ended_reason: str | None = Field(None, max_length=100)


def locked_call(call_id: int, session: Session = Depends(get_agent_session)) -> Call:
    call = session.get(Call, call_id, with_for_update=True)
    if call is None:
        raise HTTPException(404, "call not found")
    return call


def live_call(call: Call = Depends(locked_call)) -> Call:
    if call.status in tools.FINISHED:
        raise HTTPException(409, "call already finished")
    return call


@router.get("/context")
def get_context(
    call: Call = Depends(locked_call),
    session: Session = Depends(get_agent_session),
    settings: Settings = Depends(get_settings),
):
    return tools.context(session, call) | {"gate_failures": tools.gate_failures(session, call, settings)}


@router.post("/claim")
def claim(
    call: Call = Depends(locked_call),
    session: Session = Depends(get_agent_session),
    settings: Settings = Depends(get_settings),
):
    """Atomically move queued to dialing. A call can be claimed only once."""
    if failures := tools.gate_failures(session, call, settings):
        raise HTTPException(409, "; ".join(failures))
    call.status = "dialing"
    result = tools.context(session, call)
    session.commit()
    return result


@router.post("/turns")
def add_turn(
    body: TurnIn,
    response: Response,
    call: Call = Depends(locked_call),
    session: Session = Depends(get_agent_session),
):
    _, created = tools.add_turn(session, call, body.seq, body.speaker, body.text)
    session.commit()
    response.status_code = 201 if created else 200
    return {"seq": body.seq}


@router.post("/status")
def set_status(body: StatusIn, call: Call = Depends(locked_call), session: Session = Depends(get_agent_session)):
    """A finished call stays finished, so late or repeated reports are harmless."""
    if call.status not in tools.FINISHED:
        call.status = body.status
        call.ended_reason = body.ended_reason
        if body.status == "in_progress":
            call.started_at = call.started_at or tools.now_ist()
        if body.status in tools.FINISHED:
            call.ended_at = tools.now_ist()
        session.commit()
    return {"status": call.status}


def _done(session: Session, result: dict) -> dict:
    session.commit()
    return result


@router.post("/tools/get_customer_policy")
def get_customer_policy(call: Call = Depends(live_call), session: Session = Depends(get_agent_session)):
    return tools.get_customer_policy(session, call)


@router.post("/tools/get_previous_context")
def get_previous_context(call: Call = Depends(live_call), session: Session = Depends(get_agent_session)):
    return tools.get_previous_context(session, call)


@router.post("/tools/schedule_callback")
def schedule_callback(
    body: CallbackArgs, call: Call = Depends(live_call), session: Session = Depends(get_agent_session)
):
    return _done(session, tools.schedule_callback(session, call, body.day, body.time))


@router.post("/tools/request_human_agent")
def request_human_agent(
    body: HumanArgs, call: Call = Depends(live_call), session: Session = Depends(get_agent_session)
):
    return _done(session, tools.request_human_agent(session, call, body.reason))


@router.post("/tools/record_price_objection")
def record_price_objection(call: Call = Depends(live_call), session: Session = Depends(get_agent_session)):
    return _done(session, tools.record_price_objection(session, call))


@router.post("/tools/mark_do_not_call")
def mark_do_not_call(call: Call = Depends(live_call), session: Session = Depends(get_agent_session)):
    return _done(session, tools.mark_do_not_call(session, call))


@router.post("/tools/send_renewal_link")
def send_renewal_link(
    call: Call = Depends(live_call),
    session: Session = Depends(get_agent_session),
    settings: Settings = Depends(get_settings),
):
    return _done(session, tools.send_renewal_link(session, call, settings))
