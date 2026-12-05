"""Receipts (54-FZ) and invoice carts built from a quote and the school profile.

``check_receipt`` is the last gate before any ``create_*``: a receipt that breaks an invariant
never reaches YooKassa.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, model_validator

from billing_agent.billing.money import MoneyError, amount_obj, parse_amount
from billing_agent.models import ITEM_DESCRIPTION_MAX, QuoteItem
from billing_agent.tenants import Tenant

PHONE_RE = re.compile(r"^7\d{10}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
EMAIL_MAX = 254


class ReceiptError(ValueError):
    pass


class Customer(BaseModel):
    """Receipt contact. Filled by code from the school data, never shown to the model."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    email: str | None = None
    phone: str | None = None

    @model_validator(mode="after")
    def _one_contact(self) -> Customer:
        if not self.email and not self.phone:
            raise ValueError("receipt customer needs email or phone")
        if self.email and (len(self.email) > EMAIL_MAX or not EMAIL_RE.match(self.email)):
            raise ValueError("bad receipt email")
        if self.phone and not PHONE_RE.match(self.phone):
            raise ValueError("receipt phone must look like 79000000000")
        return self

    def to_api(self) -> dict[str, str]:
        # Email first: one contact is enough, and email is less sensitive than a phone.
        return {"email": self.email} if self.email else {"phone": self.phone or ""}


def build_receipt(tenant: Tenant, items: Sequence[QuoteItem], customer: Customer) -> dict[str, Any]:
    profile = tenant.receipt
    return {
        "customer": customer.to_api(),
        "items": [
            {
                "description": item.description,
                "amount": amount_obj(item.unit_price),  # per unit (tag 1079)
                "quantity": item.quantity,
                "vat_code": profile.vat_code,
                "measure": profile.measure,
                "payment_subject": profile.payment_subject,
                "payment_mode": item.payment_mode,
            }
            for item in items
        ],
        "tax_system_code": profile.tax_system_code,
        "internet": profile.internet,
    }


def build_cart(items: Sequence[QuoteItem]) -> list[dict[str, Any]]:
    """Invoice cart. ``price`` is per unit: the server checks sum(price × quantity) == amount
    (``cart_total_must_be_equal_payment_amount``, checked on the test shop on 5 December)."""
    return [
        {
            "description": item.description,
            "price": amount_obj(item.unit_price),
            "quantity": item.quantity,
        }
        for item in items
    ]


def receipt_total(receipt: dict[str, Any]) -> Decimal:
    return sum(
        (parse_amount(i["amount"]) * int(i["quantity"]) for i in receipt["items"]), Decimal("0")
    )


def check_receipt(receipt: dict[str, Any], amount: Decimal) -> None:
    """Raise ``ReceiptError`` unless every invariant holds."""
    errors: list[str] = []
    customer = receipt.get("customer") or {}
    try:
        Customer(**{k: customer.get(k) for k in ("email", "phone")})
    except ValueError:
        errors.append("customer needs a valid email or phone 7XXXXXXXXXX")
    if receipt.get("internet") is not True:
        errors.append("internet must be true")
    if (
        not isinstance(receipt.get("tax_system_code"), int)
        or not 1 <= receipt["tax_system_code"] <= 6
    ):
        errors.append("tax_system_code must be 1..6")
    items = receipt.get("items") or []
    if not items:
        errors.append("receipt has no items")
    for n, item in enumerate(items, 1):
        desc = item.get("description") or ""
        if not 1 <= len(desc) <= ITEM_DESCRIPTION_MAX:
            errors.append(f"item {n}: description must be 1..{ITEM_DESCRIPTION_MAX} chars")
        if item.get("measure") != "piece":
            errors.append(f"item {n}: measure must be 'piece'")
        qty = item.get("quantity")
        if not isinstance(qty, int) or isinstance(qty, bool) or qty <= 0:
            errors.append(f"item {n}: quantity must be a positive integer")
        if not isinstance(item.get("vat_code"), int) or not 1 <= item["vat_code"] <= 12:
            errors.append(f"item {n}: vat_code must be 1..12")
        for key in ("payment_subject", "payment_mode"):
            if not item.get(key):
                errors.append(f"item {n}: {key} is required")
    if not errors:
        try:
            total = receipt_total(receipt)
        except (MoneyError, KeyError, TypeError, ValueError) as exc:
            errors.append(f"bad item amount: {exc}")
        else:
            if total != amount:
                errors.append(f"receipt total {total:.2f} != operation amount {amount:.2f}")
    if errors:
        raise ReceiptError("; ".join(errors))
