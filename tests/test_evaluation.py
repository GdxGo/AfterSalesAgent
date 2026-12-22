import json

import pytest
from conftest import ROOT

from evaluations.scenarios import exercise_refund

CASES = json.loads((ROOT / "evaluations" / "cases.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", CASES, ids=[item["id"] for item in CASES])
def test_evaluation_case(case, client, database):
    exercise_refund(case, client, database, {})
