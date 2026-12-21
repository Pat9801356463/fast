"""Types shared by the post-call pipeline."""

import re
from dataclasses import dataclass, field
from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

SIGNALS = ("interest", "already_renewed", "wants_human", "price_objection", "callback_requested", "opt_out")
_RELATIVE_DAYS = {"today", "tomorrow", "day_after_tomorrow"}
_CLOCK = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def _blank_to_none(value):
    return None if isinstance(value, str) and value.strip().lower() in {"", "null", "none", "n/a"} else value


class Extraction(BaseModel):
    """What the customer said, as flags. The LLM fills this in; so do the deterministic rules.

    Every true flag must carry `evidence`: a quote from a customer turn. Flags without a
    verifiable quote are dropped, so a model cannot assert something the customer never said.
    """

    model_config = ConfigDict(extra="ignore")

    interest: Literal["yes", "no", "unclear"] = "unclear"
    already_renewed: bool = False
    wants_human: bool = False
    price_objection: bool = False
    callback_requested: bool = False
    callback_day: str | None = None  # today | tomorrow | day_after_tomorrow | YYYY-MM-DD
    callback_time: str | None = None  # HH:MM, 24 hour
    callback_daypart: Literal["morning", "afternoon", "evening"] | None = None
    opt_out: bool = False
    concerns: list[str] = Field(default_factory=list, max_length=5)
    summary: str = Field("", max_length=600)
    confidence: float = Field(0.0, ge=0, le=1)
    evidence: dict[str, str] = Field(default_factory=dict)

    @field_validator("callback_day", "callback_time", "callback_daypart", "interest", mode="before")
    @classmethod
    def _nulls(cls, value):
        return _blank_to_none(value)

    @field_validator("callback_day")
    @classmethod
    def _day(cls, value):
        if value is not None and value not in _RELATIVE_DAYS:
            date.fromisoformat(value)
        return value

    @field_validator("callback_time")
    @classmethod
    def _time(cls, value):
        if value is not None and not _CLOCK.match(value):
            raise ValueError("callback_time must be HH:MM")
        return value

    @field_validator("concerns")
    @classmethod
    def _short(cls, value):
        return [c[:80] for c in value]


@dataclass(frozen=True)
class Source:
    """Where a signal came from and how far to trust it."""

    origin: str  # rules | llm | rules+llm | conflict
    confidence: float


@dataclass
class Merged:
    extraction: Extraction
    provenance: dict[str, Source] = field(default_factory=dict)
    conflicts: list[str] = field(default_factory=list)
    ungrounded: list[str] = field(default_factory=list)  # LLM claims dropped for lack of a quote
    llm_used: bool = False
    llm_error: str | None = None

    def origin(self, name: str) -> str:
        return self.provenance[name].origin if name in self.provenance else ""

    def confidence(self, name: str, default: float = 0.0) -> float:
        return self.provenance[name].confidence if name in self.provenance else default


@dataclass(frozen=True)
class Decision:
    intent: str
    verdict: str
    next_action: str
    confidence: float
    reason: str  # short codes only, never customer words
