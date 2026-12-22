import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, Event

import httpx
import pytest
from alembic import command
from alembic.config import Config
from conftest import NOW, ROOT
from fastapi.testclient import TestClient
from sqlalchemy import text, update

ALICE = {"Authorization": "Bearer demo-alice"}
BOB = {"Authorization": "Bearer demo-bob"}
SUPPORT = {"Authorization": "Bearer demo-support"}


def open_ticket(client, order_id="DEMO-1001", headers=ALICE):
    return client.post(
        "/tickets", headers=headers, json={"order_id": order_id, "reason": "商品有破损"}
    )


def request_refund(client, ticket_id, headers=ALICE):
    return client.post(f"/tickets/{ticket_id}/refund-requests", headers=headers)


def test_health_swagger_and_idempotent_seed(client, database):
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/docs").status_code == 200
    assert "/tickets/{ticket_id}/refund-requests" in client.get("/openapi.json").json()["paths"]
    with database.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM orders")) == 4


def test_returns_only_own_orders_unless_staff(client):
    order = client.get("/orders/DEMO-1001", headers=ALICE)
    assert order.status_code == 200
    assert order.json()["amount_cents"] == 12990
    assert order.json()["currency"] == "CNY"
    assert client.get("/orders/DEMO-1001", headers=BOB).status_code == 404
    assert client.get("/orders/DEMO-2001", headers=BOB).status_code == 200
    assert client.get("/orders/DEMO-1001", headers=SUPPORT).status_code == 200
    assert client.get("/orders/DEMO-1001").status_code == 401
    invalid_token = {"Authorization": "Bearer invalid"}
    assert client.get("/orders/DEMO-1001", headers=invalid_token).status_code == 401


def test_demo_tokens_require_explicit_opt_in(database):
    from aftersales.api import create_app

    with TestClient(create_app(demo_auth=False)) as app:
        assert app.get("/orders/DEMO-1001", headers=ALICE).status_code == 401


def test_request_lifecycle_and_audit(client):
    ticket = open_ticket(client)
    assert ticket.status_code == 201
    ticket_id = ticket.json()["id"]
    assert ticket.json()["status"] == "open"
    response = request_refund(client, ticket_id)
    assert response.status_code == 201
    refund = response.json()
    assert refund["amount_cents"] == 12990
    assert refund["status"] == "pending_review"
    assert client.get(f"/refund-requests/{refund['id']}", headers=ALICE).json() == refund
    assert client.get(f"/refund-requests/{refund['id']}", headers=BOB).status_code == 404
    assert client.get(f"/refund-requests/{refund['id']}", headers=SUPPORT).status_code == 200
    assert client.get(f"/tickets/{ticket_id}", headers=BOB).status_code == 404
    assert client.get(f"/tickets/{ticket_id}", headers=SUPPORT).status_code == 200

    audit_path = f"/tickets/{ticket_id}/audit-events"
    assert client.get(audit_path, headers=ALICE).status_code == 403
    events = client.get(audit_path, headers=SUPPORT).json()
    assert [event["action"] for event in events] == ["ticket_created", "refund_requested"]
    assert [event["actor_id"] for event in events] == ["alice", "alice"]
    assert events[1]["refund_request_id"] == refund["id"]


def test_rejects_cross_customer_and_staff_writes(client):
    assert open_ticket(client, headers=BOB).status_code == 404
    assert open_ticket(client, headers=SUPPORT).status_code == 403
    ticket_id = open_ticket(client).json()["id"]
    assert request_refund(client, ticket_id, BOB).status_code == 404
    assert request_refund(client, ticket_id, SUPPORT).status_code == 403
    assert request_refund(client, 9999).status_code == 404


@pytest.mark.parametrize(
    ("order_id", "code"),
    [("DEMO-1002", "refund_window_expired"), ("DEMO-1003", "order_not_delivered")],
)
def test_ineligible_refund_leaves_no_refund_or_audit(client, database, order_id, code):
    ticket_id = open_ticket(client, order_id=order_id).json()["id"]
    response = request_refund(client, ticket_id)
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == code
    assert len(client.get(f"/tickets/{ticket_id}/audit-events", headers=SUPPORT).json()) == 1
    with database.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM refund_requests")) == 0


@pytest.mark.parametrize(("overdue_us", "status"), [(0, 201), (1, 409)])
def test_exact_refund_window_boundary(client, database, overdue_us, status):
    from aftersales.models import Order

    delivered_at = NOW - timedelta(days=7, microseconds=overdue_us)
    with database.begin() as connection:
        connection.execute(
            update(Order).where(Order.id == "DEMO-1001").values(delivered_at=delivered_at)
        )
    assert request_refund(client, open_ticket(client).json()["id"]).status_code == status


