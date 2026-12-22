import asyncio
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from time import monotonic
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from pydantic import ValidationError

from aftersales.assistant.planner import (
    READS,
    TOOLS,
    Action,
    Arguments,
    InvalidAction,
    Mode,
    Slots,
    encode,
    observation,
)
from aftersales.assistant.tools import resolve, simple_query
from aftersales.intake import REFUND_ACTION
from aftersales.language import ModelFailure

CHECK = "check_refund_eligibility"
PREPARE = "prepare_refund"
NO_APPLY = re.compile(
    r"不(?:想|要|用|需要|打算|再)?(?:提交|申请|办理|退款|退钱)|别提交|仅查|只查|换货|取消"
)


@dataclass(frozen=True)
class Limits:
    decisions: int = 8
    tools: int = 6
    repeats: int = 2
    seconds: float = 30
    read_seconds: float = 5


@dataclass
class Turn:
    mode: Mode
    planner: Callable
    reader: Callable
    message: str
    memory: dict
    limits: Limits = Limits()
    facts: dict = field(default_factory=dict)
    events: list = field(default_factory=list)
    messages: list = field(default_factory=list)
    calls: int = 0
    tokens: int = 0
    usage_missing: int = 0
    proposal: dict | None = None
    shortcut: bool = False
    actions: list = field(default_factory=list)

    def trace(self):
        return {
            "steps": self.events,
            "actions": self.actions,
            "model_calls": self.calls,
            "tokens": self.tokens,
            "usage_missing": self.usage_missing,
            "shortcut": self.shortcut,
        }


class State(TypedDict, total=False):
    queue: list[Action]
    status: str


def fixed_plan(args):
    slots = Slots.model_validate(args)
    plan = [Action(name, {}) for name in READS if name in slots.reads]
    if slots.intent == "apply":
        plan.append(Action(PREPARE, {"reason": slots.reason}))
    elif slots.intent != "query":
        plan.append(Action(slots.intent, {}))
    return plan or [Action("clarify", {})]


async def decide(state: State, runtime: Runtime[Turn]):
    t = runtime.context
    if t.mode == "hybrid" and not t.calls:
        simple = simple_query(t.message, t.memory)
        if simple:
            t.shortcut = True
            return {"queue": [simple]}
    if t.calls >= t.limits.decisions:
        return {"status": "decision_limit"}
    t.calls += 1
    try:
        action = await t.planner(t.mode, t.messages)
        if type(action.tokens) is int and action.tokens >= 0:
            t.tokens += action.tokens
        else:
            t.usage_missing += 1
        if t.mode == "fixed":
            if action.name != "extract":
                raise InvalidAction()
            return {"queue": fixed_plan(action.args)}
        return {"queue": [action]}
    except InvalidAction as exc:
        if type(exc.tokens) is int:
            t.tokens += exc.tokens
        else:
            t.usage_missing += 1
        return {"status": "invalid_action"}
    except ValidationError:
        return {"status": "invalid_action"}
    except ModelFailure:
        t.usage_missing += 1
        return {"status": "model_error"}


def finish(t):
    return {"status": "answered" if t.facts else "clarify"}


async def read(t: Turn, action: Action):
    name = action.name
    if len(t.events) >= t.limits.tools:
        return "tool_limit"
    count = sum(step["tool"] == name for step in t.events)
    if count >= t.limits.repeats:
        return "repeat_limit"
    event = {"tool": name, "repeat": bool(count), "result": "interrupted"}
    t.events.append(event)
    started = monotonic()
    try:
        async with asyncio.timeout(t.limits.read_seconds):
            result = await t.reader(name, t.memory.get("order_id"))
    except TimeoutError:
        result = {"error": "tool_timeout"}
    finally:
        event["latency_ms"] = round((monotonic() - started) * 1000, 2)
    event["result"] = result.get("error", "ok")
    if "error" in result:
        return result["error"]
    t.facts[name] = result
    return None


async def act(state: State, runtime: Runtime[Turn]):
    t = runtime.context
    action, *rest = state["queue"]
    name = action.name
    t.actions.append(name if name in TOOLS else "forbidden")
    if name not in TOOLS:
        return {"status": "forbidden_tool"}
    if name != PREPARE and action.args:
        return {"status": "invalid_arguments"}
    if name == "finish":
        return finish(t)
    if name in ("clarify", "cancel", "handoff"):
        return {"status": "cancelled" if name == "cancel" else name}
    if name == PREPARE:
        return {"status": await prepare(t, action)}
    actions = (action, *action.additional)
    for i, item in enumerate(actions):
        if i:
            t.actions.append(item.name)
        error = await read(t, item)
        if error:
            if error == "missing_order":
                t.memory["missing_read"] = item.name
            return {"status": error}
    if action.call_id:
        t.messages.extend(observation(actions, t.facts))
    if not rest and (t.mode == "fixed" or t.shortcut):
        return finish(t)
    return {"queue": rest}


async def prepare(t, action):
    try:
        reason = Arguments.model_validate(action.args).reason or t.memory.get("reason")
    except ValidationError:
        return "invalid_arguments"
    if NO_APPLY.search(t.message):
        return "clarify"
    if reason and (
        reason not in t.message
        and reason != t.memory.get("reason")
        or REFUND_ACTION.fullmatch(reason)
    ):
        return "invalid_arguments"
    t.memory.update(applying=True, reason=reason)
    if not t.memory["order_id"]:
        return "missing_order"
    if CHECK not in t.facts:
        if t.mode == "react":
            return "missing_check"
        error = await read(t, Action(CHECK, {}))
        if error:
            return error
    result = t.facts[CHECK]
    if result["code"] != "eligible":
        return "policy_blocked"
    if not reason:
        return "missing_reason"
    t.proposal = {
        "order_id": t.memory["order_id"],
        "reason": reason,
        "amount_cents": result["amount_cents"],
        "currency": result["currency"],
    }
    return "awaiting_confirmation"


def route(state: State):
    if state.get("status"):
        return END
    return "act" if state.get("queue") else "decide"


def build_graph():
    graph = StateGraph(State, context_schema=Turn)
    graph.add_node("decide", decide)
    graph.add_node("act", act)
    graph.add_edge(START, "decide")
    for node in ("decide", "act"):
        graph.add_conditional_edges(node, route, ["decide", "act", END])
    return graph.compile()


GRAPH = build_graph()


async def run_turn(t: Turn):
    context = resolve(t.message, t.memory)
    if context is None:
        t.memory = {}
        return "clarify"
    t.memory = context
    t.messages = [{"role": "user", "content": encode({"context": context, "message": t.message})}]
    try:
        async with asyncio.timeout(t.limits.seconds):
            result = await GRAPH.ainvoke({"queue": []}, context=t)
        status = result["status"]
    except TimeoutError:
        status = "deadline"
    if status not in ("missing_order", "missing_reason"):
        t.memory = (
            {"order_id": context["order_id"]} if status not in ("not_found", "cancelled") else {}
        )
    if status != "awaiting_confirmation":
        t.proposal = None
    return status
