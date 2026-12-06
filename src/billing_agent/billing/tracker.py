"""Payment tracker: follows our open invoices to a registered receipt. Code, not the model.

Checked on the test shop (5 December): an invoice links to its payment only through
``get_invoice`` → ``payment_details.id`` (payments carry no description), and the receipt is
registered about 90 s after payment. So every poll:

    get_invoice → succeeded → get_receipts(payment_id) → succeeded → lessons paid,
    teacher notified, parent thanked; receipt canceled → teacher alerted once;
    invoice canceled/expired → closed, teacher told.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from billing_agent.agent.tools import mark_quote_paid
from billing_agent.getts.adapter import SchoolData
from billing_agent.notify import Notifier
from billing_agent.policy.guard import Mcp
from billing_agent.store import Operation, Store

log = logging.getLogger(__name__)

CLOSED_INVOICE_STATUSES = frozenset({"canceled", "expired"})


@dataclass(frozen=True)
class TrackerEvent:
    kind: str  # paid | receipt_pending | receipt_failed | invoice_closed | refund_*
    quote_id: str
    student_id: str | None
    detail: str = ""


def _receipt_status(data: Any, kind: str = "payment") -> str | None:
    if not isinstance(data, dict):
        return None
    receipts = [r for r in data.get("items", []) if isinstance(r, dict) and r.get("type") == kind]
    if not receipts:
        return None
    statuses = {r.get("status") for r in receipts}
    for status in ("succeeded", "canceled", "pending"):
        if status in statuses:
            return status
    return None


def _fiscal_number(data: Any, kind: str = "payment") -> str | None:
    """Fiscal document number (ФД) of the registered receipt, when YooKassa returns it."""
    if not isinstance(data, dict):
        return None
    for r in data.get("items", []):
        if isinstance(r, dict) and r.get("type") == kind and r.get("status") == "succeeded":
            number = r.get("fiscal_document_number")
            if number:
                return str(number)
    return None


def _receipt_done(data: Any) -> str:
    number = _fiscal_number(data)
    return f"Чек зарегистрирован (ФД № {number})" if number else "Чек зарегистрирован"


async def poll_invoices(
    *, store: Store, school: SchoolData, mcp: Mcp, notifier: Notifier
) -> list[TrackerEvent]:
    events: list[TrackerEvent] = []
    for op in store.open_invoices():
        try:
            event = await _check(op, store=store, school=school, mcp=mcp, notifier=notifier)
        except Exception:  # one bad invoice must not stop the others
            log.exception("tracker failed on quote %s", op.quote_id)
            continue
        if event:
            events.append(event)
    return events


async def _check(
    op: Operation, *, store: Store, school: SchoolData, mcp: Mcp, notifier: Notifier
) -> TrackerEvent | None:
    quote = store.get_quote(op.quote_id)
    if quote is None:
        return None
    res = await mcp.call_tool("get_invoice", {"id": op.operation_id})
    if res.is_error or not isinstance(res.data, dict):
        return None
    status = res.data.get("status")
    if status != op.status:
        store.update_operation(op.quote_id, status=status)
    who = school.display_name(quote.student_id)

    if status in CLOSED_INVOICE_STATUSES:
        store.close_operation(op.quote_id)
        await notifier.send(
            "teacher",
            f"Счёт {quote.tag} для {who} на {quote.total:.2f} ₽ не оплачен: {status}. "
            "Агент предложит новый счёт при следующем расчёте.",
        )
        return TrackerEvent("invoice_closed", quote.id, quote.student_id, str(status))
    if status != "succeeded":
        return None

    payment_id = (res.data.get("payment_details") or {}).get("id") or op.payment_id
    if not payment_id:
        return None
    if payment_id != op.payment_id:
        store.update_operation(op.quote_id, payment_id=payment_id)
    receipts = await mcp.call_tool("get_receipts", {"payment_id": payment_id})
    receipt = _receipt_status(receipts.data) if not receipts.is_error else None
    if receipt != op.receipt_status:
        store.update_operation(op.quote_id, receipt_status=receipt)

    if receipt == "succeeded":
        mark_quote_paid(store, quote)
        await notifier.send(
            "teacher",
            f"Оплачено: {who}, {quote.total:.2f} ₽ ({quote.tag}). {_receipt_done(receipts.data)}, "
            "занятия отмечены оплаченными.",
        )
        student = school.student(quote.student_id)
        if student:
            first = school.display_name(student.parent_id).split()[0]
            await notifier.send(
                student.parent_id,
                f"{first}, спасибо, оплата {quote.total:.2f} ₽ получена. Чек придёт на почту.",
                header=f"Сообщение родителю: {school.display_name(student.parent_id)}",
            )
            store.log_message(student.parent_id, "thanks", "payment received", at=school.now())
        return TrackerEvent("paid", quote.id, quote.student_id)
    if receipt == "canceled" and op.alerted != "receipt_canceled":
        store.update_operation(op.quote_id, alerted="receipt_canceled")
        await notifier.send(
            "teacher",
            f"Оплата {quote.tag} от {who} прошла, но чек не зарегистрирован. "
            "Нужна ручная проверка.",
        )
        return TrackerEvent("receipt_failed", quote.id, quote.student_id)
    return (
        TrackerEvent("receipt_pending", quote.id, quote.student_id)
        if receipt == "pending"
        else None
    )


async def poll_refunds(
    *, store: Store, school: SchoolData, mcp: Mcp, notifier: Notifier
) -> list[TrackerEvent]:
    """Our open refunds: ``get_refund`` → ``get_receipts(refund_id)`` → refund receipt registered.

    Checked on the test shop: a refund is ``succeeded`` at once, its receipt (``type: refund``)
    is ``pending`` first and registers within minutes."""
    events: list[TrackerEvent] = []
    for op in store.operations("create_refund", open_only=True):
        try:
            event = await _check_refund(op, store=store, school=school, mcp=mcp, notifier=notifier)
        except Exception:
            log.exception("tracker failed on refund quote %s", op.quote_id)
            continue
        if event:
            events.append(event)
    return events


async def _check_refund(
    op: Operation, *, store: Store, school: SchoolData, mcp: Mcp, notifier: Notifier
) -> TrackerEvent | None:
    quote = store.get_quote(op.quote_id)
    if quote is None:
        return None
    who = school.display_name(quote.student_id)
    res = await mcp.call_tool("get_refund", {"id": op.operation_id})
    if res.is_error or not isinstance(res.data, dict):
        return None
    status = res.data.get("status")
    if status != op.status:
        store.update_operation(op.quote_id, status=status)
    if status == "canceled":
        store.close_operation(op.quote_id)
        await notifier.send(
            "teacher", f"Возврат {quote.tag} для {who} на {quote.total:.2f} ₽ отменён ЮKassa."
        )
        return TrackerEvent("refund_canceled", quote.id, quote.student_id)
    if status != "succeeded":
        return None
    receipts = await mcp.call_tool("get_receipts", {"refund_id": op.operation_id})
    receipt = _receipt_status(receipts.data, "refund") if not receipts.is_error else None
    if receipt != op.receipt_status:
        store.update_operation(op.quote_id, receipt_status=receipt)
    if receipt == "succeeded":
        store.close_operation(op.quote_id)
        await notifier.send(
            "teacher",
            f"Возврат выполнен: {who}, {quote.total:.2f} ₽ ({quote.tag}). "
            "Чек возврата зарегистрирован.",
        )
        return TrackerEvent("refund_done", quote.id, quote.student_id)
    if receipt == "canceled" and op.alerted != "receipt_canceled":
        store.update_operation(op.quote_id, alerted="receipt_canceled")
        await notifier.send(
            "teacher",
            f"Возврат {quote.tag} для {who} прошёл, но чек возврата не зарегистрирован. "
            "Нужна ручная проверка.",
        )
        return TrackerEvent("refund_receipt_failed", quote.id, quote.student_id)
    return None


def _saved_method(payment: dict[str, Any]) -> str | None:
    """The saved card of a paid payment: ``payment_method_id`` or ``payment_method.id``
    when ``payment_method.saved`` is true."""
    method = payment.get("payment_method")
    if isinstance(method, dict) and method.get("saved") and method.get("id"):
        return str(method["id"])
    found = payment.get("payment_method_id")
    return str(found) if found else None


async def poll_payments(
    *, store: Store, school: SchoolData, mcp: Mcp, notifier: Notifier
) -> list[TrackerEvent]:
    """Our open payments (autopay): ``get_payment`` → card saved → receipt → lessons paid."""
    events: list[TrackerEvent] = []
    for op in store.operations("create_payment", open_only=True):
        try:
            event = await _check_payment(op, store=store, school=school, mcp=mcp, notifier=notifier)
        except Exception:
            log.exception("tracker failed on payment quote %s", op.quote_id)
            continue
        if event:
            events.append(event)
    return events


async def _check_payment(
    op: Operation, *, store: Store, school: SchoolData, mcp: Mcp, notifier: Notifier
) -> TrackerEvent | None:
    quote = store.get_quote(op.quote_id)
    if quote is None:
        return None
    who = school.display_name(quote.student_id)
    res = await mcp.call_tool("get_payment", {"id": op.operation_id})
    if res.is_error or not isinstance(res.data, dict):
        return None
    status = res.data.get("status")
    if status != op.status:
        store.update_operation(op.quote_id, status=status)
    if status == "canceled":
        store.close_operation(op.quote_id)
        reason = (res.data.get("cancellation_details") or {}).get("reason", "")
        await notifier.send(
            "teacher",
            f"Платёж {quote.tag} для {who} на {quote.total:.2f} ₽ не прошёл"
            + (f": {reason}" if reason else "")
            + ". Агент предложит родителю обычный счёт.",
        )
        return TrackerEvent("payment_canceled", quote.id, quote.student_id, str(reason))
    if status != "succeeded":
        return None
    if op.payment_id != op.operation_id:
        store.update_operation(op.quote_id, payment_id=op.operation_id)
    method = _saved_method(res.data)
    if method and method != store.payment_method_for(quote.student_id):
        store.save_payment_method(quote.student_id, method)
        await notifier.send(
            "teacher", f"Карта сохранена для автопродления: {who}. Дальше списания по согласию."
        )
    receipts = await mcp.call_tool("get_receipts", {"payment_id": op.operation_id})
    receipt = _receipt_status(receipts.data) if not receipts.is_error else None
    if receipt != op.receipt_status:
        store.update_operation(op.quote_id, receipt_status=receipt)
    if receipt == "succeeded":
        mark_quote_paid(store, quote)
        await notifier.send(
            "teacher",
            f"Оплачено: {who}, {quote.total:.2f} ₽ ({quote.tag}). {_receipt_done(receipts.data)}.",
        )
        student = school.student(quote.student_id)
        if student:
            first = school.display_name(student.parent_id).split()[0]
            await notifier.send(
                student.parent_id,
                f"{first}, оплата {quote.total:.2f} ₽ получена, пакет продлён. "
                "Чек придёт на почту.",
                header=f"Сообщение родителю: {school.display_name(student.parent_id)}",
            )
            store.log_message(student.parent_id, "thanks", "payment received", at=school.now())
        return TrackerEvent("paid", quote.id, quote.student_id)
    if receipt == "canceled" and op.alerted != "receipt_canceled":
        store.update_operation(op.quote_id, alerted="receipt_canceled")
        await notifier.send(
            "teacher", f"Платёж {quote.tag} от {who} прошёл, но чек не зарегистрирован."
        )
        return TrackerEvent("receipt_failed", quote.id, quote.student_id)
    return None
