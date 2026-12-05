"""Domain models shared by billing, policy and the agent.

The model (LLM) sees only internal IDs (``stu_001``, ``par_001``), never names or contacts.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from billing_agent.billing.money import to_money
from billing_agent.tenants import PaymentMode

QuoteKind = Literal["invoice", "payment", "refund"]
Category = Literal["regular", "nonstandard"]

ITEM_DESCRIPTION_MAX = 128
PAYMENT_DESCRIPTION_MAX = 128
REFUND_DESCRIPTION_MAX = 250

TOOL_FOR_KIND: dict[QuoteKind, str] = {
    "invoice": "create_invoice",
    "payment": "create_payment",
    "refund": "create_refund",
}


class _Frozen(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class QuoteItem(_Frozen):
    """One receipt line: ``unit_price`` × ``quantity``. The API's ``amount`` is per unit."""

    description: str = Field(min_length=1, max_length=ITEM_DESCRIPTION_MAX)
    unit_price: Decimal
    quantity: int = Field(gt=0)
    payment_mode: PaymentMode

    @field_validator("unit_price", mode="before")
    @classmethod
    def _money(cls, v: object) -> Decimal:
        return to_money(v)  # type: ignore[arg-type]

    @property
    def total(self) -> Decimal:
        return self.unit_price * self.quantity


class Quote(_Frozen):
    """A sum computed by code. Every MCP write is built from a quote, never from model output."""

    id: str
    tag: str
    tenant_id: str
    kind: QuoteKind
    category: Category
    student_id: str
    items: tuple[QuoteItem, ...] = Field(min_length=1)
    total: Decimal
    description: str
    payment_id: str | None = None
    lesson_ids: tuple[str, ...] = ()
    created_at: datetime

    @field_validator("total", mode="before")
    @classmethod
    def _money(cls, v: object) -> Decimal:
        return to_money(v)  # type: ignore[arg-type]

    @model_validator(mode="after")
    def _consistent(self) -> Quote:
        if sum((i.total for i in self.items), Decimal("0")) != self.total:
            raise ValueError("quote total must equal the sum of its items")
        if self.total <= 0:
            raise ValueError("quote total must be positive")
        if self.tag not in self.description:
            raise ValueError("quote description must contain its tag")
        limit = REFUND_DESCRIPTION_MAX if self.kind == "refund" else PAYMENT_DESCRIPTION_MAX
        if len(self.description) > limit:
            raise ValueError(f"description is longer than {limit}")
        if self.kind == "refund" and not self.payment_id:
            raise ValueError("a refund quote needs payment_id")
        return self

    @property
    def tool(self) -> str:
        return TOOL_FOR_KIND[self.kind]

    def for_agent(self) -> dict[str, object]:
        """What the model may see: no contacts, amounts as strings."""
        return {
            "quote_id": self.id,
            "kind": self.kind,
            "category": self.category,
            "student_id": self.student_id,
            "total": f"{self.total:.2f}",
            "tag": self.tag,
            "items": [
                {
                    "description": i.description,
                    "unit_price": f"{i.unit_price:.2f}",
                    "qty": i.quantity,
                }
                for i in self.items
            ],
            "payment_id": self.payment_id,
            "lesson_ids": list(self.lesson_ids),
        }