def test_future_delivery_is_not_eligible(client, database):
    from aftersales.models import Order

    with database.begin() as connection:
        connection.execute(
            update(Order)
            .where(Order.id == "DEMO-1001")
            .values(delivered_at=NOW + timedelta(seconds=1))
        )
    response = request_refund(client, open_ticket(client).json()["id"])
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "order_not_delivered"


def test_duplicate_refunds_across_tickets_are_rejected_even_concurrently(client, database):
    ticket_ids = [open_ticket(client).json()["id"] for _ in range(2)]
    barrier = Barrier(2, timeout=5)

    def submit(ticket_id):
        barrier.wait()
        return request_refund(client, ticket_id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = sorted(pool.map(submit, ticket_ids), key=lambda response: response.status_code)

    assert [response.status_code for response in responses] == [201, 409]
    assert responses[1].json()["detail"]["code"] == "refund_already_requested"
    with database.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM refund_requests")) == 1
        assert connection.scalar(text("SELECT count(*) FROM audit_events")) == 3


@pytest.mark.parametrize("reason", ["    ", "has\x00null"])
def test_ticket_validates_reason(client, reason):
    response = client.post(
        "/tickets", headers=ALICE, json={"order_id": "DEMO-1001", "reason": reason}
    )
    assert response.status_code == 422


def test_invalid_ids_are_rejected_before_database_queries(client):
    assert client.get("/tickets/9223372036854775808", headers=ALICE).status_code == 422
    assert client.get("/refund-requests/0", headers=ALICE).status_code == 422
    assert client.get("/orders/DEMO-1001%00", headers=ALICE).status_code == 422
    assert open_ticket(client, order_id="DEMO-1001\x00").status_code == 422


def review_refund(client, refund_id, decision="approve", reason="凭证已核实", headers=SUPPORT):
    return client.post(
        f"/refund-requests/{refund_id}/decision",
        headers=headers,
        json={"decision": decision, "reason": reason},
    )


def approve_legacy_refund(database, refund_id):
    from sqlalchemy.orm import Session

    from aftersales.auth import SUPPORT as reviewer
    from aftersales.models import RefundRequest
    from aftersales.service import decide_refund

    with Session(database) as session, session.begin():
        decide_refund(
            session, reviewer, session.get_one(RefundRequest, refund_id), "approve", "旧审批"
        )


@pytest.mark.parametrize(
    ("order_id", "reason", "intent", "route", "policy_code"),
    [
        ("DEMO-1001", "商品破损，要求退款", "refund", "refund_review", None),
        ("DEMO-1002", "要求退款", "refund", "policy_blocked", "refund_window_expired"),
        ("DEMO-1003", "要求退款", "refund", "policy_blocked", "order_not_delivered"),
        ("DEMO-1001", "想换货", "exchange", "support_queue", None),
        ("DEMO-1003", "想查物流", "logistics", "support_queue", None),
        ("DEMO-1001", "电子发票开错了", "other", "support_queue", None),
    ],
)
def test_triage_routes_and_persists(client, database, order_id, reason, intent, route, policy_code):
    ticket_id = client.post(
        "/tickets", headers=ALICE, json={"order_id": order_id, "reason": reason}
    ).json()["id"]
    path = f"/tickets/{ticket_id}/triage"
    assert client.post(path, headers=ALICE).status_code == 403
    assert client.get(path, headers=SUPPORT).status_code == 404
    response = client.post(path, headers=SUPPORT)
    assert response.status_code == 200
    triage = response.json()
    assert (triage["intent"], triage["route"], triage["policy_code"]) == (
        intent,
        route,
        policy_code,
    )
    assert triage["source"] == "rules"
    assert client.post(path, headers=SUPPORT).json() == triage
    assert client.get(path, headers=SUPPORT).json() == triage
    assert client.get(path, headers=BOB).status_code == 403
    events = client.get(f"/tickets/{ticket_id}/audit-events", headers=SUPPORT).json()
    assert [event["action"] for event in events] == ["ticket_created", "ticket_triaged"]
    with database.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM refund_requests")) == 0


def test_staff_approval_then_simulation_survives_app_restart(client, database_url):
    from aftersales.api import create_app

    ticket_id = open_ticket(client).json()["id"]
    refund_id = request_refund(client, ticket_id).json()["id"]
    base = f"/refund-requests/{refund_id}"
    assert client.post(f"{base}/execute", headers=SUPPORT).status_code == 409
    assert review_refund(client, refund_id, headers=ALICE).status_code == 403
    assert client.post(f"{base}/execute", headers=ALICE).status_code == 403
    reviewed = review_refund(client, refund_id)
    assert reviewed.status_code == 200
    assert reviewed.json()["decision"] == "approve"
    assert reviewed.json()["reason"] == "凭证已核实"
    assert reviewed.json()["reviewed_by"] == "support"
    assert review_refund(client, refund_id).json() == reviewed.json()
    assert review_refund(client, refund_id, reason="另一条理由").status_code == 409
    assert client.get(base, headers=ALICE).json()["status"] == "approved"
    assert client.get(f"{base}/execution", headers=SUPPORT).status_code == 404

    with TestClient(create_app(database_url=database_url, demo_auth=True)) as restarted:
        assert restarted.get(f"{base}/decision", headers=SUPPORT).json() == reviewed.json()
        response = restarted.post(f"{base}/execute", headers=SUPPORT)
        assert response.status_code == 200
        receipt = response.json()
        assert receipt["reference"] == f"SIM-{refund_id}"
        assert receipt["amount_cents"] == 12990
        assert receipt["currency"] == "CNY"
        assert restarted.post(f"{base}/execute", headers=SUPPORT).json() == receipt
        assert restarted.get(f"{base}/execution", headers=ALICE).json() == receipt
        assert restarted.get(f"{base}/execution", headers=BOB).status_code == 404
        assert restarted.get(base, headers=ALICE).json()["status"] == "refunded"
        events = restarted.get(f"/tickets/{ticket_id}/audit-events", headers=SUPPORT).json()
        assert [event["action"] for event in events] == [
            "ticket_created",
            "refund_requested",
            "refund_approved",
            "refund_job_queued",
            "refund_executed",
        ]


def test_rejected_request_cannot_be_approved_or_executed(client, database):
    ticket_id = open_ticket(client).json()["id"]
    refund_id = request_refund(client, ticket_id).json()["id"]
    assert review_refund(client, refund_id, "reject").status_code == 200
    assert review_refund(client, refund_id).status_code == 409
    assert client.post(f"/refund-requests/{refund_id}/execute", headers=SUPPORT).status_code == 409
    assert client.get(f"/refund-requests/{refund_id}", headers=ALICE).json()["status"] == "rejected"
    with database.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM refund_executions")) == 0


def test_concurrent_decisions_and_execution_are_atomic(client, database):
    ticket_id = open_ticket(client).json()["id"]
    refund_id = request_refund(client, ticket_id).json()["id"]
    barrier = Barrier(2, timeout=5)

    def decide(reason):
        barrier.wait()
        return review_refund(client, refund_id, reason=reason).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(decide, ["review A", "review B"])) == [200, 409]

    def execute(_):
        barrier.wait()
        return client.post(f"/refund-requests/{refund_id}/execute", headers=SUPPORT).json()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(execute, [1, 2])
    assert first["reference"] == second["reference"] == f"SIM-{refund_id}"
    with database.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM refund_decisions")) == 1
        assert connection.scalar(text("SELECT count(*) FROM refund_executions")) == 1
        assert connection.scalar(text("SELECT count(*) FROM audit_events")) == 5


