from app.config import Settings
from app.models import Call
from scripts import replay

SETTINGS = Settings(service_token="test-token", embedder="hashing", dial_allowlist="")

OPEN = (
    "Namaste, main ABC Insurance Agency ki taraf se AI assistant bol raha hoon. Kya meri baat Rahul ji se ho rahi hai?"
)
PURPOSE = "Aapki gaadi ki insurance policy 20 January ko expire ho rahi hai. Kya aap ise renew karna chahenge?"
LINK = "Kya main aapko renewal ka link bhej doon?"


def finished_call(session, events, *, status="completed", ended_reason="done", index=1, settings=SETTINGS) -> Call:
    """A call built the way a live one is: turns through add_turn, tools through the agent's functions."""
    case = {"id": f"t{index}", "events": events}
    call = replay._make_call(session, index, case)
    with replay.fixed_clock(replay.NOON):
        forced = replay._drive(session, call, case, settings)
        call = session.get(Call, call.id)
        call.status = call.status if call.status == "voicemail" else status
        call.ended_reason = forced or ended_reason
        call.ended_at = replay.NOON
        session.commit()
    return call


def talk(*customer_lines, tools=()):
    """Agent opens and asks, then the customer says each line; tools run at the end."""
    events = [["agent", OPEN], ["customer", "haan boliye"], ["agent", PURPOSE]]
    events += [["customer", line] for line in customer_lines]
    return events + [list(t) for t in tools]


def another_call(session, first: Call, events, *, index: int, status="completed", ended_reason="done") -> Call:
    """A later call for the same customer and policy."""
    case = {"id": f"t{index}", "events": events}
    call = Call(
        customer_id=first.customer_id, policy_id=first.policy_id, idempotency_key=f"more-{index}",
        status="in_progress", started_at=replay.NOON,
    )  # fmt: skip
    session.add(call)
    session.commit()
    with replay.fixed_clock(replay.NOON):
        forced = replay._drive(session, call, case, SETTINGS)
        call = session.get(Call, call.id)
        call.status, call.ended_reason, call.ended_at = status, forced or ended_reason, replay.NOON
        session.commit()
    return call
