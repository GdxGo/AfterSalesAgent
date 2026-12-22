"""Compare the same ticket scenarios under rules, strict DeepSeek or hybrid extraction."""

import argparse
import json
import math
import os
import shutil
from collections import Counter
from datetime import UTC, datetime
from itertools import zip_longest
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from aftersales.api import create_app
from aftersales.db import make_engine
from aftersales.language import Language, ModelFailure
from aftersales.seed import seed_demo_orders
from evaluations.scenarios import NOW, exercise_refund

ROOT = Path(__file__).resolve().parents[1]
STRATEGIES = ("rules", "model", "hybrid")
STOP_STATUSES = {401, 402, 403, 429}
LABELS = ("refund", "exchange", "logistics", "other")


def cases(limit=None):
    refunds = json.loads((ROOT / "evaluations/cases.json").read_text(encoding="utf-8"))
    intents = json.loads((ROOT / "evaluations/intents.json").read_text(encoding="utf-8"))
    ids = [c["id"] for c in refunds + intents]
    if len(ids) != len(set(ids)) or any(c["intent"] not in LABELS for c in intents):
        raise ValueError("Invalid labels or duplicate case IDs")
    # Round-robin by class so the first four tickets cover all intents.
    groups = [[c for c in intents if c["intent"] == label] for label in LABELS]
    intents = [c for batch in zip_longest(*groups) for c in batch if c]
    return refunds[:limit] + intents[:limit]


def blank_database(path):
    url = f"sqlite:///{path.as_posix()}"
    with patch.dict(os.environ, AFTERSALES_DATABASE_URL=url):
        command.upgrade(Config(ROOT / "alembic.ini"), "head")
    engine = make_engine(url)
    try:
        seed_demo_orders(engine, now=NOW)
    finally:
        engine.dispose()


def exercise_intent(case, client, result):
    response = client.post(
        "/tickets",
        headers={"Authorization": "Bearer demo-alice"},
        json={"order_id": "DEMO-1001", "reason": case["text"]},
    )
    assert response.status_code == 201
    response = client.post(
        f"/tickets/{response.json()['id']}/triage", headers={"Authorization": "Bearer demo-support"}
    )
    result["http_status"] = response.status_code
    assert response.status_code == 200
    data = response.json()
    result.update(predicted=data["intent"], source=data["source"])
    if data["intent"] != case["intent"]:
        result["failure"] = "intent_mismatch"
        return False
    assert data["route"] == ("refund_review" if case["intent"] == "refund" else "support_queue")
    return True


def evaluate_one(case, language, template):
    db = template.with_name("case.db")
    shutil.copyfile(template, db)
    url = f"sqlite:///{db.as_posix()}"
    engine = make_engine(url)
    result = {
        "id": case["id"],
        "task": "triage" if "intent" in case else "intake",
        "expected": case.get("intent", case.get("outcome")),
        "passed": False,
    }
    for field, metric in (
        ("order", "order_correct"),
        ("reason", "reason_hit"),
        ("missing", "missing_correct"),
    ):
        if field in case:
            result[metric] = False
    try:
        app = create_app(database_url=url, demo_auth=True, clock=lambda: NOW, language=language)
        with TestClient(app) as client:
            start = perf_counter()
            try:
                if "intent" in case:
                    result["passed"] = exercise_intent(case, client, result)
                else:
                    exercise_refund(case, client, engine, result)
                    result["passed"] = True
            except ModelFailure as error:
                result["failure"] = f"model:{error}"
            except AssertionError as error:
                tb = error.__traceback__
                while tb.tb_next:
                    tb = tb.tb_next
                result["failure"] = f"{tb.tb_frame.f_code.co_name}:{tb.tb_lineno}"
            result["duration_ms"] = round((perf_counter() - start) * 1000, 2)
    finally:
        engine.dispose()
    return result


def rate(values):
    return {
        "correct": sum(values),
        "total": len(values),
        "rate": round(sum(values) / len(values), 4) if values else None,
    }


