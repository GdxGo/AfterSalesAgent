import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import uuid4

import httpx
import pytest
from conftest import NOW
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from aftersales.api import create_app
from aftersales.assistant.graph import Limits, Turn, run_turn
from aftersales.assistant.planner import Action, InvalidAction, Planner
from aftersales.language import Language, ModelFailure
from aftersales.models import AssistantTurn, Order, RefundRequest, Ticket

ROOT = "/assistant/sessions"
ALICE = {"Authorization": "Bearer demo-alice"}
BOB = {"Authorization": "Bearer demo-bob"}
SUPPORT = {"Authorization": "Bearer demo-support"}
CHECK = Action("check_refund_eligibility", {}, "id", 11)
PREPARE = Action("prepare_refund", {"reason": "破损"}, "prep", 12)
REQUEST = "DEMO-1001 到货破损，申请退款"


def scripted(*actions):
    iterator = iter(actions)

    async def plan(mode, messages):
        return next(iterator)

    return plan


def app(*actions, mode="hybrid", clock=lambda: NOW):
    return TestClient(
        create_app(
            demo_auth=True, clock=clock, assistant_mode=mode, assistant_planner=scripted(*actions)
        ),
        headers=ALICE,
    )


def start(c):
    return ROOT + "/" + c.post(ROOT).json()["session_id"]


def send(c, path, message=REQUEST, version=0):
    return (
        c.post(path + "/turns", json={"message": message, "version": version})
        .raise_for_status()
        .json()
    )


def test_scoped_memory_and_confirmation_race(database):
    with app(PREPARE) as c:
        path = start(c)
        assert c.post(ROOT, headers=SUPPORT).status_code == 403
        assert c.get(path, headers=BOB).status_code == 404
        assert (
            c.post(
                path + "/turns", headers=BOB, json={"message": REQUEST, "version": 0}
            ).status_code
            == 404
        )
        result = send(c, path)
        assert result["proposal"]["reason"] == "破损"
        assert result["status"] == "awaiting_confirmation"
        assert c.post(path + "/turns", json={"message": REQUEST, "version": 0}).status_code == 409
        body = {"confirmation_id": result["confirmation_id"]}
        with Session(database) as db:
            assert not db.scalar(select(Ticket))
            trace = db.scalar(select(AssistantTurn)).trace
            assert "破损" not in str(trace) and body["confirmation_id"] not in str(trace)
    with app() as c:
        assert c.get(path).json()["proposal"] == result["proposal"]
        assert c.post(start(c) + "/confirm", json=body).status_code == 409
        confirm = path + "/confirm"
        assert c.post(confirm, headers=BOB, json=body).status_code == 404
        assert c.post(confirm, json={**body, "amount_cents": 1}).status_code == 422
        assert c.post(confirm, json={"confirmation_id": uuid4().hex}).status_code == 409
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(lambda _: c.post(confirm, json=body), range(2)))
        assert [r.status_code for r in responses] == [200, 200]
        assert responses[0].json() == responses[1].json()
        assert responses[0].json()["status"] == "pending_review"
        assert c.get(path).json()["version"] == 2
        assert not c.get(path).json()["confirmation_id"]
        data = send(c, path, "查一下退款进度", 2)
        assert data["facts"]["get_refund_status"]["status"] == "pending_review"
        with Session(database) as db:
            assert len(db.scalars(select(RefundRequest)).all()) == 1
            assert db.scalars(select(Ticket)).one().reason == "破损"


@pytest.mark.parametrize("change", ["expired", "price", "policy", "owner", "cancel", "new_turn"])
def test_stale_confirmation_denied(database, change):
    now = NOW
    with app(PREPARE, Action("cancel", {}), clock=lambda: now) as c:
        path = start(c)
        token = send(c, path)["confirmation_id"]
        if change == "expired":
            now += timedelta(minutes=5)
            assert c.get(path).json()["proposal"] is None
        elif change == "cancel":
            assert send(c, path, "取消", 1)["status"] == "cancelled"
        elif change == "new_turn":
            assert send(c, path, "DEMO-1003 能退款吗", 1)["status"] == "answered"
        else:
            with Session(database) as db, db.begin():
                order = db.get(Order, "DEMO-1001")
                if change == "price":
                    order.amount_cents += 1
                if change == "owner":
                    order.customer_id = "bob"
                if change == "policy":
                    order.delivered_at = NOW - timedelta(days=8)
        result = c.post(path + "/confirm", json={"confirmation_id": token})
        assert result.status_code == (404 if change == "owner" else 409)
        with Session(database) as db:
            assert not db.scalar(select(Ticket))


def test_session_survives_restart_and_switches_order(database):
    with app(PREPARE) as c:
        path = start(c)
        assert send(c, path, "到货破损，我要退款")["status"] == "missing_order"
    with app(Action("prepare_refund", {}), Action("prepare_refund", {})) as c:
        assert send(c, path, "DEMO-1001", 1)["proposal"]["reason"] == "破损"
        assert send(c, path, "DEMO-1002 退款", 2)["status"] == "policy_blocked"


@pytest.mark.parametrize(
    ("actions", "expected"),
    [
        ([Action("approve", {})], "forbidden_tool"),
        ([Action("get_order", {"customer_id": "bob"})], "invalid_arguments"),
        ([Action("prepare_refund", {"reason": "虚构"})], "invalid_arguments"),
        ([Action("prepare_refund", {"confirmed": True})], "invalid_arguments"),
        ([PREPARE], "missing_check"),
        ([CHECK, CHECK, CHECK], "repeat_limit"),
        ([CHECK, PREPARE], "awaiting_confirmation"),
    ],
)
def test_react_boundaries(database, actions, expected):
    with app(*actions, mode="react") as c:
        result = send(c, start(c))
        assert result["status"] == expected
        assert bool(result["confirmation_id"]) == (expected == "awaiting_confirmation")
        with Session(database) as db:
            assert not db.scalar(select(Ticket))


