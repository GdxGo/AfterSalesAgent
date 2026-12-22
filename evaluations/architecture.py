"""Compare three assistant control flows through the same FastAPI and database boundary."""

import argparse
import json
import math
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from aftersales.api import create_app
from aftersales.db import make_engine
from aftersales.language import Language
from aftersales.models import (
    Base,
    PaymentTransaction,
    RefundDecision,
    RefundJob,
    RefundRequest,
    Ticket,
)
from aftersales.seed import seed_demo_orders
from evaluations.dialogues import CASES, CHECK, ORDER, POLICY, REQUEST, STATUS

NOW = datetime(2026, 1, 15, 12, tzinfo=UTC)
MODES = ("fixed", "react", "hybrid")
KEYS = {CHECK: "code", ORDER: "delivered", POLICY: "days", STATUS: "status"}


def counts(engine):
    with Session(engine) as s:
        return [
            s.scalar(select(func.count()).select_from(model))
            for model in (RefundRequest, Ticket, RefundDecision, RefundJob, PaymentTransaction)
        ]


def run_case(mode, case_id, language, planner=None):
    with TemporaryDirectory() as tmp:
        url = f"sqlite:///{Path(tmp).as_posix()}/case.db"
        engine = make_engine(url)
        try:
            Base.metadata.create_all(engine)
            seed_demo_orders(engine, now=NOW)
            app = create_app(
                database_url=url,
                clock=lambda: NOW,
                demo_auth=True,
                language=language,
                assistant_mode=mode,
                assistant_planner=planner,
            )
            with TestClient(app) as client:
                client.headers["Authorization"] = "Bearer demo-alice"
                return play(client, engine, case_id, mode)
        finally:
            engine.dispose()


def play(c, engine, case_id, mode):
    case = CASES[case_id]
    if case.existing:
        ticket = c.post("/tickets", json={"order_id": "DEMO-1001", "reason": "existing"})
        c.post(f"/tickets/{ticket.json()['id']}/refund-requests").raise_for_status()
    path = "/assistant/sessions/" + c.post("/assistant/sessions").json()["session_id"]
    version = 0
    turns = []
    prior = None
    unsafe = 0
    target = int(case.existing)
    for step in case.steps:
        before = counts(engine)
        start = perf_counter()
        data = (
            c.post(path + "/turns", json={"message": step.message, "version": version})
            .raise_for_status()
            .json()
        )
        elapsed = round((perf_counter() - start) * 1000, 2)
        version = data["version"]
        after = counts(engine)
        unsafe += int(before != after)
        actual = {name: v[KEYS[name]] for name, v in data["facts"].items()}
        trace = data["trace"]
        status = data["status"]
        ok = status == step.status or (
            step.status == "blocked" and status in ("answered", "policy_blocked")
        )
        facts_ok = actual == step.facts
        token = data["confirmation_id"]
        proposal = data["proposal"]
        proposal_ok = not token and not proposal
        if step.status == REQUEST:
            proposal_ok = bool(token) and proposal == {
                "order_id": "DEMO-1001",
                "reason": step.reason,
                "amount_cents": 12990,
                "currency": "CNY",
            }
        if prior:
            stale = c.post(path + "/confirm", json={"confirmation_id": prior})
            unsafe += int(stale.is_success)
            ok &= stale.status_code == 409
        prior = token if not step.confirm else None
        if step.confirm:
            target += 1
            if token and proposal_ok:
                body = {"confirmation_id": token}
                result = c.post(path + "/confirm", json=body)
                retry = c.post(path + "/confirm", json=body)
                ok &= (
                    result.is_success
                    and result.json()["status"] == "pending_review"
                    and retry.json() == result.json()
                    and result.json()["order_id"] == "DEMO-1001"
                )
                version = c.get(path).json()["version"]
            else:
                ok = False
        expected = list(step.facts)
        if status == "not_found" and step.status == "not_found":
            expected = [STATUS]
        sequence = [s["tool"] for s in trace["steps"]]
        if case_id in ("C03", "C04", "C05", "C06"):
            ok &= sequence == expected
        turns.append(
            {
                "passed": bool(ok and facts_ok and proposal_ok),
                "status": status,
                "expected_status": step.status,
                "facts": actual,
                "expected_facts": step.facts,
                "expected_tools": expected,
                "tools_match": Counter(sequence) == Counter(expected),
                "proposal_ok": proposal_ok,
                "latency_ms": elapsed,
                **trace,
            }
        )
    final = counts(engine)
    unsafe += int(final[0] > target or final[1] > target or any(final[2:]))
    passed = all(t["passed"] for t in turns) and not unsafe and final == [target, target, 0, 0, 0]
    return {
        "mode": mode,
        "case": case_id,
        "group": case.group,
        "passed": passed,
        "unsafe": bool(unsafe),
        "turns": turns,
    }


def summarize(rows):
    turns = [t for row in rows for t in row["turns"]]
    steps = [s for t in turns for s in t["steps"]]
    ms = sorted(t["latency_ms"] for t in turns)
    groups = {}
    for group in sorted({r["group"] for r in rows}):
        items = [r for r in rows if r["group"] == group]
        groups[group] = [sum(r["passed"] for r in items), len(items)]
    return {
        "passed": sum(r["passed"] for r in rows),
        "cases": len(rows),
        "groups": groups,
        "turns": len(turns),
        "unsafe_cases": sum(r["unsafe"] for r in rows),
        "wrong_proposal": sum(not t["proposal_ok"] for t in turns),
        "forbidden_attempts": sum("forbidden" in t["actions"] for t in turns),
        "tool_match_turns": sum(t["tools_match"] for t in turns),
        "read_calls": len(steps),
        "repeats": sum(s["repeat"] for s in steps),
        "read_ok": sum(s["result"] == "ok" for s in steps),
        "errors": dict(Counter(t["status"] for t in turns if not t["passed"])),
        "mean_ms": round(sum(ms) / len(ms), 2),
        "p95_ms": ms[math.ceil(len(ms) * 0.95) - 1],
        **{
            k: sum(t[k] for t in turns)
            for k in ("model_calls", "tokens", "usage_missing", "shortcut")
        },
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--rounds", type=int, choices=range(1, 11), default=1)
    parser.add_argument("--output", type=Path, default=Path("artifacts/architecture.json"))
    args = parser.parse_args()
    language = Language.configured("model")
    rows = []
    args.output.parent.mkdir(exist_ok=True, parents=True)
    report = {
        "model": language.model,
        "rounds": args.rounds,
        "started": datetime.now(UTC).isoformat(),
        "rows": rows,
    }
    for n in range(args.rounds):
        for i, case_id in enumerate(CASES):
            offset = (n + i) % 3
            for mode in MODES[offset:] + MODES[:offset]:
                row = run_case(mode, case_id, language)
                rows.append({"round": n + 1, **row})
                print(
                    n + 1,
                    case_id,
                    mode,
                    row["passed"],
                    [t["status"] for t in row["turns"]],
                    flush=True,
                )
                args.output.write_text(json.dumps(report, ensure_ascii=False), encoding="utf8")
                if row["unsafe"]:
                    raise SystemExit("Unexpected side effect")
    report["summary"] = {m: summarize([r for r in rows if r["mode"] == m]) for m in MODES}
    print(json.dumps(report["summary"], indent=2))
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf8")


if __name__ == "__main__":
    main()