@pytest.mark.parametrize(
    ("mode", "source", "intent"),
    [
        ("success", "deepseek", "logistics"),
        ("bad_json", "rules_fallback", "refund"),
        ("bad_intent", "rules_fallback", "refund"),
        ("http_429", "rules_fallback", "refund"),
        ("timeout", "rules_fallback", "refund"),
    ],
)
def test_deepseek_contract_and_fallback(database, monkeypatch, mode, source, intent):
    from aftersales.api import create_app

    def provider(request):
        assert str(request.url) == "https://api.deepseek.com/chat/completions"
        payload = json.loads(request.content)
        assert payload["model"] == "deepseek-flash"
        assert payload["response_format"] == {"type": "json_object"}
        assert request.headers["authorization"] == "Bearer test-only"
        assert payload["messages"][-1] == {"role": "user", "content": "商品有问题，要退款"}
        if mode == "timeout":
            raise httpx.ReadTimeout("fixture timeout", request=request)
        if mode == "http_429":
            return httpx.Response(429)
        reply = {
            "success": '{"intent":"logistics"}',
            "bad_json": "free-form text",
            "bad_intent": '{"intent":"approve"}',
        }[mode]
        return httpx.Response(200, json={"choices": [{"message": {"content": reply}}]})

    monkeypatch.setenv("AFTERSALES_DEEPSEEK_API_KEY", "test-only")
    monkeypatch.delenv("AFTERSALES_DEEPSEEK_MODEL", raising=False)
    with httpx.Client(transport=httpx.MockTransport(provider)) as model_client:
        monkeypatch.setattr("aftersales.language.httpx.post", model_client.post)
        with TestClient(create_app(demo_auth=True, clock=lambda: NOW)) as app:
            ticket_id = app.post(
                "/tickets",
                headers=ALICE,
                json={"order_id": "DEMO-1001", "reason": "商品有问题，要退款"},
            ).json()["id"]
            triage = app.post(f"/tickets/{ticket_id}/triage", headers=SUPPORT).json()
    assert (triage["source"], triage["intent"]) == (source, intent)
    with database.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM refund_requests")) == 0


