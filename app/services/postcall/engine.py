"""The decision engine: facts and signals in, one verdict and one next action out.

Pure and deterministic. The LLM never reaches this far: it only helps fill in the signals, and a
signal that is low-confidence, contested or unverifiable ends in "manual_review", not in an action.
"""

from dataclasses import dataclass

from app.services.postcall.schema import Decision, Extraction, Merged

DB_STATE = 1.0  # facts the backend itself recorded: do-not-call, a saved callback
AGENT_TOOL = 0.9  # the voice agent decided to call a tool; the backend validated its arguments
# These never wait for review: suppressing a number and retrying an unanswered call are always safe.
_NEVER_DOWNGRADED = {"suppress", "retry_if_permitted"}


@dataclass(frozen=True)
class Facts:
    """What the database says happened on this call."""

    status: str
    ended_reason: str | None
    customer_turns: int
    do_not_call: bool
    callback_by_tool: bool
    human_by_tool: bool
    link_confirmed: bool
    price_flag: bool
    suspicious: bool = False  # a customer turn tried to instruct the system


def _decision(intent, verdict, action, confidence, reason) -> Decision:
    return Decision(intent, verdict, action, round(confidence, 2), reason)


def decide(facts: Facts, merged: Merged | None, min_confidence: float = 0.7) -> Decision:
    ex = merged.extraction if merged else Extraction()
    m = merged or Merged(ex)

    if facts.do_not_call:
        return _decision("stop_calls", "do_not_call", "suppress", DB_STATE, "customer_do_not_call")
    if facts.status in ("no_answer", "failed"):
        return _decision("no_contact", "unreachable", "retry_if_permitted", DB_STATE, f"call_{facts.status}")
    if facts.status == "voicemail":
        return _decision("no_contact", "unreachable", "retry_if_permitted", DB_STATE, "voicemail")
    if facts.ended_reason == "wrong_person":
        return _decision("unclear", "wrong_person", "manual_review", DB_STATE, "wrong_person_answered")
    if facts.customer_turns == 0:
        return _decision("no_contact", "unreachable", "retry_if_permitted", DB_STATE, "customer_never_spoke")

    if facts.suspicious:
        return _decision("unclear", "unknown", "manual_review", 0.0, "possible_prompt_injection")

    d = _from_signals(facts, ex, m)
    if d.confidence < min_confidence and d.next_action not in _NEVER_DOWNGRADED | {"manual_review"}:
        return _decision(d.intent, d.verdict, "manual_review", d.confidence, f"{d.reason}:low_confidence")
    return d


def _from_signals(f: Facts, ex: Extraction, m: Merged) -> Decision:
    # Order matters: the most consequential and least reversible signals come first.
    if ex.opt_out:
        if "rules" in m.origin("opt_out"):
            return _decision("stop_calls", "do_not_call", "suppress", m.confidence("opt_out"), "opt_out_phrase")
        # Do-not-call cannot be undone through the API, so a claim only an LLM made is never acted on.
        return _decision("stop_calls", "unknown", "manual_review", m.confidence("opt_out"), "possible_opt_out")
    if ex.already_renewed:
        return _decision(
            "already_renewed", "renewal_claimed", "verify_renewal", m.confidence("already_renewed"), "renewal_claimed"
        )
    if f.human_by_tool or ex.wants_human:
        conf = AGENT_TOOL if f.human_by_tool else m.confidence("wants_human")
        return _decision("human", "human_required", "assign_agent", conf, "wants_person")
    # A complaint the customer later settled by asking for the link is no longer open: add_turn clears
    # the price flag at that point, and the transcript signal must agree with it.
    if f.price_flag or (ex.price_objection and not f.link_confirmed):
        conf = AGENT_TOOL if f.price_flag else m.confidence("price_objection")
        # Interested but unhappy with the price: the intent is still to renew; a person handles the price.
        intent = "renew" if ex.interest == "yes" else "negotiate"
        return _decision(intent, "price_concern", "agent_followup", conf, "price_objection")
    if f.callback_by_tool or ex.callback_requested:
        conf = DB_STATE if f.callback_by_tool else m.confidence("callback_requested")
        return _decision("defer", "callback_requested", "schedule_callback", conf, "callback_asked")
    if ex.interest == "yes":
        conf = m.confidence("interest")
        if f.link_confirmed:
            return _decision("renew", "interested", "send_renewal_link", conf, "interested_link_confirmed")
        # A link goes out only after an explicit yes to the link itself, so interest alone is a human's job.
        return _decision("renew", "interested", "agent_followup", conf, "interested_link_not_confirmed")
    if ex.interest == "no":
        return _decision("decline", "not_interested", "close_campaign", m.confidence("interest"), "declined")
    if m.conflicts:
        return _decision("unclear", "unknown", "manual_review", 0.0, "signals_conflict")
    return _decision("unclear", "unknown", "manual_review", 0.0, "no_clear_signal")
