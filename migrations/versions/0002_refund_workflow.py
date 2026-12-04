"""Persist triage, human decisions, and simulated refund receipts."""

import sqlalchemy as sa
from alembic import context, op

revision = "0002_refund_workflow"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "ticket_triages",
        sa.Column("ticket_id", sa.Integer(), sa.ForeignKey("tickets.id"), primary_key=True),
        sa.Column("intent", sa.String(16), nullable=False),
        sa.Column("route", sa.String(24), nullable=False),
        sa.Column("policy_code", sa.String(40)),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "refund_decisions",
        sa.Column(
            "refund_request_id", sa.Integer(), sa.ForeignKey("refund_requests.id"), primary_key=True
        ),
        sa.Column("decision", sa.String(8), nullable=False),
        sa.Column("reason", sa.String(1000), nullable=False),
        sa.Column("reviewed_by", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("decision IN ('approve', 'reject')", name="ck_refund_decisions_choice"),
    )
    op.create_table(
        "refund_executions",
        sa.Column(
            "refund_request_id",
            sa.Integer(),
            sa.ForeignKey("refund_decisions.refund_request_id"),
            primary_key=True,
        ),
        sa.Column("reference", sa.String(32), nullable=False, unique=True),
        sa.Column("amount_cents", sa.Integer(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("executed_by", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("amount_cents > 0", name="ck_refund_executions_amount"),
    )


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Week-two downgrade requires a live database to check workflow records")
    connection = op.get_bind()
    has_records = connection.scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM refund_decisions) "
            "OR EXISTS (SELECT 1 FROM ticket_triages)"
        )
    )
    if has_records:
        raise RuntimeError("Week-two records exist. Downgrade would discard workflow history.")

    op.drop_table("refund_executions")
    op.drop_table("refund_decisions")
    op.drop_table("ticket_triages")