def test_week_one_pending_request_survives_schema_upgrade(client, database):
    config = Config(ROOT / "alembic.ini")
    command.downgrade(config, "0001_initial")
    ticket_id = open_ticket(client).json()["id"]
    refund = request_refund(client, ticket_id).json()
    assert refund["status"] == "pending_review"

    command.upgrade(config, "head")
    command.check(config)
    assert review_refund(client, refund["id"]).status_code == 200
    with database.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM orders")) == 4


def test_downgrade_does_not_erase_week_two_approval(client, database):
    config = Config(ROOT / "alembic.ini")
    command.downgrade(config, "0002_refund_workflow")
    refund_id = request_refund(client, open_ticket(client).json()["id"]).json()["id"]
    approve_legacy_refund(database, refund_id)

    with pytest.raises(RuntimeError, match="Week-two records exist"):
        command.downgrade(config, "0001_initial")

    with database.connect() as connection:
        assert connection.scalar(text("SELECT version_num FROM alembic_version")) == (
            "0002_refund_workflow"
        )
        assert connection.scalar(text("SELECT count(*) FROM refund_decisions")) == 1


def test_staff_enqueues_durable_job_and_worker_executes_it(client, database):
    from aftersales.worker import run_once

    ticket = open_ticket(client).json()
    refund = request_refund(client, ticket["id"]).json()
    path = f"/refund-requests/{refund['id']}/job"

    assert client.get(path, headers=ALICE).status_code == 404
    assert client.post(path, headers=ALICE).status_code == 403
    assert client.post(path, headers=SUPPORT).status_code == 409
    assert review_refund(client, refund["id"]).status_code == 200

    first = client.post(path, headers=SUPPORT)
    assert first.status_code == 202
    assert first.json()["status"] == "queued"
    assert client.post(path, headers=SUPPORT).json() == first.json()
    assert client.get(path, headers=ALICE).json() == first.json()
    assert client.get(path, headers=BOB).status_code == 404
    assert run_once(database, clock=lambda: NOW)
    assert not run_once(database, clock=lambda: NOW)

    job = client.get(path, headers=ALICE).json()
    assert (job["status"], job["attempts"]) == ("succeeded", 1)
    receipt = client.get(f"/refund-requests/{refund['id']}/execution", headers=ALICE).json()
    assert receipt["reference"] == f"SIM-{refund['id']}"
    assert receipt["amount_cents"] == 12990
    audit = client.get(f"/tickets/{ticket['id']}/audit-events", headers=SUPPORT).json()
    assert [event["action"] for event in audit][-2:] == ["refund_job_queued", "refund_executed"]


def test_worker_retries_atomically_with_backoff(client, database, monkeypatch):
    from aftersales import worker

    refund_id = request_refund(client, open_ticket(client).json()["id"]).json()["id"]
    assert review_refund(client, refund_id).status_code == 200
    path = f"/refund-requests/{refund_id}/job"
    assert client.post(path, headers=SUPPORT).status_code == 202

    execute = worker.execute_refund

    def fail_after_execution(*args):
        execute(*args)
        raise RuntimeError("simulated transaction interruption")

    with monkeypatch.context() as patch:
        patch.setattr(worker, "execute_refund", fail_after_execution)
        assert worker.run_once(database, clock=lambda: NOW)

    retrying = client.get(path, headers=SUPPORT).json()
    assert (retrying["status"], retrying["attempts"], retrying["last_error"]) == (
        "queued",
        1,
        "execution_error",
    )
    assert client.get(f"/refund-requests/{refund_id}/execution", headers=ALICE).status_code == 404
    assert not worker.run_once(database, clock=lambda: NOW + timedelta(seconds=1))
    assert worker.run_once(database, clock=lambda: NOW + timedelta(seconds=2))
    assert client.get(path, headers=ALICE).json()["status"] == "succeeded"


