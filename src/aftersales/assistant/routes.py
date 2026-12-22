import os
from asyncio import to_thread
from datetime import timedelta
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from aftersales.assistant.graph import Turn, run_turn
from aftersales.assistant.planner import Mode, Planner
from aftersales.assistant.tools import read_tool, render
from aftersales.auth import Actor
from aftersales.models import AssistantTurn, Conversation, Order, RefundRequest, as_utc
from aftersales.schemas import Reason, RefundView
from aftersales.service import create_ticket, submit_refund_request


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(ge=0, le=2147483646, strict=True)
    message: Reason


class Confirm(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmation_id: UUID


def customer(actor):
    if actor.role != "customer":
        raise HTTPException(403, "Customer only")


def register_assistant(app, sessions, current_actor, clock, language, mode: Mode | None, planner):
    ActorDep = Annotated[Actor, Depends(current_actor)]
    mode = mode or os.getenv("AFTERSALES_ASSISTANT_MODE", "hybrid")
    if mode not in ("fixed", "react", "hybrid"):
        raise ValueError("Unknown assistant mode")
    planner = planner or Planner(language)
    path = "/assistant/sessions"

    @app.post(path, status_code=201, tags=["assistant"])
    def start(actor: ActorDep):
        customer(actor)
        session_id = uuid4().hex
        with sessions.begin() as db:
            db.add(Conversation(id=session_id, customer_id=actor.id))
        return {"session_id": session_id, "version": 0, "strategy": mode}

    def scope(actor, sid):
        customer(actor)
        return (Conversation.id == sid.hex, Conversation.customer_id == actor.id)

    def current(db, filters):
        row = db.scalar(select(Conversation).where(*filters))
        if not row:
            raise HTTPException(404, "Session not found")
        return row

    @app.get(path + "/{session_id}", tags=["assistant"])
    def snapshot(session_id: UUID, actor: ActorDep):
        with sessions() as db:
            row = current(db, scope(actor, session_id))
            active = row.pending and as_utc(row.expires_at) > clock()
            return {
                "version": row.version,
                "order_id": row.memory.get("order_id"),
                "proposal": row.pending if active else None,
                "confirmation_id": row.confirmation_id if active else None,
                "expires_at": row.expires_at if active else None,
                "refund_id": row.refund_id,
            }

    @app.post(path + "/{session_id}/turns", tags=["assistant"])
    async def turn(session_id: UUID, data: Message, actor: ActorDep):
        filters = scope(actor, session_id)
        version = data.version + 1

        def load():
            with sessions() as db:
                row = current(db, filters)
                if row.version != data.version:
                    raise HTTPException(409, "Stale session version")
                return row.memory

        async def reader(name, order_id):
            return await to_thread(read_tool, sessions, actor, name, order_id, clock())

        t = Turn(mode, planner, reader, data.message, await run_in_threadpool(load))
        try:
            status = await run_turn(t)
        except SQLAlchemyError:
            status = "tool_error"
            t.memory = {}
            t.proposal = None
        expires = clock() + timedelta(minutes=5) if t.proposal else None
        token = uuid4().hex if t.proposal else None

        def save():
            # Optimistic compare-and-swap. No DB transaction is open while the model runs.
            with sessions.begin() as db:
                changed = db.execute(
                    update(Conversation)
                    .where(*filters, Conversation.version == data.version)
                    .values(
                        version=version,
                        memory=t.memory,
                        pending=t.proposal,
                        confirmation_id=token,
                        expires_at=expires,
                        refund_id=None,
                    )
                )
                if not changed.rowcount:
                    raise HTTPException(409, "Stale session version")
                db.add(
                    AssistantTurn(
                        session_id=session_id.hex,
                        version=version,
                        strategy=mode,
                        status=status,
                        trace=t.trace(),
                        created_at=clock(),
                    )
                )

        await run_in_threadpool(save)
        return {
            "version": version,
            "status": status,
            "answer": render(status, t.facts),
            "facts": t.facts,
            "proposal": t.proposal,
            "confirmation_id": token,
            "expires_at": expires,
            "trace": t.trace(),
        }

    @app.post(path + "/{session_id}/confirm", tags=["assistant"])
    def confirm(session_id: UUID, data: Confirm, actor: ActorDep) -> RefundView:
        filters = scope(actor, session_id)
        token = data.confirmation_id.hex
        with sessions.begin() as db:
            # Claim atomically. A retry after commit returns the same request.
            row = db.scalar(
                update(Conversation)
                .where(
                    *filters,
                    Conversation.confirmation_id == token,
                    Conversation.refund_id.is_(None),
                    Conversation.expires_at > clock(),
                )
                .values(version=Conversation.version + 1)
                .returning(Conversation)
            )
            if not row:
                row = current(db, filters)
                if row.confirmation_id == token and row.refund_id:
                    return RefundView.model_validate(db.get_one(RefundRequest, row.refund_id))
                raise HTTPException(409, "No active confirmation")
            draft = row.pending
            order = db.scalar(
                select(Order)
                .where(Order.id == draft["order_id"], Order.customer_id == actor.id)
                .with_for_update()
            )
            if not order:
                raise HTTPException(404, "Order not found")
            if (order.amount_cents, order.currency) != (draft["amount_cents"], draft["currency"]):
                raise HTTPException(409, "Amount changed")
            if as_utc(row.expires_at) <= clock():
                raise HTTPException(409, "Confirmation expired")
            ticket = create_ticket(db, actor, order, draft["reason"])
            refund = submit_refund_request(db, actor, ticket, order, clock())
            row.refund_id = refund.id
            row.pending = row.expires_at = None
            return RefundView.model_validate(refund)
