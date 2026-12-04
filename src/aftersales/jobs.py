from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import uuid4

from sqlalchemy import and_, case, or_, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from aftersales.auth import Actor
from aftersales.models import (
    AuditEvent,
    PaymentTransaction,
    RefundDecision,
    RefundJob,
    RefundRequest,
)
from aftersales.service import RefundConflict

MAX_ATTEMPTS = 3
LEASE_DURATION = timedelta(seconds=30)


@dataclass(frozen=True)
class Claim:
    refund_id: int
    token: str
    attempts: int


def lock_refund_decision(session: Session, refund_id: int) -> RefundDecision | None:
    # Serialize enqueue and synchronous execution, including when there is no job row yet.
    if session.get_bind().dialect.name == "postgresql":
        return session.scalar(
            select(RefundDecision)
            .where(RefundDecision.refund_request_id == refund_id)
            .with_for_update(key_share=True)
        )
    return session.scalar(
        update(RefundDecision)
        .where(RefundDecision.refund_request_id == refund_id)
        .values(decision=RefundDecision.decision)
        .returning(RefundDecision)
    )


def enqueue_job(session: Session, actor: Actor, refund: RefundRequest, now: datetime) -> RefundJob:
    decision = lock_refund_decision(session, refund.id)
    existing = session.get(RefundJob, refund.id)
    if existing is not None:
        return existing
    status = session.scalar(select(RefundRequest.status).where(RefundRequest.id == refund.id))
    if status != "approved" or decision is None or decision.decision != "approve":
        raise RefundConflict("refund_not_approved", "Only an approved refund can be queued")

    insert = postgres_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
    statement = (
        insert(RefundJob)
        .values(
            refund_request_id=refund.id,
            requested_by=actor.id,
            status="queued",
            attempts=0,
            run_after=now,
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_nothing(index_elements=[RefundJob.refund_request_id])
        .returning(RefundJob)
    )
    job = session.scalar(statement)
    if job is not None:
        audit_job(session, actor, refund, "refund_job_queued")
        return job
    return session.get_one(RefundJob, refund.id)


def audit_job(session: Session, actor: Actor, refund: RefundRequest, action: str) -> None:
    session.add(
        AuditEvent(
            ticket_id=refund.ticket_id,
            refund_request_id=refund.id,
            actor_id=actor.id,
            action=action,
        )
    )


def retry_job(session: Session, actor: Actor, refund: RefundRequest, now: datetime) -> RefundJob:
    statement = (
        update(RefundJob)
        .where(RefundJob.refund_request_id == refund.id, RefundJob.status == "failed")
        .values(status="queued", requested_by=actor.id, attempts=0, run_after=now, updated_at=now)
        .returning(RefundJob)
    )
    job = session.scalar(statement)
    if job is None:
        raise RefundConflict("refund_job_not_failed", "Only a failed job can be retried")
    audit_job(session, actor, refund, "refund_job_retried")
    return job


def complete_existing_job(session: Session, refund_id: int, now: datetime) -> None:
    # PostgreSQL uses NO KEY UPDATE so the Worker can still reference the decision via its FK.
    lock_refund_decision(session, refund_id)
    # Both execution paths lock the job before changing the refund status.
    session.execute(
        update(RefundJob)
        .where(RefundJob.refund_request_id == refund_id, RefundJob.status != "succeeded")
        .values(
            status="succeeded", lease_token=None, lease_until=None, last_error=None, updated_at=now
        )
    )


def claim_job(session: Session, now: datetime) -> Claim | None:
    expired = and_(RefundJob.status == "running", RefundJob.lease_until <= now)
    paid = (
        select(PaymentTransaction.refund_request_id)
        .where(PaymentTransaction.refund_request_id == RefundJob.refund_request_id)
        .correlate(RefundJob)
        .exists()
    )
    exhausted = (
        select(RefundJob.refund_request_id)
        .where(expired, RefundJob.attempts >= MAX_ATTEMPTS, ~paid)
        .order_by(RefundJob.lease_until, RefundJob.refund_request_id)
        .limit(20)
    )
    postgres = session.get_bind().dialect.name == "postgresql"
    if postgres:
        exhausted = exhausted.with_for_update(skip_locked=True)
    session.execute(
        update(RefundJob)
        .where(
            RefundJob.refund_request_id.in_(exhausted),
            expired,
            RefundJob.attempts >= MAX_ATTEMPTS,
            ~paid,
        )
        .values(
            status="failed",
            lease_token=None,
            lease_until=None,
            last_error="lease_expired",
            updated_at=now,
        )
    )

    due = and_(
        or_(RefundJob.attempts < MAX_ATTEMPTS, paid),
        or_(
            and_(RefundJob.status == "queued", RefundJob.run_after <= now),
            expired,
            # A provider commit can land after a sweeper has marked the last lease failed.
            and_(
                RefundJob.status == "failed",
                RefundJob.last_error.in_(("lease_expired", "payment_timeout")),
                paid,
            ),
        ),
    )
    ready_at = case(
        (RefundJob.status == "running", RefundJob.lease_until), else_=RefundJob.run_after
    )
    candidate = (
        select(RefundJob.refund_request_id)
        .where(due)
        .order_by(ready_at, RefundJob.refund_request_id)
        .limit(1)
    )
    if postgres:
        candidate = candidate.with_for_update(skip_locked=True)
    token = uuid4().hex
    statement = (
        update(RefundJob)
        .where(RefundJob.refund_request_id == candidate.scalar_subquery(), due)
        .values(
            status="running",
            attempts=case(
                (RefundJob.attempts < MAX_ATTEMPTS, RefundJob.attempts + 1),
                else_=RefundJob.attempts,
            ),
            lease_token=token,
            lease_until=now + LEASE_DURATION,
            updated_at=now,
            last_error=case((expired, "lease_expired"), else_=RefundJob.last_error),
        )
        .returning(RefundJob.refund_request_id, RefundJob.attempts)
        .execution_options(synchronize_session=False)
    )
    row = session.execute(statement).one_or_none()
    return Claim(row.refund_request_id, token, row.attempts) if row else None


def claim_update(claim: Claim, now: datetime):
    # Checking the token and expiry fences off a Worker whose lease was replaced.
    return (
        update(RefundJob)
        .where(
            RefundJob.refund_request_id == claim.refund_id,
            RefundJob.status == "running",
            RefundJob.lease_token == claim.token,
            RefundJob.lease_until > now,
        )
        .values(lease_token=None, lease_until=None, updated_at=now)
    )