def test_worker_recovers_abandoned_claim_and_rejects_stale_worker(client, database):
    from sqlalchemy.orm import Session

    from aftersales.jobs import claim_job
    from aftersales.worker import finish_claim

    refund_id = request_refund(client, open_ticket(client).json()["id"]).json()["id"]
    assert review_refund(client, refund_id).status_code == 200
    path = f"/refund-requests/{refund_id}/job"
    assert client.post(path, headers=SUPPORT).status_code == 202

    with Session(database) as session, session.begin():
        first = claim_job(session, NOW)
    assert first is not None
    assert client.get(path, headers=SUPPORT).json()["status"] == "running"
    with Session(database) as session, session.begin():
        assert claim_job(session, NOW + timedelta(seconds=29)) is None
    with Session(database) as session, session.begin():
        next_claim = claim_job(session, NOW + timedelta(seconds=30))
    assert next_claim is not None and next_claim.token != first.token
    assert not finish_claim(database, first, clock=lambda: NOW + timedelta(seconds=31))
    assert finish_claim(database, next_claim, clock=lambda: NOW + timedelta(seconds=31))
    assert client.get(path, headers=SUPPORT).json()["attempts"] == 2


def test_concurrent_workers_produce_one_receipt(client, database):
    from aftersales.worker import run_once

    ticket = open_ticket(client).json()
    refund_id = request_refund(client, ticket["id"]).json()["id"]
    approve_legacy_refund(database, refund_id)
    path = f"/refund-requests/{refund_id}/job"

    barrier = Barrier(2, timeout=5)

    def enqueue(_):
        barrier.wait()
        return client.post(path, headers=SUPPORT)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(enqueue, range(2))
    assert first.status_code == second.status_code == 202
    assert first.json() == second.json()

    def run(_):
        barrier.wait()
        return run_once(database, clock=lambda: NOW)

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(run, range(2))) == [False, True]
    with database.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM refund_executions")) == 1
        assert connection.scalar(text("SELECT count(*) FROM refund_jobs")) == 1
        assert connection.scalar(text("SELECT count(*) FROM audit_events")) == 5


def test_retry_exhaustion_requires_explicit_staff_retry(client, database, monkeypatch):
    from aftersales import worker

    refund_id = request_refund(client, open_ticket(client).json()["id"]).json()["id"]
    assert review_refund(client, refund_id).status_code == 200
    path = f"/refund-requests/{refund_id}/job"
    assert client.post(path, headers=SUPPORT).status_code == 202

    def fail(*_args):
        raise RuntimeError("persistent test failure")

    with monkeypatch.context() as patch:
        patch.setattr(worker, "send_payment", fail)
        for seconds in (0, 2, 6):
            assert worker.run_once(database, clock=lambda: NOW + timedelta(seconds=seconds))
        assert not worker.run_once(database, clock=lambda: NOW + timedelta(seconds=999))

    job = client.get(path, headers=SUPPORT).json()
    assert (job["status"], job["attempts"]) == ("failed", 3)
    assert client.post(f"{path}/retry", headers=ALICE).status_code == 403
    assert client.post(f"{path}/retry", headers=SUPPORT).status_code == 202
    assert client.post(f"{path}/retry", headers=SUPPORT).status_code == 409
    assert worker.run_once(database, clock=lambda: NOW)
    assert client.get(path, headers=SUPPORT).json()["status"] == "succeeded"


def test_last_attempt_abandoned_by_worker_becomes_failed(client, database):
    from sqlalchemy.orm import Session

    from aftersales.jobs import claim_job

    refund_id = request_refund(client, open_ticket(client).json()["id"]).json()["id"]
    assert review_refund(client, refund_id).status_code == 200
    path = f"/refund-requests/{refund_id}/job"
    assert client.post(path, headers=SUPPORT).status_code == 202

    for index in range(3):
        with Session(database) as session, session.begin():
            claim = claim_job(session, NOW + timedelta(seconds=30 * index))
            assert claim is not None and claim.attempts == index + 1
    with Session(database) as session, session.begin():
        assert claim_job(session, NOW + timedelta(seconds=90)) is None
    job = client.get(path, headers=SUPPORT).json()
    assert (job["status"], job["last_error"], job["lease_until"]) == (
        "failed",
        "lease_expired",
        None,
    )


