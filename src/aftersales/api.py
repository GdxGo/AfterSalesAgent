from collections.abc import Callable, Iterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Path, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from aftersales.agent import build_triage_graph
from aftersales.assistant.planner import Mode
from aftersales.assistant.routes import register_assistant
from aftersales.auth import Actor, authenticator, demo_auth_enabled
from aftersales.db import get_database_url, make_engine
from aftersales.intake import build_intake_graph
from aftersales.jobs import complete_existing_job, enqueue_job, retry_job
from aftersales.language import Language
from aftersales.models import (
    AuditEvent,
    Order,
    PaymentTransaction,
    RefundDecision,
    RefundExecution,
    RefundJob,
    RefundRequest,
    Ticket,
    TicketTriage,
    as_utc,
    utc_now,
)
from aftersales.payments import payment_key, prepare_payment, send_payment
from aftersales.schemas import (
    NO_NULL_CHARACTERS,
    ORDER_ID_MAX_LENGTH,
    AuditEventView,
    OrderView,
    PaymentView,
    RefundDecisionInput,
    RefundDecisionView,
    RefundExecutionView,
    RefundIntakeInput,
    RefundIntakeView,
    RefundJobView,
    RefundView,
    TicketInput,
    TicketView,
    TriageView,
)
from aftersales.service import (
    RefundConflict,
    create_ticket,
    decide_refund,
    execute_refund,
    save_triage,
    submit_refund_request,
)

ResourceId = Annotated[int, Path(ge=1, le=2_147_483_647)]
OrderId = Annotated[str, Path(max_length=ORDER_ID_MAX_LENGTH, pattern=NO_NULL_CHARACTERS)]


def require_role(actor: Actor, role: str) -> None:
    if actor.role != role:
        raise HTTPException(403, "Insufficient permissions")


def visible_order(session: Session, actor: Actor, order_id: str) -> Order:
    order = session.get(Order, order_id)
    if order is None or (actor.role == "customer" and order.customer_id != actor.id):
        raise HTTPException(404, "Order not found")
    return order


def visible_ticket(session: Session, actor: Actor, ticket_id: int) -> tuple[Ticket, Order]:
    ticket = session.get(Ticket, ticket_id)
    if ticket is not None:
        order = session.get(Order, ticket.order_id)
        if order is not None and (actor.role == "staff" or order.customer_id == actor.id):
            return ticket, order
    raise HTTPException(404, "Ticket not found")


def visible_refund(session: Session, actor: Actor, refund_id: int) -> RefundRequest:
    refund = session.get(RefundRequest, refund_id)
    if refund is not None:
        order = session.get(Order, refund.order_id)
        if order is not None and (actor.role == "staff" or order.customer_id == actor.id):
            return refund
    raise HTTPException(404, "Refund request not found")


