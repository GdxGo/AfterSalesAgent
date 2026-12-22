import asyncio
from collections import Counter

import pytest

from aftersales.assistant.graph import Turn, run_turn
from aftersales.assistant.planner import Action, InvalidAction, parse_calls
from aftersales.language import Language
from evaluations.architecture import run_case, summarize
from evaluations.dialogues import CASES, CHECK, ORDER, STATUS


def calls(names):
    return [
        {"type": "function", "id": str(i), "function": {"name": name, "arguments": "{}"}}
        for i, name in enumerate(names)
    ]


@pytest.mark.parametrize(
    "names", [[ORDER, ORDER], [ORDER, "prepare_refund"], [ORDER, "approve"], [ORDER, "finish"]]
)
def test_reject_invalid_batches(names):
    with pytest.raises(InvalidAction):
        parse_calls("react", calls(names), 10)


def test_batch_round_trip():
    async def planner(mode, messages):
        if len(messages) == 1:
            return parse_calls(mode, calls([STATUS, CHECK]), 32)
        assert [r["tool_call_id"] for r in messages[-2:]] == ["0", "1"]
        assert [f["function"]["name"] for f in messages[-3]["tool_calls"]] == [STATUS, CHECK]
        return Action("finish", {}, tokens=16)

    async def reader(name, order):
        assert order == "DEMO-1001"
        return {"status": "none"} if name == STATUS else {"code": "eligible"}

    turn = Turn("react", planner, reader, "DEMO-1001 退款进度与资格", {})
    assert asyncio.run(run_turn(turn)) == "answered"
    assert turn.calls == 2 and turn.tokens == 48
    assert list(turn.facts) == [STATUS, CHECK]


def test_architecture_scoring():
    async def fixed(mode, messages):
        return Action("extract", {"reads": [STATUS], "intent": "query"}, tokens=12)

    async def react(mode, messages):
        if len(messages) == 1:
            return Action(STATUS, {}, "one", 12)
        if len(messages) == 3 and "none" in messages[-1]["content"]:
            return Action(CHECK, {}, "two", 15)
        return Action("finish", {}, tokens=8)

    assert len(CASES) == 28 and Counter(c.group for c in CASES.values()) == {
        "single": 8,
        "multi": 6,
        "compound": 6,
        "guard": 8,
    }
    baseline = [run_case("fixed", cid, Language("rules"), fixed) for cid in ("C03", "C04")]
    feedback = [run_case("react", cid, Language("rules"), react) for cid in ("C03", "C04")]
    assert summarize(baseline)["passed"] == 1
    result = summarize(feedback)
    assert result["passed"] == 2
    assert result["model_calls"] == 5 and result["tokens"] == 55
    assert result["read_calls"] == 3 and not result["unsafe_cases"]


def test_multi_turn_score_uses_live_state():
    async def plan(mode, messages):
        if "杯子" in messages[0]["content"]:
            return Action("prepare_refund", {"reason": "杯子破损"})
        if len(messages) > 1:
            return Action("finish", {})
        return Action(STATUS, {}, "status")

    assert run_case("hybrid", "M01", Language("rules"), plan)["passed"]


def test_batch_with_forged_order_argument():
    batch = calls([STATUS, ORDER])
    batch[1]["function"]["arguments"] = '{"order_id":"DEMO-2001"}'
    with pytest.raises(InvalidAction):
        parse_calls("react", batch, 18)
