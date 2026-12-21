from datetime import date, datetime
from decimal import Decimal

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    MetaData,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

POLICY_STATUSES = ("active", "renewed", "expired", "cancelled")
POLICY_TYPES = ("comprehensive", "third_party", "own_damage")
CALL_STATUSES = ("queued", "dialing", "in_progress", "completed", "failed", "no_answer", "voicemail")
CALLBACK_STATUSES = ("pending", "done", "cancelled")
CAMPAIGN_STAGES = ("d30", "d15", "d7", "d1")
# pending: waiting for its next attempt. active: a call is in flight. done: someone was reached.
# skipped: it will never be called (opted out, renewed, stage passed...). exhausted: out of attempts.
CAMPAIGN_EVENT_STATUSES = ("pending", "active", "done", "skipped", "exhausted")
# Phase 3 outcome vocabulary. intent = what the customer wants, verdict = where the case stands,
# next_action = what the agency (or the system) does about it.
INTENTS = ("renew", "defer", "negotiate", "already_renewed", "decline", "human", "stop_calls", "unclear", "no_contact")
VERDICTS = (
    "interested",
    "price_concern",
    "callback_requested",
    "renewal_claimed",
    "not_interested",
    "human_required",
    "unreachable",
    "wrong_person",
    "do_not_call",
    "unknown",
)
NEXT_ACTIONS = (
    "send_renewal_link",
    "agent_followup",
    "schedule_callback",
    "verify_renewal",
    "close_campaign",
    "assign_agent",
    "retry_if_permitted",
    "manual_review",
    "suppress",
)
FOLLOW_UP_KINDS = ("escalation", "renewal_link", "verify_renewal", "manual_review")
EMBEDDING_DIM = 384  # MiniLM


class Base(DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "ix": "ix_%(table_name)s_%(column_0_name)s",
            "uq": "uq_%(table_name)s_%(column_0_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_name)s",
            "pk": "pk_%(table_name)s",
        }
    )


def pk() -> Mapped[int]:
    return mapped_column(BigInteger, Identity(), primary_key=True)


def fk(target: str, **kw) -> Mapped[int]:
    return mapped_column(BigInteger, ForeignKey(target), **kw)


def one_of(column: str, values: tuple[str, ...]) -> CheckConstraint:
    allowed = ", ".join(f"'{v}'" for v in values)
    return CheckConstraint(f"{column} IN ({allowed})", name=column)


def timestamp() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now())


class Customer(Base):
    __tablename__ = "customers"
    __table_args__ = (CheckConstraint(r"phone ~ '^\+[1-9][0-9]{6,14}$'", name="phone_e164"),)

    id: Mapped[int] = pk()
    name: Mapped[str] = mapped_column(String(200))
    phone: Mapped[str] = mapped_column(String(16), unique=True)
    preferred_language: Mapped[str] = mapped_column(String(16), server_default="hinglish")
    consent: Mapped[bool] = mapped_column(server_default=text("false"))
    consent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    do_not_call: Mapped[bool] = mapped_column(server_default=text("false"))
    is_synthetic: Mapped[bool] = mapped_column(server_default=text("false"))
    created_at: Mapped[datetime] = timestamp()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    vehicles: Mapped[list["Vehicle"]] = relationship(back_populates="customer")


class Vehicle(Base):
    __tablename__ = "vehicles"

    id: Mapped[int] = pk()
    customer_id: Mapped[int] = fk("customers.id", index=True)
    registration_number: Mapped[str] = mapped_column(String(16), unique=True)
    make: Mapped[str | None] = mapped_column(String(64))
    model: Mapped[str | None] = mapped_column(String(64))
    year: Mapped[int | None]
    created_at: Mapped[datetime] = timestamp()

    customer: Mapped[Customer] = relationship(back_populates="vehicles")
    policies: Mapped[list["Policy"]] = relationship(back_populates="vehicle")


class Policy(Base):
    __tablename__ = "policies"
    __table_args__ = (
        UniqueConstraint("insurer", "policy_number", name="uq_policies_insurer_number"),
        CheckConstraint("start_date IS NULL OR start_date <= expiry_date", name="dates"),
        CheckConstraint("premium IS NULL OR premium >= 0", name="premium"),
        one_of("status", POLICY_STATUSES),
        one_of("policy_type", POLICY_TYPES),
        Index("ix_policies_status_expiry", "status", "expiry_date"),
    )

    id: Mapped[int] = pk()
    vehicle_id: Mapped[int] = fk("vehicles.id", index=True)
    insurer: Mapped[str] = mapped_column(String(100))
    policy_number: Mapped[str] = mapped_column(String(64))
    policy_type: Mapped[str] = mapped_column(String(32))
    premium: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    start_date: Mapped[date | None] = mapped_column(Date)
    expiry_date: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(16), server_default="active")
    created_at: Mapped[datetime] = timestamp()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    vehicle: Mapped[Vehicle] = relationship(back_populates="policies")


