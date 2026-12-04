from datetime import datetime, timedelta

from sqlalchemy import update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from aftersales.auth import Actor
from aftersales.models import (
    REFUND_ORDER_UNIQUE,
    AuditEvent,
    Order,
    PaymentTransaction,
    RefundDecision,
    RefundExecution,
    RefundRequest,
    Ticket,
    TicketTriage,
    as_utc,
)

REFUND_WINDOW = timedelta(days=7)


class RefundConflict(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def create_ticket(session: Session, actor: Actor, order: Order, reason: str) -> Ticket:
    ticket = Ticket(order_id=order.id, reason=reason)
    session.add(ticket)
    session.flush()
    session.add(AuditEvent(ticket_id=ticket.id, actor_id=actor.id, action="ticket_created"))
    return ticket


def refund_policy(delivered_at: datetime | None, now: datetime) -> str | None:
    delivered_at = as_utc(delivered_at) if delivered_at is not None else None
    if delivered_at is None or delivered_at > now:
        return "order_not_delivered"
    if now > delivered_at + REFUND_WINDOW:
        return "refund_window_expired"
    return None


def submit_refund_request(
    session: Session, actor: Actor, ticket: Ticket, order: Order, now: datetime
) -> RefundRequest:
    policy_code = refund_policy(order.delivered_at, now)
    if policy_code == "order_not_delivered":
        raise RefundConflict(policy_code, "Only delivered orders are eligible")
    if policy_code == "refund_window_expired":
        raise RefundConflict(policy_code, "The seven-day refund window has ended")

    refund = RefundRequest(
        ticket_id=ticket.id,
        order_id=order.id,
        amount_cents=order.amount_cents,
        currency=order.currency,
    )
    session.add(refund)
    try:
        session.flush()
    except IntegrityError as exc:
        constraint_name = getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
        sqlite_unique = getattr(exc.orig, "sqlite_errorname", None) == "SQLITE_CONSTRAINT_UNIQUE"
        if constraint_name == REFUND_ORDER_UNIQUE or sqlite_unique:
            raise RefundConflict(
                "refund_already_requested", "A refund request already exists for this order"
            ) from exc
        raise
    session.add(
        AuditEvent(
            ticket_id=ticket.id,
            refund_request_id=refund.id,
            actor_id=actor.id,
            action="refund_requested",
        )
    )
    ticket.status = "refund_pending_review"
    return refund


def save_triage(session: Session, actor: Actor, result: TicketTriage) -> TicketTriage:
    insert = postgres_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
    statement = (
        insert(TicketTriage)
        .values(
            ticket_id=result.ticket_id,
            intent=result.intent,
            route=result.route,
            policy_code=result.policy_code,
            source=result.source,
        )
        .on_conflict_do_nothing(index_elements=[TicketTriage.ticket_id])
        .returning(TicketTriage)
    )
    saved = session.scalar(statement)
    if saved is not None:
        session.add(
            AuditEvent(ticket_id=saved.ticket_id, actor_id=actor.id, action="ticket_triaged")
        )
        return saved
    return session.get_one(TicketTriage, result.ticket_id)


def transition_refund(session: Session, refund_id: int, before: str, after: str) -> bool:
    # The predicate makes retries and concurrent requests compete for one transition.
    statement = (
        update(RefundRequest)
        .where(RefundRequest.id == refund_id, RefundRequest.status == before)
        .values(status=after)
        .returning(RefundRequest.id)
        .execution_options(synchronize_session=False)
    )
    return session.scalar(statement) is not None


def decide_refund(
    session: Session, actor: Actor, refund: RefundRequest, decision: str, reason: str
) -> tuple[RefundDecision, bool]:
    after = "approved" if decision == "approve" else "rejected"
    if not transition_refund(session, refund.id, "pending_review", after):
        previous = session.get(RefundDecision, refund.id)
        if previous is not None and previous.decision == decision and previous.reason == reason:
            return previous, False
        raise RefundConflict("refund_already_reviewed", "The refund already has a decision")

    review = RefundDecision(
        refund_request_id=refund.id, decision=decision, reason=reason, reviewed_by=actor.id
    )
    session.get_one(Ticket, refund.ticket_id).status = f"refund_{after}"
    session.add_all(
        [
            review,
            AuditEvent(
                ticket_id=refund.ticket_id,
                refund_request_id=refund.id,
                actor_id=actor.id,
                action=f"refund_{after}",
            ),
        ]
    )
    session.flush()
    return review, True


def execute_refund(
    session: Session, actor: Actor, refund: RefundRequest, confirmed_key: str
) -> RefundExecution:
    if transition_refund(session, refund.id, "approved", "refunded"):
        paid = session.get(PaymentTransaction, confirmed_key)
        if paid is not None and (paid.refund_request_id, paid.amount_cents, paid.currency) == (
            refund.id,
            refund.amount_cents,
            refund.currency,
        ):
            session.get_one(Ticket, refund.ticket_id).status = "refunded"
            receipt = RefundExecution(
                refund_request_id=refund.id,
                reference=f"SIM-{refund.id}",
                amount_cents=refund.amount_cents,
                currency=refund.currency,
                executed_by=actor.id,
            )
            session.add_all(
                [
                    receipt,
                    AuditEvent(
                        ticket_id=refund.ticket_id,
                        refund_request_id=refund.id,
                        actor_id=actor.id,
                        action="refund_executed",
                    ),
                ]
            )
            session.flush()
            return receipt
        raise RefundConflict("payment_not_confirmed", "No matching payment has been confirmed")
    else:
        previous = session.get(RefundExecution, refund.id)
        if previous is not None:
            return previous
    raise RefundConflict(
        "refund_approval_required", "Staff approval is required to execute a refund"
    )
