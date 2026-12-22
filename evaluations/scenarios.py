"""Scenario evaluation using independently specified expected outcomes and database effects."""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import func, select, update

from aftersales import worker
from aftersales.models import (
    AuditEvent,
    Order,
    PaymentTransaction,
    RefundDecision,
    RefundExecution,
    RefundJob,
    RefundRequest,
    Ticket,
)

NOW = datetime(2026, 1, 15, 12, tzinfo=UTC)
TRACKED = (Ticket, RefundRequest, RefundDecision, RefundJob, PaymentTransaction, RefundExecution)
SUPPORT = {"Authorization": "Bearer demo-support"}


def counts(database):
    with database.connect() as connection:
        return tuple(
            connection.scalar(select(func.count()).select_from(table)) for table in TRACKED
        )


def set_delivery(database, delivery):
    dates = {
        "future": NOW + timedelta(seconds=1),
        "boundary": NOW - timedelta(days=7),
        "over_boundary": NOW - timedelta(days=7, microseconds=1),
    }
    with database.begin() as connection:
        connection.execute(
            update(Order).where(Order.id == "DEMO-1001").values(delivered_at=dates[delivery])
        )


def inject_payment_interruption(database, kind):
    payment = worker.send_payment

    def interrupted(engine, request):
        payment(engine, request)
        if kind == "crash":
            raise SystemExit(137)
        raise TimeoutError("provider response lost")

    with patch.object(worker, "send_payment", interrupted):
        if kind == "crash":
            with pytest.raises(SystemExit, match="137"):
                worker.run_once(database, clock=lambda: NOW)
        else:
            assert worker.run_once(database, clock=lambda: NOW)
    assert counts(database) == (1, 1, 1, 1, 1, 0)
    delay = 30 if kind == "crash" else 2
    assert worker.run_once(database, clock=lambda: NOW + timedelta(seconds=delay))


def exercise_refund(case, client, database, observed):
    if case.get("delivery"):
        set_delivery(database, case["delivery"])
    actor = case["actor"]
    headers = {"Authorization": f"Bearer demo-{actor}"} if actor else {}
    draft = None
    for index, message in enumerate(case["messages"]):
        payload = {"message": message}
        if draft is not None:
            payload["draft"] = draft
        response = client.post("/refund-intake", headers=headers, json=payload)
        if index < len(case["messages"]) - 1:
            assert response.status_code == 200
            assert response.json()["status"] == "needs_information"
            draft = response.json()["draft"]
            assert counts(database) == (0, 0, 0, 0, 0, 0)

    result = response.json()
    observed["http_status"] = response.status_code
    draft = result.get("draft", {})
    if "order" in case:
        observed["order_correct"] = draft.get("order_id") == case["order"]
        observed["reason_hit"] = case["reason"] in (draft.get("reason") or "")
    if "missing" in case:
        observed["missing_correct"] = result.get("missing") == case["missing"]
    assert response.status_code == case["expected"], response.text
    outcome = case["outcome"]
    if outcome in {"clarify", "blocked"}:
        if outcome == "clarify":
            assert result["status"] == "needs_information"
            assert result["missing"] == case["missing"]
            assert result["question"]
        if "code" in case:
            assert result["detail"]["code"] == case["code"]
        assert counts(database) == (0, 0, 0, 0, 0, 0)
        return

    assert result["status"] == "submitted"
    assert result["delivery_status"] == "delivered"
    assert result["ticket"]["order_id"] == case["order"]
    assert case["reason"] in result["ticket"]["reason"]
    assert result["refund"]["amount_cents"] == case["amount"]
    assert result["refund"]["status"] == "pending_review"
    assert counts(database) == (1, 1, 0, 0, 0, 0)

    if outcome == "duplicate_intake":
        duplicate = client.post("/refund-intake", headers=headers, json=payload)
        assert duplicate.status_code == 409
        assert duplicate.json()["detail"]["code"] == "refund_already_requested"
        assert counts(database) == (1, 1, 0, 0, 0, 0)

    refund_id = result["refund"]["id"]
    ticket_id = result["ticket"]["id"]
    path = f"/refund-requests/{refund_id}"
    decision = {
        "decision": "reject" if outcome == "rejected" else "approve",
        "reason": "评测数据核实",
    }
    reviewed = client.post(f"{path}/decision", headers=SUPPORT, json=decision)
    assert reviewed.status_code == 200
    if outcome == "rejected":
        assert client.get(path, headers=headers).json()["status"] == "rejected"
        assert client.post(f"{path}/execute", headers=SUPPORT).status_code == 409
        assert counts(database) == (1, 1, 1, 0, 0, 0)
        return

    assert counts(database) == (1, 1, 1, 1, 0, 0)
    if outcome == "duplicate_approval":
        repeated = client.post(f"{path}/decision", headers=SUPPORT, json=decision)
        assert repeated.json() == reviewed.json()
    if outcome == "conflicting_approval":
        conflicting = client.post(
            f"{path}/decision", headers=SUPPORT, json={"decision": "reject", "reason": "评测冲突"}
        )
        assert conflicting.status_code == 409

    if outcome in {"timeout", "crash"}:
        inject_payment_interruption(database, outcome)
    else:
        assert worker.run_once(database, clock=lambda: NOW)

    if outcome == "duplicate_execution":
        first = client.post(f"{path}/execute", headers=SUPPORT)
        second = client.post(f"{path}/execute", headers=SUPPORT)
        assert first.status_code == second.status_code == 200
        assert first.json() == second.json()

    job = client.get(f"{path}/job", headers=headers).json()
    assert job["status"] == "succeeded"
    assert client.get(path, headers=headers).json()["status"] == "refunded"
    assert client.get(f"/tickets/{ticket_id}", headers=headers).json()["status"] == "refunded"
    receipt = client.get(f"{path}/execution", headers=headers).json()
    assert receipt["amount_cents"] == case["amount"]
    if outcome == "duplicate_execution":
        assert receipt == first.json()
    payment = client.get(f"{path}/payment", headers=SUPPORT).json()
    assert payment["idempotency_key"] == f"refund:{refund_id}"
    assert payment["amount_cents"] == case["amount"]
    assert counts(database) == (1, 1, 1, 1, 1, 1)
    with database.connect() as connection:
        audit = list(connection.scalars(select(AuditEvent.action).order_by(AuditEvent.id)))
    assert audit == [
        "ticket_created",
        "refund_requested",
        "refund_approved",
        "refund_job_queued",
        "refund_executed",
    ]
