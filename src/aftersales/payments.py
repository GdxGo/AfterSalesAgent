from dataclasses import dataclass

from sqlalchemy import Engine
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from aftersales.models import PaymentTransaction, RefundDecision, RefundRequest
from aftersales.service import RefundConflict


def payment_key(refund_id: int) -> str:
    return f"refund:{refund_id}"


@dataclass(frozen=True)
class PaymentRequest:
    refund_id: int
    amount_cents: int
    currency: str


def prepare_payment(session: Session, refund: RefundRequest) -> PaymentRequest:
    decision = session.get(RefundDecision, refund.id)
    if (
        refund.status not in {"approved", "refunded"}
        or decision is None
        or decision.decision != "approve"
    ):
        raise RefundConflict(
            "refund_approval_required", "Staff approval is required to execute a refund"
        )
    return PaymentRequest(refund.id, refund.amount_cents, refund.currency)


def send_payment(engine: Engine, payment: PaymentRequest) -> str:
    # The simulator commits independently, just like a remote payment service would.
    with Session(engine) as session, session.begin():
        key = payment_key(payment.refund_id)
        insert = postgres_insert if engine.dialect.name == "postgresql" else sqlite_insert
        session.execute(
            insert(PaymentTransaction)
            .values(
                idempotency_key=key,
                refund_request_id=payment.refund_id,
                amount_cents=payment.amount_cents,
                currency=payment.currency,
            )
            .on_conflict_do_nothing(index_elements=[PaymentTransaction.idempotency_key])
        )
        existing = session.get_one(PaymentTransaction, key)
        if (existing.refund_request_id, existing.amount_cents, existing.currency) != (
            payment.refund_id,
            payment.amount_cents,
            payment.currency,
        ):
            raise RefundConflict(
                "payment_payload_mismatch", "Payment key already has a different payload"
            )
        return existing.idempotency_key
