"""Score one finished call: analyse the transcript, decide, act, remember. Idempotent."""

import logging
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.models import Call, Callback, ConversationTurn, Customer, FollowUp
from app.services.agent_tools import FINISHED, IST, PRICE_CONCERN_REASON, now_ist
from app.services.postcall import memory, rules
from app.services.postcall.analyse import analyse
from app.services.postcall.embedder import Embedder
from app.services.postcall.engine import Facts, decide
from app.services.postcall.executor import AUTO, execute
from app.services.postcall.llm import LLMClient
from app.services.postcall.schema import Decision, Merged

log = logging.getLogger(__name__)


class NotFinished(Exception):
    """The call is still queued or in progress, so there is nothing to score yet."""


@dataclass
class Outcome:
    call_id: int
    intent: str
    verdict: str
    next_action: str
    confidence: float
    reason: str
    actions: list[str] = field(default_factory=list)
    already_processed: bool = False


def _outcome(call: Call, actions: list[str] | None = None, already: bool = False) -> Outcome:
    return Outcome(
        call.id,
        call.intent or "",
        call.verdict or "",
        call.next_action or "",
        call.confidence or 0.0,
        call.verdict_reason or "",
        actions or [],
        already,
    )


def gather_facts(session: Session, call: Call, customer_turns: int, suspicious: bool = False) -> Facts:
    customer = session.get(Customer, call.customer_id)
    follow_ups = {f.kind: f for f in session.scalars(select(FollowUp).where(FollowUp.call_id == call.id))}
    escalation = follow_ups.get("escalation")
    callback = session.scalar(
        select(Callback.id).where(Callback.source_call_id == call.id, Callback.status == "pending")
    )
    return Facts(
        status=call.status,
        ended_reason=call.ended_reason,
        customer_turns=customer_turns,
        do_not_call=customer.do_not_call,
        callback_by_tool=callback is not None,
        # A price escalation, or one this pipeline wrote itself, is not the customer asking for a person.
        human_by_tool=escalation is not None
        and escalation.reason != PRICE_CONCERN_REASON
        and not escalation.reason.startswith(AUTO),
        link_confirmed="renewal_link" in follow_ups,
        price_flag=call.price_objection,
        suspicious=suspicious,
    )


_PHRASES = (
    ("already_renewed", "Customer says the policy is already renewed."),
    ("price_objection", "Customer raised a price concern."),
    ("wants_human", "Customer asked to speak to a person."),
    ("opt_out", "Customer asked not to be called again."),
)


def template_summary(merged: Merged | None, price_flag: bool) -> str:
    """Used when no LLM summary exists. Built from codes only: no names, no customer words."""
    ex = merged.extraction if merged else None
    parts = [
        text for name, text in _PHRASES if (ex and getattr(ex, name)) or (name == "price_objection" and price_flag)
    ]
    if ex and ex.callback_requested:
        when = " ".join(x for x in (ex.callback_day, ex.callback_time or ex.callback_daypart) if x)
        parts.append(f"Customer asked to be called later{f' ({when})' if when else ''}.")
    if ex and ex.interest == "yes":
        parts.append("Customer showed interest in renewing.")
    elif ex and ex.interest == "no":
        parts.append("Customer declined to renew.")
    return " ".join(parts) or "Call completed without a clear outcome."


def _entities(merged: Merged | None, decision: Decision, llm: LLMClient | None) -> dict:
    ex = merged.extraction if merged else None
    return {
        "extractor": "llm+rules" if merged and merged.llm_used else "rules",
        "llm_model": llm.name if merged and merged.llm_used and llm else None,
        "llm_error": merged.llm_error if merged else None,
        "signals": ex.model_dump(exclude={"summary", "evidence", "concerns", "confidence"}) if ex else {},
        "evidence": ex.evidence if ex else {},
        "concerns": ex.concerns if ex else [],
        "provenance": {
            k: {"origin": v.origin, "confidence": v.confidence}
            for k, v in (merged.provenance if merged else {}).items()
        },
        "conflicts": merged.conflicts if merged else [],
        "ungrounded": merged.ungrounded if merged else [],
        "verdict": decision.verdict,
        "next_action": decision.next_action,
        "confidence": decision.confidence,
    }


def process_call(
    session: Session,
    call_id: int,
    *,
    llm: LLMClient | None,
    embedder: Embedder | None,
    settings: Settings,
    force: bool = False,
    now: datetime | None = None,
) -> Outcome:
    """Score a finished call. Calling it again is a no-op unless force is set, and even then it
    creates no duplicate rows. Force re-scores but never deletes follow-ups from an earlier run."""
    now = now or now_ist()
    session.info["actor"] = "postcall"
    call = session.get(Call, call_id)
    if call is None:
        raise LookupError(f"call {call_id} not found")
    if call.status not in FINISHED:
        raise NotFinished(f"call {call_id} is {call.status}")
    if call.processed_at and not force:
        return _outcome(call, already=True)

    # Analyse before taking the row lock: an LLM call can take seconds and nothing else needs to wait.
    turns = [
        (t.speaker, t.text)
        for t in session.scalars(
            select(ConversationTurn).where(ConversationTurn.call_id == call_id).order_by(ConversationTurn.seq)
        )
    ]
    customer_turns = sum(1 for speaker, _ in turns if speaker == "customer")
    call_date = (call.ended_at or call.started_at or now).astimezone(IST).date()
    merged = analyse(turns, llm, call_date) if customer_turns and call.status == "completed" else None

    call = session.get(Call, call_id, with_for_update=True, populate_existing=True)
    if call.processed_at and not force:
        session.rollback()  # another worker finished first
        return _outcome(session.get(Call, call_id), already=True)

    suspicious = any(rules.looks_like_injection(text) for speaker, text in turns if speaker == "customer")
    facts = gather_facts(session, call, customer_turns, suspicious)
    decision = decide(facts, merged, settings.min_verdict_confidence)
    actions = execute(session, call, decision, merged, settings, now)

    if customer_turns and call.status == "completed":
        summary = (
            merged.extraction.summary
            if merged and merged.extraction.summary
            else template_summary(merged, call.price_objection)
        )
        summary = f"{summary} Outcome: {decision.verdict} ({decision.next_action})."
        memory.upsert_memory(session, call, summary, _entities(merged, decision, llm), embedder)

    call.intent, call.verdict, call.next_action = decision.intent, decision.verdict, decision.next_action
    call.confidence, call.verdict_reason, call.processed_at = decision.confidence, decision.reason, now
    session.commit()
    log.info(
        "call %s scored: %s -> %s (%.2f) %s",
        call.id,
        decision.verdict,
        decision.next_action,
        decision.confidence,
        actions,
    )
    return _outcome(call, actions)
