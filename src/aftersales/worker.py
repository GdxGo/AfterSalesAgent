import logging
import signal
from collections.abc import Callable
from datetime import datetime, timedelta
from threading import Event

from sqlalchemy import Engine, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from aftersales.auth import Actor
from aftersales.db import get_database_url, make_engine
from aftersales.jobs import MAX_ATTEMPTS, Claim, claim_job, claim_update
from aftersales.models import PaymentTransaction, RefundJob, RefundRequest, utc_now
from aftersales.payments import payment_key, prepare_payment, send_payment
from aftersales.service import RefundConflict, execute_refund

LOGGER = logging.getLogger(__name__)


def finish_claim(engine: Engine, claim: Claim, *, clock: Callable[[], datetime] = utc_now) -> bool:
    with Session(engine) as session:
        active = session.scalar(
            select(RefundJob.refund_request_id).where(
                RefundJob.refund_request_id == claim.refund_id,
                RefundJob.status == "running",
                RefundJob.lease_token == claim.token,
                RefundJob.lease_until > clock(),
            )
        )
        if active is None:
            return False
        payment = prepare_payment(session, session.get_one(RefundRequest, claim.refund_id))
        key = payment_key(claim.refund_id)
        confirmed_at_limit = (
            claim.attempts >= MAX_ATTEMPTS and session.get(PaymentTransaction, key) is not None
        )
    # Finalization stays available for a committed payment when the attempt budget is exhausted.
    confirmed_key = key if confirmed_at_limit else send_payment(engine, payment)

    with Session(engine) as session, session.begin():
        # The status, simulated receipt and audit event commit in the same transaction.
        statement = (
            claim_update(claim, clock())
            .values(status="succeeded", last_error=None)
            .returning(RefundJob.requested_by)
        )
        requested_by = session.scalar(statement)
        if requested_by is None:
            return False
        refund = session.get_one(RefundRequest, claim.refund_id)
        execute_refund(session, Actor(requested_by, "staff"), refund, confirmed_key)
        return True


def record_failure(
    engine: Engine, claim: Claim, now: datetime, code: str, *, permanent: bool = False
) -> None:
    with Session(engine) as session, session.begin():
        retry = not permanent and claim.attempts < MAX_ATTEMPTS
        if (
            not permanent
            and not retry
            and session.get(PaymentTransaction, payment_key(claim.refund_id)) is not None
        ):
            if code == "payment_timeout":
                retry = True
            elif code == "execution_error":
                previous = session.scalar(
                    select(RefundJob.last_error).where(
                        RefundJob.refund_request_id == claim.refund_id
                    )
                )
                if previous != "receipt_retry":
                    retry, code = True, "receipt_retry"
        delay = timedelta(seconds=2**claim.attempts) if retry else timedelta()
        session.execute(
            claim_update(claim, now).values(
                status="queued" if retry else "failed", run_after=now + delay, last_error=code
            )
        )


def run_once(engine: Engine, *, clock: Callable[[], datetime] = utc_now) -> bool:
    with Session(engine) as session, session.begin():
        claim = claim_job(session, clock())
    if claim is None:
        return False

    try:
        if finish_claim(engine, claim, clock=clock):
            LOGGER.info(
                "Refund job succeeded refund_id=%d attempt=%d", claim.refund_id, claim.attempts
            )
        else:
            LOGGER.info(
                "Refund job lease lost refund_id=%d attempt=%d", claim.refund_id, claim.attempts
            )
    except RefundConflict as error:
        record_failure(engine, claim, clock(), error.code, permanent=True)
        LOGGER.warning("Refund job refused refund_id=%d code=%s", claim.refund_id, error.code)
    except TimeoutError:
        record_failure(engine, claim, clock(), "payment_timeout")
        LOGGER.warning(
            "Payment response timed out refund_id=%d attempt=%d", claim.refund_id, claim.attempts
        )
    except Exception as error:
        record_failure(engine, claim, clock(), "execution_error")
        LOGGER.warning(
            "Refund job failed refund_id=%d attempt=%d type=%s",
            claim.refund_id,
            claim.attempts,
            type(error).__name__,
        )
    return True


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    stopped = Event()

    def stop(_signal, _frame):
        stopped.set()

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    engine = make_engine(get_database_url())
    LOGGER.info("Refund Worker started")
    try:
        while not stopped.is_set():
            try:
                if run_once(engine):
                    continue
            except SQLAlchemyError as error:
                LOGGER.warning("Refund Worker database error type=%s", type(error).__name__)
            stopped.wait(1)
    finally:
        engine.dispose()
        LOGGER.info("Refund Worker stopped")


if __name__ == "__main__":
    main()
