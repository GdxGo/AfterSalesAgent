from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, StringConstraints, field_validator

from aftersales.models import as_utc

ORDER_ID_MAX_LENGTH = 40
NO_NULL_CHARACTERS = r"^[^\x00]+$"
OrderCode = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        max_length=ORDER_ID_MAX_LENGTH,
        pattern=NO_NULL_CHARACTERS,
    ),
]
Reason = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=1000, pattern=NO_NULL_CHARACTERS
    ),
]


class TicketInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: OrderCode
    reason: Reason


class RefundDecisionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["approve", "reject"]
    reason: Reason


class ReadModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    @field_validator(
        "created_at",
        "delivered_at",
        "updated_at",
        "run_after",
        "lease_until",
        mode="before",
        check_fields=False,
    )
    @classmethod
    def normalize_datetime(cls, value):
        return as_utc(value) if value is not None else None


class OrderView(ReadModel):
    id: str
    customer_id: str
    amount_cents: int
    currency: str
    delivered_at: AwareDatetime | None


class TicketView(ReadModel):
    id: int
    order_id: str
    reason: str
    status: str
    created_at: AwareDatetime


class RefundView(ReadModel):
    id: int
    ticket_id: int
    order_id: str
    amount_cents: int
    currency: str
    status: str
    created_at: AwareDatetime


class AuditEventView(ReadModel):
    id: int
    ticket_id: int
    refund_request_id: int | None
    actor_id: str
    action: str
    created_at: AwareDatetime


class TriageView(ReadModel):
    ticket_id: int
    intent: Literal["refund", "exchange", "logistics", "other"]
    route: Literal["refund_review", "policy_blocked", "support_queue"]
    policy_code: str | None
    source: Literal["rules", "deepseek", "rules_fallback"]
    created_at: AwareDatetime


class RefundDecisionView(ReadModel):
    refund_request_id: int
    decision: Literal["approve", "reject"]
    reason: str
    reviewed_by: str
    created_at: AwareDatetime


class RefundExecutionView(ReadModel):
    refund_request_id: int
    reference: str
    amount_cents: int
    currency: str
    executed_by: str
    created_at: AwareDatetime


class RefundJobView(ReadModel):
    refund_request_id: int
    requested_by: str
    status: Literal["queued", "running", "succeeded", "failed"]
    attempts: int
    run_after: AwareDatetime
    lease_until: AwareDatetime | None
    last_error: str | None
    created_at: AwareDatetime
    updated_at: AwareDatetime


class RefundDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: OrderCode | None = None
    reason: Reason | None = None


class RefundIntakeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: Reason
    draft: RefundDraft = RefundDraft()


class RefundIntakeView(BaseModel):
    status: Literal["needs_information", "submitted"]
    draft: RefundDraft
    missing: list[Literal["order_id", "reason"]]
    question: str | None = None
    order: OrderView | None = None
    delivery_status: Literal["delivered", "not_delivered"] | None = None
    ticket: TicketView | None = None
    refund: RefundView | None = None


class PaymentView(ReadModel):
    idempotency_key: str
    refund_request_id: int
    amount_cents: int
    currency: str
    created_at: AwareDatetime