def summarize(rows):
    intents = [r for r in rows if r["task"] == "triage"]
    refunds = [r for r in rows if r["task"] == "intake"]
    calls = [event for r in rows for event in r["calls"]]
    ms = sorted(c["latency_ms"] for c in calls)
    actual = Counter(r["expected"] for r in intents)
    predicted = Counter(r.get("predicted") for r in intents)
    hits = Counter(r["expected"] for r in intents if r.get("predicted") == r["expected"])
    f1 = [2 * hits[k] / (actual[k] + predicted[k]) for k in LABELS if actual[k]]
    known = [c["tokens"] for c in calls if c["tokens"] is not None]
    return {
        "refund_scenarios": rate([r["passed"] for r in refunds]),
        "intent_confusion": {
            label: dict(
                Counter(
                    r.get("predicted", "no_prediction") for r in intents if r["expected"] == label
                )
            )
            for label in LABELS
        },
        "intent_accuracy": rate([r.get("predicted") == r["expected"] for r in intents]),
        "intent_macro_f1": round(sum(f1) / len(f1), 4) if len(f1) == len(LABELS) else None,
        **{
            name: rate([r[name] for r in refunds if name in r])
            for name in ("order_correct", "reason_hit", "missing_correct")
        },
        "call_count": len(calls),
        "fallback_rate": round(sum(c["fallback"] for c in calls) / len(calls), 4)
        if calls
        else None,
        "model_errors": sum("error" in c for c in calls),
        "fallbacks": sum(c["fallback"] for c in calls),
        "cases_without_calls": sum(not r["calls"] for r in rows),
        "passes_with_fallback": sum(
            r["passed"] and any(c["fallback"] for c in r["calls"]) for r in rows
        ),
        "reported_tokens": sum(known) if known else None,
        "calls_with_usage": len(known),
        "model_p95_ms": ms[math.ceil(len(ms) * 0.95) - 1] if ms else None,
    }


def run_strategy(strategy, selected, template):
    events = []
    language = Language.configured(strategy, events.append)
    rows = []
    stop_status = None
    for case in selected:
        events.clear()
        result = evaluate_one(case, language, template)
        result["calls"] = list(events)
        rows.append(result)
        stop_status = next(
            (e["http_status"] for e in events if e.get("http_status") in STOP_STATUSES), None
        )
        if stop_status:
            break
    return {
        "strategy": strategy,
        "stop_http_status": stop_status,
        "model": language.model if strategy != "rules" else None,
        "complete": len(rows) == len(selected),
        "summary": summarize(rows),
        "cases": rows,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--strategy", choices=(*STRATEGIES, "all"), default="rules")
    parser.add_argument("--live", action="store_true", help="Allow billable DeepSeek requests")
    parser.add_argument("--limit", type=int, help="Maximum cases per task")
    parser.add_argument("--output", type=Path, default=ROOT / "artifacts" / "comparison.json")
    args = parser.parse_args(argv)
    if not __debug__:
        parser.error("Assertions are required. Do not run with -O")
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    strategies = STRATEGIES if args.strategy == "all" else (args.strategy,)
    if args.strategy != "rules":
        if not args.live:
            parser.error("Model comparisons require --live")
        if not os.getenv("AFTERSALES_DEEPSEEK_API_KEY", "").strip():
            parser.error("Set AFTERSALES_DEEPSEEK_API_KEY before running live comparisons")
    selected = cases(args.limit)
    report = {
        "generated_at": datetime.now(UTC).isoformat(),
        "backend": "sqlite",
        "requested": list(strategies),
        "cases_per_strategy": len(selected),
        "results": [],
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    failed = False
    with TemporaryDirectory() as folder:
        template = Path(folder) / "seed.db"
        blank_database(template)
        for strategy in strategies:
            result = run_strategy(strategy, selected, template)
            report["results"].append(result)
            summary = result["summary"]
            failed |= not result["complete"] or bool(summary["model_errors"])
            failed |= any(
                not r["passed"] and r.get("failure") != "intent_mismatch" for r in result["cases"]
            )
            print(strategy, json.dumps(summary))
            args.output.write_text(
                json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )
            if result["stop_http_status"]:
                break
    print("Report:", args.output)
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
