"""phase 4 scheduler

Revision ID: 0004
Revises: 0003
"""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("callbacks", sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("callbacks", sa.Column("note", sa.String(length=64), nullable=True))
    op.add_column("calls", sa.Column("campaign_event_id", sa.BigInteger(), nullable=True))
    op.add_column("calls", sa.Column("callback_id", sa.BigInteger(), nullable=True))
    op.add_column("calls", sa.Column("dispatched_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("calls", sa.Column("dispatch_attempts", sa.Integer(), server_default=sa.text("0"), nullable=False))
    op.create_index(op.f("ix_calls_callback_id"), "calls", ["callback_id"], unique=False)
    op.create_index(op.f("ix_calls_campaign_event_id"), "calls", ["campaign_event_id"], unique=False)
    op.create_foreign_key(op.f("fk_calls_campaign_event_id"), "calls", "campaign_events", ["campaign_event_id"], ["id"])
    op.create_foreign_key(op.f("fk_calls_callback_id"), "calls", "callbacks", ["callback_id"], ["id"])
    op.add_column(
        "campaign_events", sa.Column("status", sa.String(length=12), server_default="pending", nullable=False)
    )
    op.add_column("campaign_events", sa.Column("skip_reason", sa.String(length=64), nullable=True))
    op.add_column("campaign_events", sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "campaign_events",
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
    )
    op.create_index("ix_campaign_events_due", "campaign_events", ["status", "next_attempt_at"], unique=False)
    op.add_column("follow_ups", sa.Column("assigned_to", sa.String(length=64), nullable=True))
    op.add_column("follow_ups", sa.Column("assigned_at", sa.DateTime(timezone=True), nullable=True))
    op.create_check_constraint(
        op.f("ck_campaign_events_status"),
        "campaign_events",
        "status IN ('pending', 'active', 'done', 'skipped', 'exhausted')",
    )
    op.create_index(
        "uq_calls_one_active_scheduled",
        "calls",
        ["customer_id"],
        unique=True,
        postgresql_where=sa.text(
            "status IN ('queued', 'dialing', 'in_progress') "
            "AND (campaign_event_id IS NOT NULL OR callback_id IS NOT NULL)"
        ),
    )


def downgrade() -> None:
    op.drop_index("uq_calls_one_active_scheduled", table_name="calls")
    op.drop_constraint(op.f("ck_campaign_events_status"), "campaign_events", type_="check")
    op.drop_column("follow_ups", "assigned_at")
    op.drop_column("follow_ups", "assigned_to")
    op.drop_index("ix_campaign_events_due", table_name="campaign_events")
    op.drop_column("campaign_events", "updated_at")
    op.drop_column("campaign_events", "next_attempt_at")
    op.drop_column("campaign_events", "skip_reason")
    op.drop_column("campaign_events", "status")
    op.drop_constraint(op.f("fk_calls_callback_id"), "calls", type_="foreignkey")
    op.drop_constraint(op.f("fk_calls_campaign_event_id"), "calls", type_="foreignkey")
    op.drop_index(op.f("ix_calls_campaign_event_id"), table_name="calls")
    op.drop_index(op.f("ix_calls_callback_id"), table_name="calls")
    op.drop_column("calls", "dispatch_attempts")
    op.drop_column("calls", "dispatched_at")
    op.drop_column("calls", "callback_id")
    op.drop_column("calls", "campaign_event_id")
    op.drop_column("callbacks", "note")
    op.drop_column("callbacks", "next_attempt_at")
