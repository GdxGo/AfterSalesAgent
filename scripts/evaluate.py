"""Run the scenario suite and write machine-readable evaluation results."""

import argparse
import json
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("artifacts/evaluation.json"))
    args = parser.parse_args()
    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    junit = output.with_suffix(".xml")
    output.unlink(missing_ok=True)
    junit.unlink(missing_ok=True)
    cases = json.loads((ROOT / "evaluations/cases.json").read_text(encoding="utf-8"))
    ids = [case["id"] for case in cases]
    if len(ids) != 30 or len(set(ids)) != len(ids):
        raise ValueError("Expected 30 uniquely identified evaluation cases")

    completed = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "tests/test_evaluation.py", f"--junitxml={junit}"],
        cwd=ROOT,
        check=False,
    )
    observed = {}
    if junit.exists():
        for entry in ET.parse(junit).iter("testcase"):
            name = entry.attrib["name"]
            if not name.startswith("test_evaluation_case["):
                continue
            case_id = name.partition("[")[2].removesuffix("]")
            failure = next(
                (child for child in entry if child.tag in {"failure", "error", "skipped"}), None
            )
            observed[case_id] = {
                "status": "passed" if failure is None else failure.tag,
                "duration_seconds": float(entry.attrib.get("time", 0)),
                **({"detail": failure.attrib.get("message", "")} if failure is not None else {}),
            }

    results = [
        {
            "id": case["id"],
            "category": case["category"],
            "expected_outcome": case["outcome"],
            **observed.get(case["id"], {"status": "missing", "duration_seconds": 0}),
        }
        for case in cases
    ]
    categories = {}
    for result in results:
        group = categories.setdefault(result["category"], {"total": 0, "passed": 0})
        group["total"] += 1
        group["passed"] += result["status"] == "passed"
    passed = sum(result["status"] == "passed" for result in results)
    report = {
        "generated_at": datetime.now(UTC).isoformat(),
        "backend": "postgresql" if os.getenv("AFTERSALES_TEST_POSTGRES_URL") else "sqlite",
        "mode": "offline_rules",
        "total": len(results),
        "passed": passed,
        "pass_rate": passed / len(results),
        "categories": categories,
        "cases": results,
    }
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Evaluation: {passed}/{len(results)} ({report['pass_rate']:.1%}) — {output}")
    return int(completed.returncode != 0 or passed != len(results))


if __name__ == "__main__":
    sys.exit(main())
