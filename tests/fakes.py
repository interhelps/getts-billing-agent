"""FakeMCP: an in-memory test shop with the same tool names and response shapes as the real one."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import TracebackType
from typing import Any

from mcp.types import Tool

from billing_agent.mcp.client import McpError, ToolCallResult

TOOLS_FIXTURE = Path(__file__).parent / "fixtures" / "tools_list.json"


def _uuid() -> str:
    return str(uuid.uuid4())


def _amount_sum(items: list[dict[str, Any]], key: str) -> Decimal:
    return sum((Decimal(i[key]["value"]) * Decimal(str(i["quantity"])) for i in items), Decimal(0))


@dataclass
class FakeMCP:
    payments: dict[str, dict[str, Any]] = field(default_factory=dict)
    refunds: dict[str, dict[str, Any]] = field(default_factory=dict)
    invoices: dict[str, dict[str, Any]] = field(default_factory=dict)
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    page_size: int = 100
    transport_error_on: set[str] = field(default_factory=set)
    """Tools that raise McpError *after* the server applied the call (lost response)."""
    tool_error_on: dict[str, str] = field(default_factory=dict)
    clock: datetime | None = None
    """Creation time for new payments; tests pin it to the guard's clock."""
    receipts: list[dict[str, Any]] = field(default_factory=list)
    sessions: int = 0

    # session protocol, like YooKassaMCP
    async def __aenter__(self) -> FakeMCP:
        self.sessions += 1
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        return None

    async def list_tools(self) -> list[Tool]:
        raw = json.loads(TOOLS_FIXTURE.read_text())
        tools = raw if isinstance(raw, list) else raw.get("tools", raw)
        return [Tool.model_validate(t) for t in tools]

    def pay_invoice(self, invoice_id: str, *, receipt: str | None = "pending") -> str:
        """The parent pays on the YooKassa page: payment + receipt (status as given)."""
        inv = self.invoices[invoice_id]
        pid = self.add_payment(inv["amount"]["value"])
        inv.update(status="succeeded", payment_details={"id": pid, "status": "succeeded"})
        inv.pop("url", None)
        if receipt:
            self.receipts.append(
                {"id": "ra-" + _uuid(), "type": "payment", "payment_id": pid, "status": receipt}
            )
            if receipt == "succeeded":
                self.receipts[-1]["fiscal_document_number"] = "3225890024"
        return pid

    def set_receipt_status(self, payment_id: str, status: str) -> None:
        for r in self.receipts:
            if r.get("payment_id") == payment_id:
                r["status"] = status
                if status == "succeeded":
                    r["fiscal_document_number"] = "3225890024"

    def writes(self, tool: str | None = None) -> list[dict[str, Any]]:
        return [a for t, a in self.calls if t.startswith("create_") and (tool is None or t == tool)]

    def add_payment(self, amount: str, *, status: str = "succeeded") -> str:
        # Like the real server (5 December): payments come back without "description".
        pid = _uuid()
        self.payments[pid] = {
            "id": pid,
            "status": status,
            "amount": {"value": amount, "currency": "RUB"},
            "created_at": (self.clock or datetime.now(UTC)).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        }
        return pid

    def add_refund(
        self, payment_id: str, amount: str, *, status: str = "succeeded", description: str = ""
    ) -> str:
        rid = _uuid()
        self.refunds[rid] = {
            "id": rid,
            "payment_id": payment_id,
            "status": status,
            "amount": {"value": amount, "currency": "RUB"},
            "description": description,
        }
        return rid

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> ToolCallResult:
        args = dict(arguments or {})
        self.calls.append((name, args))
        if name in self.tool_error_on:
            return ToolCallResult(name, True, self.tool_error_on[name], self.tool_error_on[name], 1)
        data = getattr(self, f"_{name}")(args)
        if isinstance(data, str):
            return ToolCallResult(name, True, data, data, 1)
        if name in self.transport_error_on:
            raise McpError(name, "ReadTimeout: lost response", retryable=False)
        return ToolCallResult(name, False, data, "", 1)

    # pagination: cursor is the index of the next item
    def _page(self, items: list[dict[str, Any]], args: dict[str, Any]) -> dict[str, Any]:
        start = int(args.get("cursor") or 0)
        limit = min(int(args.get("limit") or 10), self.page_size)
        page = items[start : start + limit]
        out: dict[str, Any] = {"items": page}
        if start + limit < len(items):
            out["next_cursor"] = str(start + limit)
        return out

    def _get_payments(self, args: dict[str, Any]) -> dict[str, Any]:
        items = list(self.payments.values())
        if "created_at_gte" in args:
            items = [p for p in items if p["created_at"] >= args["created_at_gte"]]
        return self._page(items, args)

    def _get_payment(self, args: dict[str, Any]) -> dict[str, Any] | str:
        return self.payments.get(args["id"]) or "not_found"

    def _get_refunds(self, args: dict[str, Any]) -> dict[str, Any]:
        items = [
            r
            for r in self.refunds.values()
            if r["payment_id"] == args.get("payment_id", r["payment_id"])
        ]
        return self._page(items, args)

    def _get_receipts(self, args: dict[str, Any]) -> dict[str, Any]:
        items = [
            r
            for r in self.receipts
            if all(r.get(k) == args[k] for k in ("payment_id", "refund_id") if k in args)
        ]
        return self._page(items, args)

    def _get_refund(self, args: dict[str, Any]) -> dict[str, Any] | str:
        return self.refunds.get(args["id"]) or "not_found"

    def _get_invoice(self, args: dict[str, Any]) -> dict[str, Any] | str:
        return self.invoices.get(args["id"]) or "not_found"

    def _create_invoice(self, args: dict[str, Any]) -> dict[str, Any] | str:
        amount = Decimal(args["amount"]["value"])
        if _amount_sum(args["cart"], "price") != amount:
            return "invalid_request.cart_total_must_be_equal_payment_amount"
        iid = "in-" + _uuid()
        self.invoices[iid] = {
            "id": iid,
            "status": "pending",
            "amount": args["amount"],
            "description": args.get("description"),
            "url": f"https://yookassa.ru/my/i/{iid[-8:]}/a",
            "expires_at": args["expires_at"],
        }
        return self.invoices[iid]

    def _create_payment(self, args: dict[str, Any]) -> dict[str, Any]:
        if args.get("payment_method_id"):  # saved card: charged at once, receipt registers later
            pid = self.add_payment(args["amount"]["value"])
            self.payments[pid]["payment_method"] = {"id": args["payment_method_id"], "saved": True}
            self.receipts.append(
                {"id": "ra-" + _uuid(), "type": "payment", "payment_id": pid, "status": "pending"}
            )
            return self.payments[pid]
        pid = self.add_payment(args["amount"]["value"], status="pending")
        self.payments[pid]["confirmation"] = {
            "type": "redirect",
            "confirmation_url": f"https://yoomoney.ru/checkout/payments/v2/contract?orderId={pid}",
        }
        self.payments[pid]["save_payment_method"] = args.get("save_payment_method")
        return self.payments[pid]

    def pay_payment(self, payment_id: str, *, save_card: bool = True) -> str | None:
        """The parent pays a first payment on the YooKassa page; the card may be saved."""
        pay = self.payments[payment_id]
        pay["status"] = "succeeded"
        method = "pm-" + _uuid()[:8] if save_card and pay.get("save_payment_method") else None
        pay["payment_method"] = {"id": method or "pm-unsaved", "saved": bool(method)}
        self.receipts.append(
            {
                "id": "ra-" + _uuid(),
                "type": "payment",
                "payment_id": payment_id,
                "status": "pending",
            }
        )
        return method

    def _create_refund(self, args: dict[str, Any]) -> dict[str, Any] | str:
        if args["payment_id"] not in self.payments:
            return "not_found"
        rid = self.add_refund(
            args["payment_id"],
            args["amount"]["value"],
            status="succeeded",
            description=args.get("description", ""),
        )
        # Like the real server: the refund receipt starts pending and registers later.
        self.receipts.append(
            {"id": "rb-" + _uuid(), "type": "refund", "refund_id": rid, "status": "pending"}
        )
        return self.refunds[rid]

    def set_refund_receipt_status(self, refund_id: str, status: str) -> None:
        for r in self.receipts:
            if r.get("refund_id") == refund_id:
                r["status"] = status
