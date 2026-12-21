"""Combine the deterministic rules with the LLM, and say how far each signal can be trusted.

Agreement raises confidence, disagreement lowers it, and an LLM claim nobody can find in the
transcript is thrown away. Low confidence ends in human review, never in a guess.
"""

import logging
from datetime import date

from app.services.postcall import rules
from app.services.postcall.llm import LLMClient, LLMError, extract_with_llm
from app.services.postcall.schema import Extraction, Merged, Source

log = logging.getLogger(__name__)
Turns = list[tuple[str, str]]

RULES_ONLY = 0.8  # narrow rules, but they quote the customer
AGREE = 0.95
LLM_CAP = 0.85  # an LLM claim the rules did not see is capped here
CONFLICT = 0.5  # below any sensible review threshold
_FLAGS = ("already_renewed", "wants_human", "price_objection", "callback_requested", "opt_out")


def _flag(name: str, rule: Extraction, llm: Extraction | None) -> tuple[bool, Source | None, bool]:
    """(value, source, conflict)"""
    r = getattr(rule, name)
    if llm is None:
        return r, (Source("rules", RULES_ONLY) if r else None), False
    ll = getattr(llm, name)
    if r and ll:
        return True, Source("rules+llm", AGREE), False
    if ll:
        return True, Source("llm", min(llm.confidence, LLM_CAP)), False
    if r:
        return True, Source("conflict", CONFLICT), True
    return False, None, False


def _interest(rule: Extraction, llm: Extraction | None) -> tuple[str, Source | None, bool]:
    r, ll = rule.interest, llm.interest if llm else "unclear"
    if llm is None:
        return r, (Source("rules", RULES_ONLY) if r != "unclear" else None), False
    if r == ll and r != "unclear":
        return r, Source("rules+llm", AGREE), False
    if r != "unclear" and ll != "unclear":
        return "unclear", Source("conflict", CONFLICT), True
    if ll != "unclear":
        return ll, Source("llm", min(llm.confidence, LLM_CAP)), False
    if r != "unclear":
        return r, Source("rules", RULES_ONLY), False
    return "unclear", None, False


def merge(rule: Extraction, llm: Extraction | None, ungrounded: list[str], llm_error: str | None) -> Merged:
    values: dict = {}
    provenance: dict[str, Source] = {}
    conflicts: list[str] = []
    for name in _FLAGS:
        value, source, conflict = _flag(name, rule, llm)
        values[name] = value
        if source:
            provenance[name] = source
        if conflict:
            conflicts.append(name)
    values["interest"], source, conflict = _interest(rule, llm)
    if source:
        provenance["interest"] = source
    if conflict:
        conflicts.append("interest")

    timing = {}
    for part in ("callback_day", "callback_time", "callback_daypart"):
        a, b = getattr(rule, part), getattr(llm, part) if llm else None
        if a and b and a != b:
            conflicts.append(part)
            timing[part] = None
        else:
            timing[part] = a or b

    evidence = {**(llm.evidence if llm else {}), **rule.evidence}
    extraction = Extraction(
        **values,
        **timing,
        concerns=llm.concerns if llm else [],
        summary=llm.summary if llm else "",
        confidence=llm.confidence if llm else 0.0,
        evidence=evidence,
    )
    return Merged(extraction, provenance, conflicts, ungrounded, llm is not None, llm_error)


def analyse(turns: Turns, client: LLMClient | None, call_date: date) -> Merged:
    rule = rules.extract(turns)
    if client is None:
        return merge(rule, None, [], None)
    try:
        llm, ungrounded = extract_with_llm(client, turns, call_date)
    except LLMError as exc:
        log.warning("LLM analysis failed (%s); using rules only", exc)
        return merge(rule, None, [], str(exc))
    return merge(rule, llm, ungrounded, None)
