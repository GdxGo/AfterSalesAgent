"""Audit saved architecture runs offline without a provider key or a database."""

import argparse
import json
from collections import Counter
from itertools import product
from pathlib import Path

from evaluations.architecture import MODES, summarize
from evaluations.dialogues import CASES


def extra_only(row):
    """Secondary metric. Only forgive extra reads on a single-turn, read-only task."""
    if row["unsafe"] or row["passed"] or len(row["turns"]) != 1:
        return False
    step = CASES[row["case"]].steps[0]
    turn = row["turns"][0]
    if step.status not in ("answered", "blocked") or step.confirm or not turn["proposal_ok"]:
        return False
    valid = ("answered", "policy_blocked") if step.status == "blocked" else ("answered",)
    return (
        turn["status"] in valid
        and step.facts.items() < turn["facts"].items()
        and all(s["result"] == "ok" for s in turn["steps"])
    )


def audit(report):
    rows = report["rows"]
    keys = Counter((r["round"], r["case"], r["mode"]) for r in rows)
    expected = Counter(product(range(1, report["rounds"] + 1), CASES, MODES))
    if keys != expected:
        raise ValueError("Incomplete or duplicate runs")
    results = {}
    for mode in MODES:
        group = [r for r in rows if r["mode"] == mode]
        summary = summarize(group)
        if report["summary"][mode] != summary:
            raise ValueError("Stored summary differs from recorded turns")
        for row in group:
            case = CASES[row["case"]]
            if (
                row["group"] != case.group
                or len(row["turns"]) != len(case.steps)
                or any(
                    step.facts != turn["expected_facts"] or step.status != turn["expected_status"]
                    for step, turn in zip(case.steps, row["turns"], strict=True)
                )
            ):
                raise ValueError("Scenario definition changed")
        results[mode] = {
            **summary,
            "allow_extra_reads": summary["passed"] + sum(extra_only(r) for r in group),
            "failed": [f"{r['round']}/{r['case']}" for r in group if not r["passed"]],
            "per_round": [
                sum(r["passed"] for r in group if r["round"] == n)
                for n in range(1, report["rounds"] + 1)
            ],
        }
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    print(json.dumps(audit(json.loads(args.report.read_text(encoding="utf8"))), indent=2))


if __name__ == "__main__":
    main()
