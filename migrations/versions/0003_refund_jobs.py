"""Create the durable refund job queue."""

import sqlalchemy as sa
from alembic import context, op

revision = "0003_refund_jobs"
down_revision = "0002_refund_workflow"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "refund_jobs",
        sa.Column(
            "refund_request_id",
            sa.Integer(),
            sa.ForeignKey("refund_decisions.refund_request_id"),
            primary_key=True,
        ),
        sa.Column("requested_by", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("run_after", sa.DateTime(timezone=True), nullable=False),
        sa.Column("lease_token", sa.String(32)),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("last_error", sa.String(40)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'succeeded', 'failed')", name="ck_refund_jobs_status"
        ),
        sa.CheckConstraint("attempts >= 0", name="ck_refund_jobs_attempts"),
        sa.CheckConstraint(
            "(status = 'running' AND lease_token IS NOT NULL AND lease_until IS NOT NULL) OR "
            "(status <> 'running' AND lease_token IS NULL AND lease_until IS NULL)",
            name="ck_refund_jobs_lease",
        ),
    )
    op.create_index("ix_refund_jobs_ready", "refund_jobs", ["status", "run_after"])
    op.create_index("ix_refund_jobs_leases", "refund_jobs", ["status", "lease_until"])


def downgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Refund jobs downgrade requires a live database")
    connection = op.get_bind()
    if connection.dialect.name == "postgresql":
        connection.execute(sa.text("LOCK TABLE refund_jobs IN ACCESS EXCLUSIVE MODE"))
    elif connection.dialect.name == "sqlite":
        # Start a write transaction before checking so no writer can enqueue before DROP.
        connection.execute(sa.text("UPDATE refund_jobs SET attempts = attempts WHERE 1 = 0"))
    if connection.scalar(sa.text("SELECT EXISTS (SELECT 1 FROM refund_jobs)")):
        raise RuntimeError("Refund jobs exist. Downgrade would discard execution history.")
    op.drop_table("refund_jobs")
