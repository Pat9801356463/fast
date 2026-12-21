import asyncio
from datetime import datetime

import httpx
import pytest
from livekit.agents import AgentSession, ChatMessage
from sqlalchemy import select

from agent import script
from agent.backend import Backend
from agent.config import AgentSettings
from agent.controller import SilenceMonitor
from agent.session import build_call
from app.clock import IST
from app.config import Settings, get_settings
from app.main import app
from app.models import Call, Callback, ConversationTurn, FollowUp
from app.services import agent_tools
from tests.fake_llm import FakeLLM

NOON = datetime(2026, 12, 17, 12, 0, tzinfo=IST)


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    monkeypatch.setattr(agent_tools, "now_ist", lambda: NOON)
    settings = Settings(service_token="test-token", agent_token="agent-token", dial_allowlist="6000000001")
    app.dependency_overrides[get_settings] = lambda: settings
    yield
    app.dependency_overrides.clear()


@pytest.fixture
def call(session, make_policy):
    policy = make_policy()
    row = Call(customer_id=policy.vehicle.customer_id, policy_id=policy.id, idempotency_key="agent-test-1")
    session.add(row)
    session.commit()
    return row


def backend():
    return Backend("http://test", "agent-token", transport=httpx.ASGITransport(app=app))


def run_call(call_id, scenario):
    """Run a scenario against the real agent, tools and API, with a scripted LLM."""

    async def main():
        api = backend()
        context = await api.context(call_id)
        hung_up = []

        async def hang_up():
            hung_up.append(True)

        fake = FakeLLM()
        async with AgentSession(llm=fake) as live:
            settings = AgentSettings(hangup_delay_seconds=0)
            agent, controller, _ = build_call(live, api, context, settings, hang_up)
            await live.start(agent=agent)
            await live.say(script.greeting(context, "Test Agency"))

            async def user(text):
                message = ChatMessage(role="user", content=[text])
                if not await agent.handle_caller_text(message):
                    await live.run(user_input=text)
                if controller.closing:
                    await asyncio.wait_for(controller.ended.wait(), 5)

            await scenario(user, fake)
            await controller.finalize()
        await api.aclose()
        return hung_up

    return asyncio.run(main())


def fresh(session, model, row_id):
    session.expire_all()
    return session.get(model, row_id)


def test_link_needs_an_explicit_yes(session, call):
    outputs = []

    async def scenario(user, llm):
        llm.calls("send_renewal_link")
        llm.says("क्या मैं आपको renewal link भेज दूँ?")
        await user("haan main bol raha hoon")  # confirms identity, not the link
        outputs.extend(llm.tool_outputs)
        llm.calls("send_renewal_link")
        llm.says("Request note कर ली है।")
        await user("haan bhej do")
        outputs.extend(llm.tool_outputs)

    run_call(call.id, scenario)
    assert "wait for a yes" in outputs[0]
    assert "team will send" in outputs[-1]
    assert session.scalar(select(FollowUp.kind)) == "renewal_link"
    turns = session.scalars(select(ConversationTurn).order_by(ConversationTurn.seq)).all()
    assert [t.speaker for t in turns] == ["agent", "customer", "agent", "customer", "agent"]
    assert [t.seq for t in turns] == [0, 1, 2, 3, 4]
    assert fresh(session, Call, call.id).status == "completed"


def test_price_objection_blocks_the_link(session, call):
    async def scenario(user, llm):
        llm.calls("record_price_objection")
        llm.says("मैं team member से बात करवा सकती हूँ। Renewal link भी भेज सकती हूँ।")
        await user("yeh bahut costly lag raha hai")
        llm.calls("send_renewal_link")
        llm.says("ठीक है।")
        await user("ok")

    run_call(call.id, scenario)
    assert session.scalars(select(FollowUp.kind)).all() == ["escalation"]


def test_spoken_opt_out_is_enforced_without_the_llm(session, call):
    async def scenario(user, llm):
        await user("mujhe call mat karo")
        assert llm.steps == [] and llm.tool_outputs == []

    assert run_call(call.id, scenario) == [True]
    row = fresh(session, Call, call.id)
    assert (row.status, row.ended_reason) == ("completed", "opt_out")
    assert session.get(agent_tools.Customer, row.customer_id).do_not_call
    last = session.scalars(select(ConversationTurn.text).order_by(ConversationTurn.seq.desc())).first()
    assert last == script.CLOSINGS["opt_out"]


@pytest.mark.parametrize(
    "tool,args,reason",
    [
        ("request_human_agent", {"reason": "asked"}, "human_requested"),
        ("mark_do_not_call", {}, "opt_out"),
        ("end_call", {"outcome": "wrong_person"}, "wrong_person"),
    ],
)
def test_terminal_tools_say_goodbye_then_hang_up(session, call, tool, args, reason):
    async def scenario(user, llm):
        llm.calls(tool, **args)
        await user("theek hai")

    assert run_call(call.id, scenario) == [True]
    assert fresh(session, Call, call.id).ended_reason == reason


def test_voicemail(session, call):
    async def scenario(user, llm):
        await user("Please leave a message after the tone")

    run_call(call.id, scenario)
    assert fresh(session, Call, call.id).status == "voicemail"


def test_callback_resolves_days_in_code_and_reschedules(session, call):
    async def scenario(user, llm):
        for clock in ("15:00", "17:30"):
            llm.calls("schedule_callback", day="tomorrow", time=clock)
            llm.says("Done.")
            await user("kal karna")
        llm.calls("schedule_callback", day="tomorrow", time="23:00")
        llm.says("Sorry.")
        await user("raat ko 11 baje")

    run_call(call.id, scenario)
    session.expire_all()
    rows = session.scalars(select(Callback)).all()
    assert [r.scheduled_at.astimezone(IST).isoformat(timespec="minutes") for r in rows] == ["2026-12-18T17:30+05:30"]


def _claim(client, call_id):
    return client.post(f"/agent/calls/{call_id}/claim", headers={"Authorization": "Bearer agent-token"})


def test_claim_happens_once(client, session, call):
    assert _claim(client, call.id).status_code == 200
    assert "already dialing" in _claim(client, call.id).json()["detail"]


def test_dialing_gates(client, session, call, monkeypatch):
    customer = session.get(agent_tools.Customer, call.customer_id)
    customer.is_synthetic = True
    session.commit()
    monkeypatch.setattr(agent_tools, "now_ist", lambda: NOON.replace(hour=22))
    detail = _claim(client, call.id).json()["detail"]
    assert "synthetic" in detail and "calling hours" in detail

    customer.is_synthetic, customer.phone = False, "+916000099999"
    session.commit()
    monkeypatch.setattr(agent_tools, "now_ist", lambda: NOON)
    assert _claim(client, call.id).json()["detail"] == "number is not in DIAL_ALLOWLIST"
    assert fresh(session, Call, call.id).status == "queued"


def test_tokens_are_scoped(client, call):
    agent_header = {"Authorization": "Bearer agent-token"}
    assert client.get("/customers", headers=agent_header).status_code == 401
    assert client.get(f"/agent/calls/{call.id}/context").status_code == 401  # service token


def test_silence_nudges_once_then_hangs_up():
    now = [0.0]
    monitor = SilenceMonitor(8, clock=lambda: now[0])

    def after(seconds):
        now[0] += seconds
        return monitor.poll()

    assert [after(5), after(4), after(9)] == [None, "nudge", "hangup"]
    monitor.heard_caller()
    monitor.busy(True)
    assert after(60) is None
