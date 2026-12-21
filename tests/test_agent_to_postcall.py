"""The real Phase 2 agent runs a call against the real API, then Phase 3 scores what it left behind."""

from sqlalchemy import select

from app.models import Callback, ConversationMemory, ConversationTurn, Customer, FollowUp
from app.services.postcall.embedder import HashingEmbedder
from app.services.postcall.pipeline import process_call
from tests import test_agent
from tests.postcall_helpers import SETTINGS

# The agent's fixtures (a call in the database, a pinned clock, a dispatch-ready config), re-exported by name.
call = test_agent.call
configured = test_agent.configured
NOON, fresh, run_call = test_agent.NOON, test_agent.fresh, test_agent.run_call


def score(session, call):
    session.expire_all()
    return process_call(session, call.id, llm=None, embedder=HashingEmbedder(), settings=SETTINGS, now=NOON)


def test_price_complaint_with_a_booked_callback(session, call):
    async def scenario(user, llm):
        llm.calls("record_price_objection")
        llm.says("मैं team member से बात करवा सकती हूँ।")
        await user("yeh bahut costly lag raha hai, mehenga hai")
        llm.calls("schedule_callback", day="tomorrow", time="15:00")
        llm.says("ठीक है, कल तीन बजे।")
        await user("kal 3 baje call karna")

    run_call(call.id, scenario)
    out = score(session, call)

    assert (out.verdict, out.next_action) == ("price_concern", "agent_followup")
    assert session.scalars(select(Callback.status).where(Callback.source_call_id == call.id)).all() == ["pending"]
    assert session.scalars(select(FollowUp.kind)).all() == ["escalation"]  # the agent's own; none added twice
    memory = session.scalar(select(ConversationMemory).where(ConversationMemory.call_id == call.id))
    assert "price concern" in memory.summary and len(memory.embedding) == 384
    speakers = session.scalars(select(ConversationTurn.speaker).where(ConversationTurn.call_id == call.id)).all()
    assert "agent" in speakers and speakers.count("customer") == 2


def test_a_confirmed_link_is_carried_through(session, call):
    async def scenario(user, llm):
        llm.says("क्या मैं आपको renewal link भेज दूँ?")
        await user("haan renew karna hai")
        llm.calls("send_renewal_link")
        llm.says("Request note कर ली है।")
        await user("haan bhej do")

    run_call(call.id, scenario)
    out = score(session, call)
    assert (out.verdict, out.next_action, out.actions) == ("interested", "send_renewal_link", ["link_left_for_staff"])


def test_a_spoken_opt_out_ends_as_do_not_call(session, call):
    async def scenario(user, llm):
        await user("mujhe call mat karo")

    run_call(call.id, scenario)
    out = score(session, call)
    assert (out.verdict, out.next_action) == ("do_not_call", "suppress")
    assert session.get(Customer, fresh(session, type(call), call.id).customer_id).do_not_call


def test_a_voicemail_is_unreachable_and_leaves_no_memory(session, call):
    async def scenario(user, llm):
        await user("the number you are calling is not reachable please leave a message")

    run_call(call.id, scenario)
    out = score(session, call)
    assert (out.verdict, out.next_action) == ("unreachable", "retry_if_permitted")
    assert session.scalar(select(ConversationMemory.id)) is None
