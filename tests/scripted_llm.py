"""A stand-in for the analysis LLM: returns the replies it was given, in order."""

import json


class ScriptedLLM:
    name = "scripted"

    def __init__(self, *replies):
        self.replies = list(replies)
        self.prompts: list[tuple[str, str]] = []

    def complete(self, system: str, user: str) -> str:
        self.prompts.append((system, user))
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, str) else json.dumps(reply)


def llm_json(**overrides) -> dict:
    """A well-formed model reply that says nothing happened."""
    base = {
        "interest": "unclear", "already_renewed": False, "wants_human": False, "price_objection": False,
        "callback_requested": False, "callback_day": None, "callback_time": None, "callback_daypart": None,
        "opt_out": False, "concerns": [], "summary": "Customer was unsure.", "confidence": 0.9, "evidence": {},
    }  # fmt: skip
    return {**base, **overrides}
