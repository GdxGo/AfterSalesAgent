from datetime import datetime, timedelta

from sqlalchemy import Engine
from sqlalchemy.orm import Session

from aftersales.auth import ALICE, BOB
from aftersales.db import get_database_url, make_engine
from aftersales.models import Order, utc_now


def seed_demo_orders(engine: Engine, *, now: datetime | None = None) -> int:
    now = utc_now() if now is None else now
    orders = (
        ("DEMO-1001", ALICE.id, 12990, now - timedelta(days=1)),
        ("DEMO-1002", ALICE.id, 8990, now - timedelta(days=10)),
        ("DEMO-1003", ALICE.id, 4590, None),
        ("DEMO-2001", BOB.id, 21990, now - timedelta(days=2)),
    )
    inserted = 0
    with Session(engine) as session, session.begin():
        for order_id, customer_id, amount_cents, delivered_at in orders:
            if session.get(Order, order_id) is None:
                session.add(
                    Order(
                        id=order_id,
                        customer_id=customer_id,
                        amount_cents=amount_cents,
                        currency="CNY",
                        delivered_at=delivered_at,
                    )
                )
                inserted += 1
    return inserted


def main() -> None:
    engine = make_engine(get_database_url())
    try:
        print(f"Inserted {seed_demo_orders(engine)} demo orders.")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