def create_app(
    *,
    database_url: str | None = None,
    demo_auth: bool | None = None,
    clock: Callable[[], datetime] = utc_now,
    language: Language | None = None,
    assistant_mode: Mode | None = None,
    assistant_planner: Callable | None = None,
) -> FastAPI:
    engine = make_engine(database_url or get_database_url())
    sessions = sessionmaker(engine)
    triage_graph = build_triage_graph(language)
    intake_graph = build_intake_graph(language)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        try:
            yield
        finally:
            engine.dispose()

    def get_session() -> Iterator[Session]:
        with sessions() as session:
            yield session

    current_actor = authenticator(demo_auth_enabled() if demo_auth is None else demo_auth)
    ActorDep = Annotated[Actor, Depends(current_actor)]
    SessionDep = Annotated[Session, Depends(get_session)]
    app = FastAPI(title="After Sales Agent API", version="0.4.0", lifespan=lifespan)

    @app.exception_handler(RefundConflict)
    async def handle_refund_conflict(_request: Request, exc: RefundConflict) -> JSONResponse:
        return JSONResponse(
            status_code=409, content={"detail": {"code": exc.code, "message": str(exc)}}
        )

    @app.get("/health", tags=["system"])
    def health(session: SessionDep) -> dict[str, str]:
        try:
            session.execute(text("SELECT 1"))
        except SQLAlchemyError as exc:
            raise HTTPException(503, "Database unavailable") from exc
        return {"status": "ok"}

    @app.get("/orders/{order_id}", tags=["orders"])
    def get_order(order_id: OrderId, actor: ActorDep, session: SessionDep) -> OrderView:
        return OrderView.model_validate(visible_order(session, actor, order_id))

    @app.post("/tickets", tags=["tickets"], status_code=201)
    def open_ticket(data: TicketInput, actor: ActorDep, session: SessionDep) -> TicketView:
        require_role(actor, "customer")
        with session.begin():
            order = visible_order(session, actor, data.order_id)
            ticket = create_ticket(session, actor, order, data.reason)
            result = TicketView.model_validate(ticket)
        return result

    @app.post("/refund-intake", tags=["refunds"], responses={201: {"model": RefundIntakeView}})
    def intake_refund(
        data: RefundIntakeInput, response: Response, actor: ActorDep, session: SessionDep
    ) -> RefundIntakeView:
        require_role(actor, "customer")

        def lookup_order(order_id: str) -> OrderView:
            with sessions() as lookup_session:
                return OrderView.model_validate(visible_order(lookup_session, actor, order_id))

        state = intake_graph.invoke(
            {"message": data.message, "draft": data.draft}, context={"lookup_order": lookup_order}
        )
        draft = state["draft"]
        order_view = state.get("order")
        now = clock()
        delivery = None
        if order_view is not None:
            delivered = order_view.delivered_at
            delivery = (
                "delivered"
                if delivered is not None and as_utc(delivered) <= now
                else "not_delivered"
            )
        if state["missing"]:
            return RefundIntakeView(
                status="needs_information",
                draft=draft,
                missing=state["missing"],
                question=state["question"],
                order=order_view,
                delivery_status=delivery,
            )

        assert draft.order_id is not None and draft.reason is not None
        with session.begin():
            order = visible_order(session, actor, draft.order_id)
            ticket = create_ticket(session, actor, order, draft.reason)
            refund = submit_refund_request(session, actor, ticket, order, now)
            result = RefundIntakeView(
                status="submitted",
                draft=draft,
                missing=[],
                order=order_view,
                delivery_status=delivery,
                ticket=TicketView.model_validate(ticket),
                refund=RefundView.model_validate(refund),
            )
        response.status_code = 201
        return result

    @app.get("/tickets/{ticket_id}", tags=["tickets"])
    def get_ticket(ticket_id: ResourceId, actor: ActorDep, session: SessionDep) -> TicketView:
        ticket, _ = visible_ticket(session, actor, ticket_id)
        return TicketView.model_validate(ticket)

    @app.post("/tickets/{ticket_id}/triage", tags=["triage"])
    def triage_ticket(ticket_id: ResourceId, actor: ActorDep, session: SessionDep) -> TriageView:
        require_role(actor, "staff")
        with session.begin():
            ticket, order = visible_ticket(session, actor, ticket_id)
            existing = session.get(TicketTriage, ticket_id)
            if existing is not None:
                return TriageView.model_validate(existing)
            reason, delivered_at = ticket.reason, order.delivered_at

        # Release the database transaction before potentially calling an external model.
        state = triage_graph.invoke(
            {"reason": reason, "delivered_at": delivered_at, "now": clock()}
        )
        proposed = TicketTriage(
            ticket_id=ticket_id,
            intent=state["intent"],
            route=state["route"],
            policy_code=state["policy_code"],
            source=state["source"],
        )
        with session.begin():
            return TriageView.model_validate(save_triage(session, actor, proposed))

    @app.get("/tickets/{ticket_id}/triage", tags=["triage"])
    def get_triage(ticket_id: ResourceId, actor: ActorDep, session: SessionDep) -> TriageView:
        require_role(actor, "staff")
        visible_ticket(session, actor, ticket_id)
        triage = session.get(TicketTriage, ticket_id)
        if triage is None:
            raise HTTPException(404, "Ticket has not been triaged")
        return TriageView.model_validate(triage)

    @app.post("/tickets/{ticket_id}/refund-requests", tags=["refunds"], status_code=201)
    def request_refund(ticket_id: ResourceId, actor: ActorDep, session: SessionDep) -> RefundView:
        require_role(actor, "customer")
        with session.begin():
            ticket, order = visible_ticket(session, actor, ticket_id)
            refund = submit_refund_request(session, actor, ticket, order, clock())
            return RefundView.model_validate(refund)

    @app.get("/refund-requests/{refund_id}", tags=["refunds"])
    def get_refund(refund_id: ResourceId, actor: ActorDep, session: SessionDep) -> RefundView:
        return RefundView.model_validate(visible_refund(session, actor, refund_id))

    @app.post("/refund-requests/{refund_id}/decision", tags=["refunds"])
    def review_refund(
        refund_id: ResourceId, data: RefundDecisionInput, actor: ActorDep, session: SessionDep
    ) -> RefundDecisionView:
        require_role(actor, "staff")
        with session.begin():
            refund = visible_refund(session, actor, refund_id)
            decision, created = decide_refund(session, actor, refund, data.decision, data.reason)
            if created and decision.decision == "approve":
                enqueue_job(session, actor, refund, clock())
            return RefundDecisionView.model_validate(decision)

    @app.get("/refund-requests/{refund_id}/decision", tags=["refunds"])
    def get_decision(
        refund_id: ResourceId, actor: ActorDep, session: SessionDep
    ) -> RefundDecisionView:
        require_role(actor, "staff")
        visible_refund(session, actor, refund_id)
        decision = session.get(RefundDecision, refund_id)
        if decision is None:
            raise HTTPException(404, "Refund has not been reviewed")
        return RefundDecisionView.model_validate(decision)

    @app.post("/refund-requests/{refund_id}/execute", tags=["refunds"])
    def simulate_refund(
        refund_id: ResourceId, actor: ActorDep, session: SessionDep
    ) -> RefundExecutionView:
        require_role(actor, "staff")
        with session.begin():
            refund = visible_refund(session, actor, refund_id)
            payment = prepare_payment(session, refund)
            if refund.status == "approved":
                # Explicitly executing a legacy approval also gives it a recovery path.
                enqueue_job(session, actor, refund, clock())
        confirmed_key = send_payment(engine, payment)
        with session.begin():
            refund = visible_refund(session, actor, refund_id)
            complete_existing_job(session, refund.id, clock())
            receipt = execute_refund(session, actor, refund, confirmed_key)
            return RefundExecutionView.model_validate(receipt)

    @app.get("/refund-requests/{refund_id}/payment", tags=["refunds"])
    def get_payment(refund_id: ResourceId, actor: ActorDep, session: SessionDep) -> PaymentView:
        require_role(actor, "staff")
        visible_refund(session, actor, refund_id)
        payment = session.get(PaymentTransaction, payment_key(refund_id))
        if payment is None:
            raise HTTPException(404, "Simulated payment has not been committed")
        return PaymentView.model_validate(payment)

    @app.get("/refund-requests/{refund_id}/execution", tags=["refunds"])
    def get_execution(
        refund_id: ResourceId, actor: ActorDep, session: SessionDep
    ) -> RefundExecutionView:
        visible_refund(session, actor, refund_id)
        receipt = session.get(RefundExecution, refund_id)
        if receipt is None:
            raise HTTPException(404, "Refund has not been executed")
        return RefundExecutionView.model_validate(receipt)

    @app.post("/refund-requests/{refund_id}/job", tags=["refund jobs"], status_code=202)
    def submit_refund_job(
        refund_id: ResourceId, actor: ActorDep, session: SessionDep
    ) -> RefundJobView:
        require_role(actor, "staff")
        with session.begin():
            refund = visible_refund(session, actor, refund_id)
            return RefundJobView.model_validate(enqueue_job(session, actor, refund, clock()))

    @app.get("/refund-requests/{refund_id}/job", tags=["refund jobs"])
    def get_refund_job(
        refund_id: ResourceId, actor: ActorDep, session: SessionDep
    ) -> RefundJobView:
        visible_refund(session, actor, refund_id)
        job = session.get(RefundJob, refund_id)
        if job is None:
            raise HTTPException(404, "Refund job has not been queued")
        return RefundJobView.model_validate(job)

    @app.post("/refund-requests/{refund_id}/job/retry", tags=["refund jobs"], status_code=202)
    def retry_refund_job(
        refund_id: ResourceId, actor: ActorDep, session: SessionDep
    ) -> RefundJobView:
        require_role(actor, "staff")
        with session.begin():
            refund = visible_refund(session, actor, refund_id)
            return RefundJobView.model_validate(retry_job(session, actor, refund, clock()))

    @app.get("/tickets/{ticket_id}/audit-events", tags=["audit"])
    def audit_events(
        ticket_id: ResourceId, actor: ActorDep, session: SessionDep
    ) -> list[AuditEventView]:
        require_role(actor, "staff")
        visible_ticket(session, actor, ticket_id)
        query = select(AuditEvent).where(AuditEvent.ticket_id == ticket_id).order_by(AuditEvent.id)
        return [AuditEventView.model_validate(event) for event in session.scalars(query)]

    register_assistant(
        app,
        sessions,
        current_actor,
        clock,
        language or Language.configured(),
        assistant_mode,
        assistant_planner,
    )
    return app
