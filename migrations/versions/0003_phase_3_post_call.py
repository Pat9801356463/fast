"""phase 3 post-call pipeline

Revision ID: 0003
Revises: 0002
"""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

INTENTS = "'renew', 'defer', 'negotiate', 'already_renewed', 'decline', 'human', 'stop_calls', 'unclear', 'no_contact'"
VERDICTS = (
    "'interested', 'price_concern', 'callback_requested', 'renewal_claimed', 'not_interested', "
    "'human_required', 'unreachable', 'wrong_person', 'do_not_call', 'unknown'"
)
NEXT_ACTIONS = (
    "'send_renewal_link', 'agent_followup', 'schedule_callback', 'verify_renewal', 'close_campaign', "
    "'assign_agent', 'retry_if_permitted', 'manual_review', 'suppress'"
)


def upgrade() -> None:
    op.add_column("calls", sa.Column("intent", sa.String(length=16), nullable=True))
    op.add_column("calls", sa.Column("next_action", sa.String(length=24), nullable=True))
    op.add_column("calls", sa.Column("verdict_reason", sa.String(length=200), nullable=True))
    op.add_column("calls", sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True))
    # Phase 2 never wrote a verdict, so existing rows satisfy the new constraints (NULL passes IN).
    op.create_check_constraint(op.f("ck_calls_intent"), "calls", f"intent IN ({INTENTS})")
    op.create_check_constraint(op.f("ck_calls_verdict"), "calls", f"verdict IN ({VERDICTS})")
    op.create_check_constraint(op.f("ck_calls_next_action"), "calls", f"next_action IN ({NEXT_ACTIONS})")

    op.add_column("conversation_memory", sa.Column("embedding_model", sa.String(length=64), nullable=True))

    op.drop_constraint(op.f("ck_follow_ups_kind"), "follow_ups", type_="check")
    op.create_check_constraint(
        op.f("ck_follow_ups_kind"),
        "follow_ups",
        "kind IN ('escalation', 'renewal_link', 'verify_renewal', 'manual_review')",
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_follow_ups_kind"), "follow_ups", type_="check")
    # Rows of the new kinds cannot satisfy the old constraint, so they are removed first.
    op.execute("DELETE FROM follow_ups WHERE kind IN ('verify_renewal', 'manual_review')")
    op.create_check_constraint(op.f("ck_follow_ups_kind"), "follow_ups", "kind IN ('escalation', 'renewal_link')")
    op.drop_column("conversation_memory", "embedding_model")
    op.drop_constraint(op.f("ck_calls_next_action"), "calls", type_="check")
    op.drop_constraint(op.f("ck_calls_verdict"), "calls", type_="check")
    op.drop_constraint(op.f("ck_calls_intent"), "calls", type_="check")
    op.drop_column("calls", "processed_at")
    op.drop_column("calls", "verdict_reason")
    op.drop_column("calls", "next_action")
    op.drop_column("calls", "intent")
