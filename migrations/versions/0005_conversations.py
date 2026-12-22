"""Scoped assistant state and structured turn telemetry."""

import sqlalchemy as sa
from alembic import op

revision = "0005_conversations"
down_revision = "0004_payment_ledger"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "conversations",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("customer_id", sa.String(64), nullable=False),
        sa.Column("version", sa.Integer, nullable=False),
        sa.Column("memory", sa.JSON, nullable=False),
        sa.Column("pending", sa.JSON, nullable=True),
        sa.Column("confirmation_id", sa.String(32)),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        sa.Column("refund_id", sa.Integer, sa.ForeignKey("refund_requests.id")),
    )
    op.create_table(
        "assistant_turns",
        sa.Column("session_id", sa.String(32), sa.ForeignKey("conversations.id"), primary_key=True),
        sa.Column("version", sa.Integer, primary_key=True),
        sa.Column("strategy", sa.String(16), nullable=False),
        sa.Column("status", sa.String(40), nullable=False),
        sa.Column("trace", sa.JSON, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade():
    op.drop_table("assistant_turns")
    op.drop_table("conversations")
