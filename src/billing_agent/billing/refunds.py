"""Refund amounts by the school rules, and the refundable balance of a payment.

School rules (``tenants/getts.yaml``, ``refund_policy``):
- a lesson cancelled by the student at least 24 h ahead is refunded in full;
- a later cancellation is not refunded (one reschedule instead);
- a lesson cancelled by the teacher is refunded in full;
- unused package lessons: package price minus done lessons at the single-lesson price
  (our reading of the rule; see the open question in the project notes).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from billing_agent.billing.dedupe import new_tag
from billing_agent.billing.money import parse_amount
from billing_agent.billing.pricing import KIND_LESSONS, KIND_PACKAGE, PricingError, new_quote_id
from billing_agent.models import REFUND_DESCRIPTION_MAX, Quote, QuoteItem
from billing_agent.tenants import Tenant

FREE_CANCEL_BEFORE = timedelta(hours=24)
# Refunds that count against the payment balance: done ones and ones still in progress.
COUNTED_REFUND_STATUSES = frozenset({"succeeded", "pending"})


class RefundError(ValueError):
    pass


@dataclass(frozen=True)
class LessonInfo:
    id: str
    starts_at: datetime
    status: str
    cancelled_at: datetime | None = None


@dataclass(frozen=True)
class LessonDecision:
    lesson_id: str
    refundable: bool
    reason: str


def lesson_decision(lesson: LessonInfo) -> LessonDecision:
    if lesson.status == "cancelled_by_teacher":
        return LessonDecision(lesson.id, True, "cancelled by the teacher")
    if lesson.status != "cancelled_by_student":
        return LessonDecision(lesson.id, False, f"lesson status is {lesson.status}")
    if lesson.cancelled_at is None:
        return LessonDecision(lesson.id, False, "no cancellation time")
    if lesson.starts_at - lesson.cancelled_at >= FREE_CANCEL_BEFORE:
        return LessonDecision(lesson.id, True, "cancelled 24 h or more ahead")
    return LessonDecision(lesson.id, False, "cancelled less than 24 h ahead")


def package_refund_amount(
    tenant: Tenant, *, package_code: str, single_code: str, done: int
) -> Decimal:
    package = tenant.prices.get(package_code)
    single = tenant.prices.get(single_code)
    if package is None or package.lessons is None:
        raise RefundError(f"not a package code: {package_code!r}")
    if single is None or single.lessons is not None:
        raise RefundError(f"not a single-lesson code: {single_code!r}")
    if not 0 <= done <= package.lessons:
        raise RefundError(f"done lessons must be 0..{package.lessons}")
    return max(Decimal("0.00"), package.price - single.price * done)


def refundable_balance(payment: dict[str, Any], refunds: Iterable[dict[str, Any]]) -> Decimal:
    """Payment amount minus succeeded and pending refunds. Raises if the payment did not succeed."""
    if payment.get("status") != "succeeded":
        raise RefundError(f"payment status is {payment.get('status')!r}, not 'succeeded'")
    paid = parse_amount(payment["amount"])
    used = sum(
        (parse_amount(r["amount"]) for r in refunds if r.get("status") in COUNTED_REFUND_STATUSES),
        Decimal("0"),
    )
    return max(Decimal("0.00"), paid - used)


def _refund_quote(
    tenant: Tenant,
    *,
    student_id: str,
    payment_id: str,
    items: Sequence[QuoteItem],
    reason: str,
    lesson_ids: tuple[str, ...],
    tag_prefix: str | None,
    now: Callable[[], datetime],
) -> Quote:
    tag = new_tag(tag_prefix or tenant.invoice.description_prefix)
    text = f"{tag} Возврат: {reason}"
    if len(text) > REFUND_DESCRIPTION_MAX:
        text = text[: REFUND_DESCRIPTION_MAX - 1].rstrip() + "…"
    return Quote(
        id=new_quote_id(),
        tag=tag,
        tenant_id=tenant.school.id,
        kind="refund",
        category="regular",
        student_id=student_id,
        items=tuple(items),
        total=sum((i.total for i in items), Decimal("0")),
        description=text,
        payment_id=payment_id,
        lesson_ids=lesson_ids,
        created_at=now(),
    )


def quote_lesson_refund(
    tenant: Tenant,
    *,
    student_id: str,
    payment_id: str,
    lessons: Sequence[LessonInfo],
    single_code: str,
    tag_prefix: str | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> tuple[Quote | None, list[LessonDecision]]:
    """Refund for cancelled single lessons. Returns ``(None, decisions)`` when nothing qualifies."""
    single = tenant.prices.get(single_code)
    if single is None or single.lessons is not None:
        raise PricingError(f"not a single-lesson code: {single_code!r}")
    decisions = [lesson_decision(lesson) for lesson in lessons]
    ok = tuple(d.lesson_id for d in decisions if d.refundable)
    if not ok:
        return None, decisions
    item = QuoteItem(
        description=single.title,
        unit_price=single.price,
        quantity=len(ok),
        payment_mode=tenant.receipt.payment_mode_by_kind[KIND_LESSONS],
    )
    quote = _refund_quote(
        tenant,
        student_id=student_id,
        payment_id=payment_id,
        items=[item],
        reason=f"отменённые занятия ({len(ok)})",
        lesson_ids=ok,
        tag_prefix=tag_prefix,
        now=now,
    )
    return quote, decisions


def quote_package_refund(
    tenant: Tenant,
    *,
    student_id: str,
    payment_id: str,
    package_code: str,
    single_code: str,
    done: int,
    tag_prefix: str | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> Quote | None:
    """Refund of unused package lessons. ``None`` when the done lessons already cost the package."""
    amount = package_refund_amount(
        tenant, package_code=package_code, single_code=single_code, done=done
    )
    if amount == 0:
        return None
    package = tenant.prices[package_code]
    item = QuoteItem(
        description=f"Возврат за неиспользованные занятия: {package.title}"[:128],
        unit_price=amount,
        quantity=1,
        payment_mode=tenant.receipt.payment_mode_by_kind[KIND_PACKAGE],
    )
    return _refund_quote(
        tenant,
        student_id=student_id,
        payment_id=payment_id,
        items=[item],
        reason=f"неиспользованные занятия пакета, проведено {done}",
        lesson_ids=(),
        tag_prefix=tag_prefix,
        now=now,
    )