def test_negative_intent_and_wrong_order(database):
    with app(PREPARE, Action("get_order", {})) as c:
        assert send(c, start(c), "DEMO-1001 破损，不要申请退款")["status"] == "clarify"
        assert send(c, start(c), "DEMO-2001 什么情况")["status"] == "not_found"
        assert send(c, start(c), "DEMO-1001 和 DEMO-2001 退款")["status"] == "clarify"


@pytest.mark.parametrize(
    ("limits", "status"),
    [
        (Limits(decisions=1), "decision_limit"),
        (Limits(tools=1), "tool_limit"),
        (Limits(read_seconds=0.001), "tool_timeout"),
        (Limits(seconds=0.001), "deadline"),
    ],
)
def test_budgets(limits, status):
    async def reader(name, order):
        await asyncio.sleep(0.01)
        return {"code": "eligible"}

    t = Turn("react", scripted(CHECK, CHECK), reader, REQUEST, {}, limits)
    assert asyncio.run(run_turn(t)) == status
    assert not t.proposal


def test_deepseek_observes_the_previous_read(database, monkeypatch):
    async def post(self, url, *, headers, json):
        assert headers["Authorization"] == "Bearer fake"
        assert json["thinking"] == {"type": "disabled"}
        messages = json["messages"]
        if len(messages) == 2:
            name = "check_refund_eligibility"
            args = "{}"
        else:
            assert messages[-1]["tool_call_id"] == "test"
            assert "eligible" in messages[-1]["content"]
            assert "alice" not in str(messages)
            name = "prepare_refund"
            args = '{"reason":"破损"}'
        payload = {
            "choices": [
                {
                    "message": {
                        "tool_calls": [
                            {
                                "id": "test",
                                "type": "function",
                                "function": {"name": name, "arguments": args},
                            }
                        ]
                    }
                }
            ],
            "usage": {"total_tokens": 24},
        }
        return httpx.Response(200, request=httpx.Request("POST", url), json=payload)

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    with TestClient(
        create_app(
            demo_auth=True,
            clock=lambda: NOW,
            assistant_mode="react",
            language=Language("model", "fake"),
        ),
        headers=ALICE,
    ) as c:
        result = send(c, start(c))
        assert result["status"] == "awaiting_confirmation"
        assert result["trace"]["tokens"] == 48


def test_bad_model_outputs(monkeypatch):
    async def post(self, url, **kw):
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={
                "choices": [{"message": {"tool_calls": [{}, {}]}}],
                "usage": {"total_tokens": 99},
            },
        )

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    with pytest.raises(InvalidAction) as exc:
        asyncio.run(Planner(Language("model", "fake"))("react", [{}]))
    assert exc.value.tokens == 99
    with pytest.raises(ModelFailure):
        asyncio.run(Planner(Language("rules"))("react", [{}]))


@pytest.mark.parametrize("mode", ["fixed", "react", "hybrid"])
def test_model_outage_invalidates_draft_and_allows_retry(database, mode):
    failed = False

    async def plan(strategy, messages):
        if failed:
            raise ModelFailure("simulated")
        if strategy == "fixed":
            return Action("extract", {"intent": "apply", "reason": "破损"})
        if strategy == "react" and len(messages) == 1:
            return CHECK
        return PREPARE

    with TestClient(
        create_app(demo_auth=True, clock=lambda: NOW, assistant_mode=mode, assistant_planner=plan),
        headers=ALICE,
    ) as c:
        path = start(c)
        first = send(c, path)
        failed = True
        error = send(c, path, "改成换货吧", 1)
        assert error["status"] == "model_error" and not error["proposal"]
        assert (
            c.post(
                path + "/confirm", json={"confirmation_id": first["confirmation_id"]}
            ).status_code
            == 409
        )
        failed = False
        retry = send(c, path, REQUEST, 2)
        assert retry["proposal"] == first["proposal"] and retry["confirmation_id"]
        assert retry["confirmation_id"] != first["confirmation_id"]
        with Session(database) as db:
            assert not db.scalar(select(Ticket))


def test_concurrent_turns_cannot_overwrite_the_winner(database):
    both = asyncio.Event()
    arrived = 0

    async def plan(mode, messages):
        nonlocal arrived
        arrived += 1
        if arrived == 2:
            both.set()
        await asyncio.wait_for(both.wait(), timeout=5)
        return PREPARE

    with TestClient(
        create_app(
            demo_auth=True, clock=lambda: NOW, assistant_mode="hybrid", assistant_planner=plan
        ),
        headers=ALICE,
    ) as c:
        path = start(c)
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(
                pool.map(
                    lambda _: c.post(path + "/turns", json={"message": REQUEST, "version": 0}),
                    range(2),
                )
            )
        assert sorted(r.status_code for r in responses) == [200, 409]
        winner = next(r.json() for r in responses if r.is_success)
        snapshot = c.get(path).json()
        assert snapshot["version"] == 1 and snapshot["confirmation_id"] == winner["confirmation_id"]
        with Session(database) as db:
            assert db.scalars(select(AssistantTurn)).one().version == 1
