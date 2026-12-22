"""Run a real isolated Docker Compose refund acceptance test with fault injection."""

import argparse
import json
import os
import shutil
import socket
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import httpx

ROOT = Path(__file__).resolve().parents[1]
DOCKER = shutil.which("docker") or r"C:\Program Files\Docker\Docker\resources\bin\docker.exe"
INJECT = """
import os
from aftersales import worker
from aftersales.db import get_database_url, make_engine
original = worker.send_payment
def fault(engine, payment):
    key = original(engine, payment)
    print(f"Provider committed {key}", flush=True)
    if MODE == "crash":
        os._exit(137)
    raise TimeoutError("Injected response loss")
worker.send_payment = fault
assert worker.run_once(make_engine(get_database_url()))
"""


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("artifacts/compose-smoke.json"))
    args = parser.parse_args()
    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    project = f"aftersales-smoke-{uuid4().hex[:10]}"
    port = free_port()
    env = dict(
        os.environ,
        AFTERSALES_DEEPSEEK_API_KEY="",
        AFTERSALES_ASSISTANT_MODE="hybrid",
        AFTERSALES_HTTP_PORT=str(port),
    )
    report = {"generated_at": datetime.now(UTC).isoformat(), "status": "failed", "steps": []}

    def run(*arguments, expected=0):
        result = subprocess.run(
            [DOCKER, "compose", "-f", str(ROOT / "compose.yaml"), "-p", project, *arguments],
            cwd=ROOT,
            env=env,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=300,
            check=False,
        )
        if result.returncode != expected:
            raise RuntimeError(
                f"Compose {arguments[0]} exit {result.returncode}\n{result.stderr[-4000:]}"
            )
        return result.stdout.strip()

    def record(label, evidence):
        report["steps"].append({"label": label, "evidence": evidence})
        print(f"PASS {label}", flush=True)

    with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=5, trust_env=False) as client:

        def api(path, expected, actor=None, *, method="GET", body=None):
            headers = {"Authorization": f"Bearer demo-{actor}"} if actor else None
            response = client.request(method, path, headers=headers, json=body)
            if response.status_code != expected:
                raise AssertionError(f"{method} {path}: {response.status_code} {response.text}")
            return (
                response.json()
                if "application/json" in response.headers.get("content-type", "")
                else None
            )

        def wait_api():
            deadline = time.monotonic() + 35
            while time.monotonic() < deadline:
                try:
                    if api("/health", 200)["status"] == "ok":
                        return
                except (httpx.HTTPError, AssertionError):
                    pass
                time.sleep(0.5)
            raise RuntimeError("API did not become ready")

        def payment_count():
            return run(
                "exec",
                "-T",
                "db",
                "psql",
                "-X",
                "-U",
                "aftersales",
                "-d",
                "aftersales",
                "-tA",
                "-c",
                "SELECT count(*) FROM payment_transactions",
            )

        try:
            print(f"Building isolated Compose project {project}", flush=True)
            run("config", "-q")
            run("up", "--build", "-d", "--wait", "--wait-timeout", "75")
            wait_api()
            spec = api("/openapi.json", 200)
            api("/docs", 200)
            revision = run(
                "exec",
                "-T",
                "db",
                "psql",
                "-X",
                "-U",
                "aftersales",
                "-d",
                "aftersales",
                "-tA",
                "-c",
                "SELECT version_num FROM alembic_version",
            )
            assert revision == "0005_conversations"
            record(
                "services_ready",
                {"version": spec["info"]["version"], "migration": revision, "docs_http": 200},
            )

            run("stop", "worker")
            chat = api("/assistant/sessions", 201, "alice", method="POST")
            chat_path = "/assistant/sessions/" + chat["session_id"]
            turn = api(
                chat_path + "/turns",
                200,
                "alice",
                method="POST",
                body={"version": 0, "message": "DEMO-1001 能退款吗？"},
            )
            assert turn["facts"]["check_refund_eligibility"]["code"] == "eligible"
            assert turn["trace"]["model_calls"] == 0 and not turn["confirmation_id"]
            api(chat_path, 404, "bob")
            question = api(
                "/refund-intake",
                200,
                "alice",
                method="POST",
                body={"message": "到货时破损，我想退款"},
            )
            assert question["missing"] == ["order_id"]
            record("clarification", {"question": question["question"], "draft": question["draft"]})
            continuation = {"message": "DEMO-1001", "draft": question["draft"]}
            api("/refund-intake", 404, "bob", method="POST", body=continuation)
            expired = api(
                "/refund-intake",
                409,
                "alice",
                method="POST",
                body={"message": "订单 DEMO-1002 到货破损"},
            )
            assert expired["detail"]["code"] == "refund_window_expired"
            result = api("/refund-intake", 201, "alice", method="POST", body=continuation)
            assert (
                result["delivery_status"] == "delivered"
                and result["refund"]["amount_cents"] == 12990
            )
            refund_id, ticket_id = result["refund"]["id"], result["ticket"]["id"]
            path = f"/refund-requests/{refund_id}"
            record(
                "authorization_and_submission",
                {
                    "other_customer_http": 404,
                    "expired_http": 409,
                    "ticket_id": ticket_id,
                    "refund_id": refund_id,
                    "order_id": result["ticket"]["order_id"],
                    "amount_cents": result["refund"]["amount_cents"],
                    "status": result["refund"]["status"],
                },
            )

            decision = {"decision": "approve", "reason": "凭证已核实"}
            api(f"{path}/decision", 403, "alice", method="POST", body=decision)
            first = api(f"{path}/decision", 200, "support", method="POST", body=decision)
            second = api(f"{path}/decision", 200, "support", method="POST", body=decision)
            queued = api(f"{path}/job", 200, "alice")
            assert first == second and queued["status"] == "queued" and queued["attempts"] == 0
            record(
                "approval",
                {
                    "customer_approval_http": 403,
                    "same_decision": first == second,
                    "job_status": queued["status"],
                    "attempts": queued["attempts"],
                },
            )

            timeout_output = run(
                "run",
                "--rm",
                "--no-deps",
                "-T",
                "worker",
                "python",
                "-c",
                "MODE='timeout'\n" + INJECT,
            )
            before = api(f"{path}/payment", 200, "support")
            api(f"{path}/execution", 404, "alice")
            retry = api(f"{path}/job", 200, "alice")
            assert (
                retry["status"] == "queued"
                and retry["last_error"] == "payment_timeout"
                and retry["attempts"] == 1
            )
            assert payment_count() == "1"
            record(
                "response_timeout",
                {
                    "provider": timeout_output,
                    "payment_key": before["idempotency_key"],
                    "payments": 1,
                    "receipt_http": 404,
                    "job_status": retry["status"],
                    "last_error": retry["last_error"],
                },
            )

            time.sleep(3)
            crash_output = run(
                "run",
                "--rm",
                "--no-deps",
                "-T",
                "worker",
                "python",
                "-c",
                "MODE='crash'\n" + INJECT,
                expected=137,
            )
            running = api(f"{path}/job", 200, "alice")
            assert (
                running["status"] == "running"
                and running["attempts"] == 2
                and payment_count() == "1"
            )
            record(
                "worker_crash",
                {
                    "provider": crash_output,
                    "exit_code": 137,
                    "job_status": running["status"],
                    "attempts": running["attempts"],
                    "payments": 1,
                },
            )

            database_before = run("ps", "-q", "db")
            run("down")
            run("up", "--no-build", "-d", "--wait", "--wait-timeout", "60")
            wait_api()
            assert database_before != run("ps", "-q", "db")
            snapshot = api(chat_path, 200, "alice")
            assert snapshot["version"] == 1 and snapshot["order_id"] == "DEMO-1001"
            assert not snapshot["confirmation_id"]
            record("assistant_recovered", {"version": snapshot["version"], "model_calls": 0})
            deadline = time.monotonic() + 50
            while time.monotonic() < deadline:
                job = api(f"{path}/job", 200, "alice")
                if job["status"] == "succeeded":
                    break
                if job["status"] == "failed":
                    raise RuntimeError(str(job))
                time.sleep(0.5)
            assert job["status"] == "succeeded" and job["attempts"] == 3
            payment = api(f"{path}/payment", 200, "support")
            receipt = api(f"{path}/execution", 200, "alice")
            ticket = api(f"/tickets/{ticket_id}", 200, "alice")
            audit = api(f"/tickets/{ticket_id}/audit-events", 200, "support")
            assert (
                payment == before
                and receipt["amount_cents"] == 12990
                and ticket["status"] == "refunded"
            )
            actions = [item["action"] for item in audit]
            assert actions == [
                "ticket_created",
                "refund_requested",
                "refund_approved",
                "refund_job_queued",
                "refund_executed",
            ]
            counts = run(
                "exec",
                "-T",
                "db",
                "psql",
                "-X",
                "-U",
                "aftersales",
                "-d",
                "aftersales",
                "-tA",
                "-c",
                "SELECT (SELECT count(*) FROM refund_decisions), "
                "(SELECT count(*) FROM refund_jobs), (SELECT count(*) FROM payment_transactions), "
                "(SELECT count(*) FROM refund_executions)",
            )
            assert counts == "1|1|1|1"
            record(
                "recovered",
                {
                    "database_recreated": True,
                    "attempts": job["attempts"],
                    "status": job["status"],
                    "ticket_status": ticket["status"],
                    "receipt": receipt["reference"],
                    "amount_cents": receipt["amount_cents"],
                    "payment_key": payment["idempotency_key"],
                    "counts": counts,
                    "audit": actions,
                },
            )
            report["status"] = "passed"
        except Exception as error:
            report["error"] = str(error)
            raise
        finally:
            # This randomly named Compose project and its volume are disposable test resources.
            try:
                run("down", "--volumes", "--remove-orphans")
                report["cleanup"] = "passed"
            except Exception as cleanup_error:
                report["cleanup"] = "failed"
                report["cleanup_error"] = str(cleanup_error)
                if report["status"] == "passed":
                    report["status"] = "failed"
                    raise
            finally:
                output.write_text(
                    json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )


if __name__ == "__main__":
    main()