def test_v2_approval_upgrade_and_sync_receipt_reconciliation(client, database):
    from aftersales.worker import run_once

    config = Config(ROOT / "alembic.ini")
    command.downgrade(config, "0002_refund_workflow")
    refund_id = request_refund(client, open_ticket(client).json()["id"]).json()["id"]
    approve_legacy_refund(database, refund_id)
    command.upgrade(config, "head")
    command.check(config)

    path = f"/refund-requests/{refund_id}"
    assert client.post(f"{path}/job", headers=SUPPORT).status_code == 202
    receipt = client.post(f"{path}/execute", headers=SUPPORT)
    assert receipt.status_code == 200
    assert client.get(f"{path}/job", headers=ALICE).json()["status"] == "succeeded"
    assert not run_once(database, clock=lambda: NOW)
    assert client.get(f"{path}/execution", headers=ALICE).json() == receipt.json()
    with database.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM refund_executions")) == 1


def test_postgres_claim_skips_locked_expired_job(client, database):
    from sqlalchemy.orm import Session

    from aftersales.jobs import claim_job
    from aftersales.models import RefundJob

    if database.dialect.name != "postgresql":
        pytest.skip("PostgreSQL row-lock behavior")

    refund_ids = []
    for order, headers in (("DEMO-1001", ALICE), ("DEMO-2001", BOB)):
        ticket_id = open_ticket(client, order, headers).json()["id"]
        refund_id = request_refund(client, ticket_id, headers).json()["id"]
        approve_legacy_refund(database, refund_id)
        refund_ids.append(refund_id)

    first, second = refund_ids
    assert client.post(f"/refund-requests/{first}/job", headers=SUPPORT).status_code == 202
    for seconds in (0, 30, 60):
        with Session(database) as session, session.begin():
            assert claim_job(session, NOW + timedelta(seconds=seconds)).refund_id == first
    assert client.post(f"/refund-requests/{second}/job", headers=SUPPORT).status_code == 202

    with Session(database) as worker_one, worker_one.begin():
        assert worker_one.get(RefundJob, first, with_for_update=True) is not None
        with Session(database) as worker_two, worker_two.begin():
            worker_two.execute(text("SET LOCAL lock_timeout = '500ms'"))
            claim = claim_job(worker_two, NOW + timedelta(seconds=90))
            assert claim is not None and claim.refund_id == second


def test_downgrade_preserves_pending_jobs(client, database):
    refund_id = request_refund(client, open_ticket(client).json()["id"]).json()["id"]
    assert review_refund(client, refund_id).status_code == 200
    path = f"/refund-requests/{refund_id}/job"
    assert client.post(path, headers=SUPPORT).status_code == 202

    config = Config(ROOT / "alembic.ini")
    with pytest.raises(RuntimeError, match="Refund jobs exist"):
        command.downgrade(config, "0002_refund_workflow")
    assert client.get(path, headers=ALICE).json()["status"] == "queued"


def test_concurrent_sync_winner_returns_completed_job(client, database, monkeypatch):
    from aftersales import api

    refund_id = request_refund(client, open_ticket(client).json()["id"]).json()["id"]
    approve_legacy_refund(database, refund_id)
    path = f"/refund-requests/{refund_id}"
    enqueue_started = Event()
    execution_finished = Event()
    enqueue = api.enqueue_job

    def pause_enqueue(*args):
        if not enqueue_started.is_set():
            enqueue_started.set()
            assert execution_finished.wait(5)
        return enqueue(*args)

    monkeypatch.setattr(api, "enqueue_job", pause_enqueue)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(client.post, f"{path}/job", headers=SUPPORT)
        assert enqueue_started.wait(5)
        try:
            assert client.post(f"{path}/execute", headers=SUPPORT).status_code == 200
        finally:
            execution_finished.set()
        result = pending.result(timeout=8)
        assert result.status_code == 202
        assert result.json()["status"] == "succeeded"
    assert client.get(f"{path}/job", headers=ALICE).json()["status"] == "succeeded"


def test_natural_intake_asks_for_order_then_submits(client):
    path = "/refund-intake"
    first = client.post(path, headers=ALICE, json={"message": "到货时破损，我想退款"})
    assert first.status_code == 200
    assert first.json()["missing"] == ["order_id"]
    followup = {"message": "DEMO-1001", "draft": first.json()["draft"]}
    assert client.post(path, headers=BOB, json=followup).status_code == 404
    result = client.post(path, headers=ALICE, json=followup)
    assert result.status_code == 201
    intake = result.json()
    assert intake["delivery_status"] == "delivered"
    assert intake["ticket"]["order_id"] == "DEMO-1001"
    assert "破损" in intake["ticket"]["reason"]
    assert intake["refund"]["amount_cents"] == 12990
    assert intake["refund"]["status"] == "pending_review"


