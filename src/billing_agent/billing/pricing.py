"""Quotes for invoices and payments from the school price list.

Rules:
- Only codes from ``tenant.prices``; the model never names a sum.
- One price-list line (N single lessons, or one package) is ``regular``. Anything else, such as
  two packages for two children, is ``nonstandard`` and always needs the teacher's approval.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

from billing_agent.billing.dedupe import new_tag
from billing_agent.models import ITEM_DESCRIPTION_MAX, PAYMENT_DESCRIPTION_MAX, Quote, QuoteItem
from billing_agent.tenants import PriceItem, Tenant

KIND_LESSONS = "lessons_done"
KIND_PACKAGE = "package_prepaid"


class PricingError(ValueError):
    pass


@dataclass(frozen=True)
class ChargeLine:
    """``price_code`` from the profile and how many lessons (single-lesson codes only)."""

    price_code: str
    lesson_ids: tuple[str, ...] = ()


def new_quote_id() -> str:
    return f"q_{secrets.token_hex(6)}"


def _price(tenant: Tenant, code: str) -> PriceItem:
    try:
        return tenant.prices[code]
    except KeyError:
        raise PricingError(f"unknown price code: {code!r}") from None


def _line_item(tenant: Tenant, line: ChargeLine) -> QuoteItem:
    item = _price(tenant, line.price_code)
    modes = tenant.receipt.payment_mode_by_kind
    if item.lessons is None:
        if not line.lesson_ids:
            raise PricingError(f"{line.price_code}: no lessons to charge")
        if len(set(line.lesson_ids)) != len(line.lesson_ids):
            raise PricingError(f"{line.price_code}: a lesson is listed twice")
        return QuoteItem(
            description=item.title[:ITEM_DESCRIPTION_MAX],
            unit_price=item.price,
            quantity=len(line.lesson_ids),
            payment_mode=modes[KIND_LESSONS],
        )
    if line.lesson_ids:
        raise PricingError(f"{line.price_code}: a package takes no lesson ids")
    return QuoteItem(
        description=item.title[:ITEM_DESCRIPTION_MAX],
        unit_price=item.price,
        quantity=1,
        payment_mode=modes[KIND_PACKAGE],
    )


def describe(tag: str, items: Sequence[QuoteItem], limit: int = PAYMENT_DESCRIPTION_MAX) -> str:
    """``GETTS-K7QM Занятие по английскому, 60 мин × 3`` — the tag always survives the cut."""
    first = items[0]
    body = first.description + (f" × {first.quantity}" if first.quantity > 1 else "")
    if len(items) > 1:
        body += f" и ещё {len(items) - 1}"
    text = f"{tag} {body}"
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def quote_charge(
    tenant: Tenant,
    *,
    student_id: str,
    lines: Sequence[ChargeLine],
    kind: str = "invoice",
    tag_prefix: str | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> Quote:
    """Quote an invoice (or a payment) for one student from price-list lines."""
    if kind not in ("invoice", "payment"):
        raise PricingError(f"quote_charge makes invoices and payments, not {kind!r}")
    if not lines:
        raise PricingError("nothing to charge")
    items = tuple(_line_item(tenant, line) for line in lines)
    lesson_ids = tuple(lid for line in lines for lid in line.lesson_ids)
    if len(set(lesson_ids)) != len(lesson_ids):
        raise PricingError("a lesson is listed twice")
    tag = new_tag(tag_prefix or tenant.invoice.description_prefix)
    total = sum((i.total for i in items), Decimal("0"))
    return Quote(
        id=new_quote_id(),
        tag=tag,
        tenant_id=tenant.school.id,
        kind=kind,  # type: ignore[arg-type]
        category="regular" if len(items) == 1 else "nonstandard",
        student_id=student_id,
        items=items,
        total=total,
        description=describe(tag, items),
        lesson_ids=lesson_ids,
        created_at=now(),
    )
