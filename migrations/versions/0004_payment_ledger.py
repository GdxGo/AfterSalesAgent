"""Separate simulated payment from local refund completion."""

import sqlalchemy as sa
from alembic import context, op

revision = "0004_payment_ledger"
down_revision = "0003_refund_jobs"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "payment_transactions",
        sa.Column("idempotency_key", sa.String(48), primary_key=True),
        sa.Column(
            "refund_request_id",
            sa.Integer(),
            sa.ForeignKey("refund_decisions.refund_request_id"),
            nullable=False,
            unique=True,
        ),
        sa.Column("amount_cents", sa.Integer(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("amount_cents > 0", name="ck_payment_transactions_amount"),
    )
    op.execute(
        sa.text("""
        INSERT INTO payment_transactions
            (idempotency_key, refund_request_id, amount_cents, currency, created_at)
        SELECT 'refund:' || CAST(refund_request_id AS VARCHAR),
            refund_request_id, amount_cents, currency, created_at
        FROM refund_executions
    """)
    )
    op.execute(
        sa.text("""
        UPDATE tickets SET status = (
            SELECT CASE status
                WHEN 'pending_review' THEN 'refund_pending_review'
                WHEN 'approved' THEN 'refund_approved'
                WHEN 'rejected' THEN 'refund_rejected'
                WHEN 'refunded' THEN 'refunded'
                ELSE tickets.status
            END FROM refund_requests WHERE refund_requests.ticket_id = tickets.id
        ) WHERE id IN (SELECT ticket_id FROM refund_requests)
    """)
    )


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Payment ledger downgrade requires a live database")
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        connection.execute(sa.text("LOCK TABLE payment_transactions IN ACCESS EXCLUSIVE MODE"))
    elif connection.dialect.name == "sqlite":
        connection.execute(sa.text("UPDATE payment_transactions SET amount_cents=0 WHERE 1=0"))
    if connection.scalar(
        sa.text("""
        SELECT EXISTS (
            SELECT 1 FROM payment_transactions p
            LEFT JOIN refund_executions r ON r.refund_request_id = p.refund_request_id
            WHERE r.refund_request_id IS NULL
        )
    """)
    ):
        raise RuntimeError("Unreconciled payments exist. Finish the refund before downgrading.")
    op.drop_table("payment_transactions")
    op.execute(
        "UPDATE tickets SET status = 'open' WHERE id IN (SELECT ticket_id FROM refund_requests)"
    )