def test_intake_needs_reason_and_blocks_expired_requests(client, database):
    path = "/refund-intake"
    response = client.post(path, headers=ALICE, json={"message": "订单 DEMO-1001 我想退款"})
    assert response.status_code == 200
    assert response.json()["missing"] == ["reason"]
    expired = client.post(path, headers=ALICE, json={"message": "订单 DEMO-1002 到货破损"})
    assert expired.status_code == 409
    assert expired.json()["detail"]["code"] == "refund_window_expired"
    with database.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM tickets")) == 0


def test_approval_and_enqueue_share_transaction(client, database, monkeypatch):
    from aftersales import api

    refund_id = request_refund(client, open_ticket(client).json()["id"]).json()["id"]

    def fail_enqueue(*_args):
        raise RuntimeError("queue transaction fault")

    with monkeypatch.context() as patch:
        patch.setattr(api, "enqueue_job", fail_enqueue)
        with pytest.raises(RuntimeError, match="queue transaction fault"):
            review_refund(client, refund_id)

    assert client.get(f"/refund-requests/{refund_id}", headers=ALICE).json()["status"] == (
        "pending_review"
    )
    assert review_refund(client, refund_id).status_code == 200
    assert review_refund(client, refund_id).status_code == 200
    assert (
        client.get(f"/refund-requests/{refund_id}/job", headers=ALICE).json()["status"] == "queued"
    )
    with database.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM refund_jobs")) == 1


def test_payment_commits_before_timeout_and_worker_reuses_idempotency_key(
    client, database, monkeypatch
):
    from aftersales import worker

    ticket_id = open_ticket(client).json()["id"]
    refund_id = request_refund(client, ticket_id).json()["id"]
    assert review_refund(client, refund_id).status_code == 200
    assert client.get(f"/refund-requests/{refund_id}/job", headers=SUPPORT).status_code == 200
    pay = worker.send_payment

    def timeout_after_commit(*args):
        pay(*args)
        raise TimeoutError("provider committed before response")

    with monkeypatch.context() as patch:
        patch.setattr(worker, "send_payment", timeout_after_commit)
        assert worker.run_once(database, clock=lambda: NOW)

    with database.connect() as connection:
        assert connection.scalar(text("SELECT idempotency_key FROM payment_transactions")) == (
            f"refund:{refund_id}"
        )
        assert connection.scalar(text("SELECT count(*) FROM refund_executions")) == 0
    job = client.get(f"/refund-requests/{refund_id}/job", headers=SUPPORT).json()
    assert job["status"] == "queued"
    assert job["last_error"] == "payment_timeout"
    assert worker.run_once(database, clock=lambda: NOW + timedelta(seconds=2))
    assert client.get(f"/tickets/{ticket_id}", headers=ALICE).json()["status"] == "refunded"
    with database.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM payment_transactions")) == 1
        assert connection.scalar(text("SELECT count(*) FROM refund_executions")) == 1


@pytest.mark.parametrize("stop", ["timeout", "crash", "late_commit", "receipt_error"])
def test_paid_last_attempt_can_finalize_without_a_fourth_payment_call(
    client, database, monkeypatch, stop
):
    from aftersales import worker

    ticket_id = open_ticket(client).json()["id"]
    refund_id = request_refund(client, ticket_id).json()["id"]
    assert review_refund(client, refund_id).status_code == 200
    pay = worker.send_payment
    pending_payment = []

    def timeout_before_payment(*_args):
        raise TimeoutError("provider not reached")

    with monkeypatch.context() as patch:
        patch.setattr(worker, "send_payment", timeout_before_payment)
        for seconds in (0, 2):
            assert worker.run_once(database, clock=lambda: NOW + timedelta(seconds=seconds))

        def interrupt(engine, payment):
            if stop == "late_commit":
                pending_payment.append(payment)
            else:
                key = pay(engine, payment)
                if stop == "receipt_error":
                    return key
            if stop == "timeout":
                raise TimeoutError("provider committed")
            raise SystemExit(137)

        patch.setattr(worker, "send_payment", interrupt)
        if stop in {"timeout", "receipt_error"}:
            if stop == "receipt_error":

                def fail_receipt(*_args):
                    raise RuntimeError("transient receipt write failure")

                patch.setattr(worker, "execute_refund", fail_receipt)
            assert worker.run_once(database, clock=lambda: NOW + timedelta(seconds=6))
        else:
            with pytest.raises(SystemExit, match="137"):
                worker.run_once(database, clock=lambda: NOW + timedelta(seconds=6))

    if pending_payment:
        assert not worker.run_once(database, clock=lambda: NOW + timedelta(seconds=36))
        pay(database, pending_payment[0])

    def should_not_call_provider(*_args):
        raise AssertionError("payment attempt budget already exhausted")

    monkeypatch.setattr(worker, "send_payment", should_not_call_provider)
    assert worker.run_once(database, clock=lambda: NOW + timedelta(seconds=37))
    job = client.get(f"/refund-requests/{refund_id}/job", headers=ALICE).json()
    assert (job["status"], job["attempts"]) == ("succeeded", 3)
    with database.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM payment_transactions")) == 1
        assert connection.scalar(text("SELECT count(*) FROM refund_executions")) == 1


