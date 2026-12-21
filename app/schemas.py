from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from app.phone import normalize_phone


def _phone(value: str) -> str:
    normalized = normalize_phone(value)
    if normalized is None:
        raise ValueError("not a valid phone number")
    return normalized


def _registration(value: str) -> str:
    cleaned = "".join(ch for ch in value.upper() if ch not in " -")
    if not (5 <= len(cleaned) <= 16 and cleaned.isascii() and cleaned.isalnum()):
        raise ValueError("not a valid registration number")
    return cleaned


Phone = Annotated[str, AfterValidator(_phone)]
Registration = Annotated[str, AfterValidator(_registration)]
PolicyType = Literal["comprehensive", "third_party", "own_damage"]
PolicyStatus = Literal["active", "renewed", "expired", "cancelled"]
CallStatus = Literal["queued", "dialing", "in_progress", "completed", "failed", "no_answer", "voicemail"]


class In(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class CustomerIn(In):
    name: str = Field(min_length=1, max_length=200)
    phone: Phone
    preferred_language: str = Field("hinglish", max_length=16)
    consent: bool = False
    do_not_call: bool = False


class CustomerPatch(In):
    preferred_language: str | None = Field(None, max_length=16)
    consent: bool | None = None
    do_not_call: bool | None = None


class CustomerOut(Out):
    id: int
    name: str
    phone: str
    preferred_language: str
    consent: bool
    do_not_call: bool
    is_synthetic: bool


class VehicleIn(In):
    registration_number: Registration
    make: str | None = Field(None, max_length=64)
    model: str | None = Field(None, max_length=64)
    year: int | None = Field(None, ge=1950, le=2100)


class VehicleOut(Out):
    id: int
    customer_id: int
    registration_number: str
    make: str | None
    model: str | None
    year: int | None


class PolicyFields(In):
    insurer: str = Field(min_length=1, max_length=100)
    policy_number: str = Field(min_length=1, max_length=64)
    policy_type: PolicyType
    premium: Decimal | None = Field(None, ge=0, max_digits=12, decimal_places=2)
    start_date: date | None = None
    expiry_date: date
    status: PolicyStatus = "active"

    @model_validator(mode="after")
    def _dates_in_order(self):
        if self.start_date and self.start_date > self.expiry_date:
            raise ValueError("start_date is after expiry_date")
        return self


class PolicyIn(PolicyFields):
    vehicle_id: int


class PolicyPatch(In):
    status: PolicyStatus


class PolicyOut(Out):
    id: int
    vehicle_id: int
    insurer: str
    policy_number: str
    policy_type: str
    premium: Decimal | None
    start_date: date | None
    expiry_date: date
    status: str


class ExpiringPolicy(BaseModel):
    days_to_expiry: int
    policy: PolicyOut
    vehicle: VehicleOut
    customer: CustomerOut


class CallIn(In):
    policy_id: int
    idempotency_key: str = Field(min_length=8, max_length=128)


class CallPatch(In):
    status: CallStatus | None = None
    provider_call_id: str | None = Field(None, max_length=128)
    started_at: AwareDatetime | None = None
    ended_at: AwareDatetime | None = None
    ended_reason: str | None = Field(None, max_length=100)


class TurnIn(In):
    seq: int = Field(ge=0)
    speaker: Literal["agent", "customer", "system"]
    text: str = Field(min_length=1, max_length=4000)


class TurnOut(Out):
    seq: int
    speaker: str
    text: str
    created_at: datetime


class CallOut(Out):
    id: int
    customer_id: int
    policy_id: int
    idempotency_key: str
    status: str
    provider_call_id: str | None
    started_at: datetime | None
    ended_at: datetime | None
    ended_reason: str | None
    intent: str | None
    verdict: str | None
    confidence: float | None
    next_action: str | None
    verdict_reason: str | None
    processed_at: datetime | None
    created_at: datetime


class CallDetail(CallOut):
    turns: list[TurnOut]


class OutcomeOut(BaseModel):
    """What the post-call pipeline decided about one call, and what it did about it."""

    call_id: int
    intent: str
    verdict: str
    next_action: str
    confidence: float
    reason: str
    actions: list[str]
    already_processed: bool


class MemoryOut(Out):
    id: int
    call_id: int
    summary: str
    created_at: datetime


class MemoryHit(MemoryOut):
    distance: float


class MemorySearchIn(In):
    customer_id: int
    query: str = Field(min_length=2, max_length=300)
    k: int = Field(3, ge=1, le=10)


class FollowUpOut(Out):
    id: int
    call_id: int
    customer_id: int
    policy_id: int
    kind: str
    reason: str
    status: str
    assigned_to: str | None
    assigned_at: datetime | None
    created_at: datetime


class FollowUpPatch(In):
    """Close a follow-up and/or hand it to someone. Send assigned_to as null to take it back."""

    status: Literal["closed"] | None = None
    assigned_to: Annotated[str, Field(min_length=1, max_length=64)] | None = None

    @model_validator(mode="after")
    def _something_to_do(self):
        if not self.model_fields_set & {"status", "assigned_to"}:
            raise ValueError("send status or assigned_to")
        return self


class CampaignEventOut(Out):
    id: int
    customer_id: int
    policy_id: int
    campaign_stage: str
    status: str
    skip_reason: str | None
    next_attempt_at: datetime | None
    attempts: int
    created_at: datetime


class CallbackOut(Out):
    id: int
    customer_id: int
    policy_id: int
    source_call_id: int | None
    scheduled_at: datetime
    status: str
    next_attempt_at: datetime | None
    note: str | None
    created_at: datetime