class Call(Base):
    __tablename__ = "calls"
    __table_args__ = (
        one_of("status", CALL_STATUSES),
        one_of("intent", INTENTS),
        one_of("verdict", VERDICTS),
        one_of("next_action", NEXT_ACTIONS),
        # The database itself refuses to ring one customer twice at once, whatever the scheduler does.
        Index(
            "uq_calls_one_active_scheduled",
            "customer_id",
            unique=True,
            postgresql_where=text(
                "status IN ('queued', 'dialing', 'in_progress') "
                "AND (campaign_event_id IS NOT NULL OR callback_id IS NOT NULL)"
            ),
        ),
    )

    id: Mapped[int] = pk()
    customer_id: Mapped[int] = fk("customers.id", index=True)
    policy_id: Mapped[int] = fk("policies.id", index=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True)
    status: Mapped[str] = mapped_column(String(16), server_default="queued")
    provider_call_id: Mapped[str | None] = mapped_column(String(128), unique=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_reason: Mapped[str | None] = mapped_column(String(100))
    # Outcome columns stay nullable: NULL means "not scored", never "false".
    intent: Mapped[str | None] = mapped_column(String(16))
    verdict: Mapped[str | None] = mapped_column(String(32))
    confidence: Mapped[float | None]
    next_action: Mapped[str | None] = mapped_column(String(24))
    # Short codes only, never customer words, so it is safe in logs and the audit trail.
    verdict_reason: Mapped[str | None] = mapped_column(String(200))
    # NULL until the post-call pipeline has scored this call.
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    price_objection: Mapped[bool] = mapped_column(server_default=text("false"))
    # Phase 4: which scheduled work created this call. Both NULL for a call made by hand.
    campaign_event_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("campaign_events.id"), index=True)
    # use_alter breaks the callbacks <-> calls foreign-key cycle so table ordering stays well defined.
    callback_id: Mapped[int | None] = mapped_column(BigInteger, ForeignKey("callbacks.id", use_alter=True), index=True)
    # Set when the scheduler hands the call to the voice worker. NULL means not handed over yet.
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    dispatch_attempts: Mapped[int] = mapped_column(server_default=text("0"))
    created_at: Mapped[datetime] = timestamp()


class ConversationTurn(Base):
    __tablename__ = "conversation_turns"
    __table_args__ = (
        UniqueConstraint("call_id", "seq", name="uq_conversation_turns_call_seq"),
        one_of("speaker", ("agent", "customer", "system")),
    )

    id: Mapped[int] = pk()
    call_id: Mapped[int] = fk("calls.id")
    seq: Mapped[int]
    speaker: Mapped[str] = mapped_column(String(16))
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = timestamp()


class ConversationMemory(Base):
    __tablename__ = "conversation_memory"
    __table_args__ = (UniqueConstraint("call_id", name="uq_conversation_memory_call"),)

    id: Mapped[int] = pk()
    customer_id: Mapped[int] = fk("customers.id", index=True)
    call_id: Mapped[int] = fk("calls.id")
    summary: Mapped[str] = mapped_column(Text)
    entities: Mapped[dict] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    embedding: Mapped[list[float] | None] = mapped_column(Vector(EMBEDDING_DIM))
    # Vectors from different models are not comparable, so search filters on this.
    embedding_model: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = timestamp()


class Callback(Base):
    __tablename__ = "callbacks"
    __table_args__ = (
        one_of("status", CALLBACK_STATUSES),
        # At most one open callback per customer and policy.
        Index(
            "uq_callbacks_one_pending",
            "customer_id",
            "policy_id",
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
    )

    id: Mapped[int] = pk()
    customer_id: Mapped[int] = fk("customers.id")
    policy_id: Mapped[int] = fk("policies.id")
    source_call_id: Mapped[int | None] = fk("calls.id")
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16), server_default="pending")
    # After a failed attempt the next one waits until here (NULL means as soon as scheduled_at passes).
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    note: Mapped[str | None] = mapped_column(String(64))  # why it was cancelled, as a code
    created_at: Mapped[datetime] = timestamp()


class FollowUp(Base):
    """Something a human owes after a call. Design borrowed from vsupport's follow_ups."""

    __tablename__ = "follow_ups"
    __table_args__ = (
        UniqueConstraint("call_id", "kind", name="uq_follow_ups_call_kind"),
        one_of("kind", FOLLOW_UP_KINDS),
        one_of("status", ("open", "closed")),
    )

    id: Mapped[int] = pk()
    call_id: Mapped[int] = fk("calls.id")
    kind: Mapped[str] = mapped_column(String(16))
    reason: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), server_default="open")
    assigned_to: Mapped[str | None] = mapped_column(String(64))
    assigned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = timestamp()


class CampaignEvent(Base):
    __tablename__ = "campaign_events"
    __table_args__ = (
        UniqueConstraint("customer_id", "policy_id", "campaign_stage", name="uq_campaign_events_stage"),
        one_of("campaign_stage", CAMPAIGN_STAGES),
        one_of("status", CAMPAIGN_EVENT_STATUSES),
        Index("ix_campaign_events_due", "status", "next_attempt_at"),
    )

    id: Mapped[int] = pk()
    customer_id: Mapped[int] = fk("customers.id")
    policy_id: Mapped[int] = fk("policies.id")
    campaign_stage: Mapped[str] = mapped_column(String(8))
    status: Mapped[str] = mapped_column(String(12), server_default="pending")
    skip_reason: Mapped[str | None] = mapped_column(String(64))  # a code, never customer words
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = timestamp()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class AuditLog(Base):
    __tablename__ = "audit_log"
    __table_args__ = (Index("ix_audit_log_entity", "entity", "entity_id"),)

    id: Mapped[int] = pk()
    actor: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(16))
    entity: Mapped[str] = mapped_column(String(64))
    entity_id: Mapped[int] = mapped_column(BigInteger)
    changes: Mapped[dict] = mapped_column(JSONB)
    created_at: Mapped[datetime] = timestamp()