@pytest.mark.parametrize("message", ["我想给订单DEMO-1001退款", "DEMO-1001 和 DEMO-1002，后者坏了"])
def test_intake_does_not_submit_without_a_clear_order_and_reason(client, database, message):
    response = client.post("/refund-intake", headers=ALICE, json={"message": message})
    assert response.status_code == 200
    assert response.json()["status"] == "needs_information"
    assert response.json()["question"]
    with database.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM tickets")) == 0


def test_payment_ledger_backfills_pre_upgrade_receipt(client, database):
    from sqlalchemy.orm import Session

    from aftersales.models import RefundExecution, RefundRequest

    config = Config(ROOT / "alembic.ini")
    command.downgrade(config, "0003_refund_jobs")
    ticket_id = open_ticket(client).json()["id"]
    refund_id = request_refund(client, ticket_id).json()["id"]
    approve_legacy_refund(database, refund_id)
    with Session(database) as session, session.begin():
        session.get_one(RefundRequest, refund_id).status = "refunded"
        session.add(
            RefundExecution(
                refund_request_id=refund_id,
                reference=f"SIM-{refund_id}",
                amount_cents=12990,
                currency="CNY",
                executed_by="support",
            )
        )
    command.upgrade(config, "head")
    command.check(config)

    path = f"/refund-requests/{refund_id}"
    assert client.get(f"{path}/payment", headers=ALICE).status_code == 403
    assert client.get(f"{path}/payment", headers=SUPPORT).json()["idempotency_key"] == (
        f"refund:{refund_id}"
    )
    assert client.post(f"{path}/execute", headers=SUPPORT).json()["reference"] == f"SIM-{refund_id}"
    assert client.get(f"{path}/job", headers=ALICE).status_code == 404
    assert client.get(f"/tickets/{ticket_id}", headers=ALICE).json()["status"] == "refunded"


@pytest.mark.parametrize("mode", ["valid", "hallucinated_order", "invalid_json"])
def test_natural_intake_model_uses_grounded_fields_or_falls_back(database, monkeypatch, mode):
    from aftersales.api import create_app

    message = (
        "外壳坏了，我想退款" if mode == "hallucinated_order" else "DEMO-1001的外壳坏了，我想退款"
    )
    content = {"order_id": "DEMO-1001", "reason": "外壳坏了"}

    def fake_provider(request):
        assert str(request.url) == "https://api.deepseek.com/chat/completions"
        assert json.loads(request.content)["messages"][-1]["content"] == message
        output = "invalid JSON" if mode == "invalid_json" else json.dumps(content)
        return httpx.Response(200, json={"choices": [{"message": {"content": output}}]})

    monkeypatch.setenv("AFTERSALES_DEEPSEEK_API_KEY", "test-only")
    with httpx.Client(transport=httpx.MockTransport(fake_provider)) as model_client:
        monkeypatch.setattr("aftersales.language.httpx.post", model_client.post)
        with TestClient(create_app(demo_auth=True, clock=lambda: NOW)) as app:
            response = app.post("/refund-intake", headers=ALICE, json={"message": message})
    if mode == "hallucinated_order":
        assert response.status_code == 200
        assert response.json()["missing"] == ["order_id"]
        assert response.json()["order"] is None
    else:
        assert response.status_code == 201
        assert response.json()["refund"]["amount_cents"] == 12990
        if mode == "valid":
            assert response.json()["ticket"]["reason"] == "外壳坏了"
