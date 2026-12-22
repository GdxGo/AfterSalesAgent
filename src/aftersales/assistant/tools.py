import re
from datetime import datetime

from sqlalchemy import select

from aftersales.assistant.planner import Action
from aftersales.auth import Actor
from aftersales.intake import BARE_ORDER, ORDER, mentioned_order, order_code
from aftersales.models import Order, RefundRequest, as_utc
from aftersales.service import REFUND_WINDOW, refund_policy


def resolve(message, memory):
    codes = {mentioned_order(m) for m in ORDER.finditer(message)}
    if BARE_ORDER.fullmatch(message):
        codes.add(order_code(message))
    if len(codes) > 1:
        return None
    order = next(iter(codes), memory.get("order_id"))
    if memory.get("order_id") and memory["order_id"] != order:
        memory = {}
    return {**memory, "order_id": order}


def simple_query(message, context):
    """Only route unambiguous, single-purpose reads. Never infer consent."""
    if context.get("applying"):
        return None
    text = ORDER.sub("", message).strip(" \t，。,?？")
    for name, pattern in (
        ("get_policy", r"(?:请问)?退款(?:政策|规则)(?:是什么)?"),
        ("get_refund_status", r"(?:查(?:询|一下)?|看看)?退款(?:进度|状态)"),
        ("get_order", r"(?:查询|查一下)?(?:订单)?(?:金额|签收状态|签收情况)"),
        ("check_refund_eligibility", r"(?:现在)?(?:可以|能)退款吗"),
    ):
        if re.fullmatch(pattern, text):
            return Action(name, {})
    return None


def read_tool(sessions, actor: Actor, name: str, order_id: str | None, now: datetime):
    if name == "get_policy":
        return {"days": REFUND_WINDOW.days}
    if not order_id:
        return {"error": "missing_order"}
    with sessions() as session:
        order = session.scalar(
            select(Order).where(Order.id == order_id, Order.customer_id == actor.id)
        )
        if not order:
            return {"error": "not_found"}
        if name == "get_order":
            return {
                "amount_cents": order.amount_cents,
                "currency": order.currency,
                "delivered": bool(order.delivered_at and as_utc(order.delivered_at) <= now),
            }
        existing = session.scalar(select(RefundRequest).where(RefundRequest.order_id == order.id))
        if name == "get_refund_status":
            return {"status": existing.status if existing else "none"}
        if name == "check_refund_eligibility":
            code = (
                "refund_already_requested" if existing else refund_policy(order.delivered_at, now)
            )
            return {
                "code": code or "eligible",
                "amount_cents": order.amount_cents,
                "currency": order.currency,
            }
        raise ValueError("Unknown tool")


def render(status, facts):
    lines = []
    for name, result in facts.items():
        if name == "get_order":
            delivered = "已签收" if result["delivered"] else "未签收"
            lines.append(
                f"订单金额 {result['amount_cents'] / 100:.2f} {result['currency']}，{delivered}。"
            )
        elif name == "get_policy":
            lines.append(
                f"签收后 {result['days']} 天内可申请全额退款，同一订单限一次，需客服审核。"
            )
        elif name == "get_refund_status":
            labels = {
                "pending_review": "待审核",
                "approved": "已批准",
                "rejected": "已拒绝",
                "refunded": "已退款",
                "none": "暂无退款申请",
            }
            lines.append(f"退款进度为{labels[result['status']]}。")
        else:
            lines.append(
                {
                    "eligible": "当前符合退款条件。",
                    "order_not_delivered": "订单尚未签收。",
                    "refund_window_expired": "已超过退款时限。",
                    "refund_already_requested": "该订单已有退款申请。",
                }[result["code"]]
            )
    lines.append(
        {
            "answered": "",
            "policy_blocked": "无法新建申请。",
            "awaiting_confirmation": "请核对订单、金额及原因，确认后才会提交客服审核。",
            "missing_reason": "请补充退款原因。",
            "missing_order": "请补充订单号。",
            "clarify": "请明确一笔订单及需要办理的事项。",
            "cancelled": "已清除本会话的草稿，已提交的申请不受影响。",
            "not_found": "未找到该订单。",
            "handoff": "请联系人工客服处理。",
        }.get(status, "本次未能完成操作，请重试或联系人工客服。")
    )
    return "".join(lines)
