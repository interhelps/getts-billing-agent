"""Guard: every MCP ``tools/call`` from the agent goes through here.

The model decides *what* and *when*; this code decides *how much* and *whether it is allowed*.

- ``get_*`` passes through.
- ``create_*`` is accepted only with a ``quote_id``. Amount, description (with the tag), cart and
  receipt come from the quote; whatever the model put in those fields is dropped.
- Level 1 (autonomous): a regular invoice from the price list at or below
  ``autonomy.max_auto_amount``. Level 2 (teacher approval): any refund, any autopay payment,
  a nonstandard quote, or a sum above the threshold.
- Before every write: our store (one operation per quote). Refunds are also searched by tag in
  ``get_refunds`` (refunds keep ``description``, checked 5 December) and re-check the refundable
  balance. Payments have no ``description`` in MCP, so invoices and payments rely on the store.
- Writes are never retried. After a lost ``create_payment`` response the guard lists candidate
  payments by amount and time for a person to confirm; it never records a guess.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol

from billing_agent.billing.dedupe import find_payment_candidates, find_refund_by_tag
from billing_agent.billing.money import amount_obj, parse_amount
from billing_agent.billing.receipt import (
    Customer,
    ReceiptError,
    build_cart,
    build_receipt,
    check_receipt,
)
from billing_agent.billing.refunds import RefundError, refundable_balance
from billing_agent.mcp.client import McpError, ToolCallResult, is_read_tool, redact
from billing_agent.models import Quote
from billing_agent.store import DuplicateOperationError, Store
from billing_agent.tenants import Tenant

log = logging.getLogger(__name__)

WRITE_TOOLS = frozenset({"create_invoice", "create_payment", "create_refund"})
# Fields the model must not set on a write: the guard fills them from the quote.
CODE_OWNED_FIELDS = frozenset(
    {"amount", "receipt", "description", "cart", "items", "expires_at", "payment_id", "gateway_id"}
)
# Fields the model may pass on create_payment (autopay); both force teacher approval.
AUTOPAY_FIELDS = ("save_payment_method", "payment_method_id")
LIST_PAGE = 100
LIST_MAX_PAGES = 20

Status = Literal["ok", "pending_approval", "duplicate", "rejected", "error", "unknown"]


class Mcp(Protocol):
    async def call_tool(
        self, name: str, arguments: dict[str, Any] | None = None
    ) -> ToolCallResult: ...


@dataclass(frozen=True)
class GuardResult:
    status: Status
    tool: str
    data: Any = None
    reason: str | None = None
    approval_id: str | None = None
    quote_id: str | None = None
    level: int | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def for_agent(self) -> dict[str, Any]:
        """The tool result the model sees: no contacts, no secrets."""
        out: dict[str, Any] = {"status": self.status, "tool": self.tool}
        for key in ("reason", "approval_id", "quote_id", "level"):
            value = getattr(self, key)
            if value is not None:
                out[key] = value
        if self.data is not None:
            out["data"] = redact(self.data)
        return out


def _ts(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class Guard:
    def __init__(
        self,
        tenant: Tenant,
        store: Store,
        mcp: Mcp,
        customer_for: Callable[[str], Customer],
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        consent_for: Callable[[str], bool] = lambda _student_id: False,
        write_limits: dict[str, int] | None = None,
    ) -> None:
        self.consent_for = consent_for
        self.write_limits = write_limits or {}
        self.tenant = tenant
        self.store = store
        self.mcp = mcp
        self.customer_for = customer_for
        self.clock = clock

    # entry point for the agent
    async def call(self, tool: str, arguments: dict[str, Any] | None = None) -> GuardResult:
        args = dict(arguments or {})
        if is_read_tool(tool):
            return await self._read(tool, args)
        if tool not in WRITE_TOOLS:
            return GuardResult("rejected", tool, reason=f"unknown tool {tool!r}")
        quote_id = args.pop("quote_id", None)
        if not isinstance(quote_id, str) or not quote_id:
            return GuardResult("rejected", tool, reason="quote_id is required for every create_*")
        quote = self.store.get_quote(quote_id)
        if quote is None:
            return GuardResult("rejected", tool, reason=f"unknown quote_id {quote_id!r}")
        if quote.tool != tool:
            return GuardResult(
                "rejected",
                tool,
                quote_id=quote.id,
                reason=f"quote {quote.id} is a {quote.kind}; use {quote.tool}",
            )
        dropped = sorted(k for k in args if k in CODE_OWNED_FIELDS)
        if dropped:
            log.info("guard dropped model fields tool=%s fields=%s", tool, ",".join(dropped))
        extra = self._allowed_extra(tool, args)
        existing = self.store.operation_for(quote.id)
        if existing is not None:
            return self._duplicate(
                tool, quote, existing.operation_id, existing.status, existing.url
            )
        limit = self.write_limits.get(tool)
        if limit is not None and len(self.store.operations(tool)) >= limit:
            return GuardResult(
                "rejected", tool, quote_id=quote.id, reason=f"sandbox limit: {limit} {tool} calls"
            )
        problem = self._check_autopay(quote, extra)
        if problem:
            return GuardResult("rejected", tool, quote_id=quote.id, reason=problem)
        level, reason = self.level(quote, extra)
        if level == 2:
            approval = self.store.add_approval(quote.id, tool, extra, reason)
            return GuardResult(
                "pending_approval",
                tool,
                quote_id=quote.id,
                approval_id=approval.id,
                level=2,
                reason=reason,
            )
        return await self._execute(quote, extra, level=1)

    def level(self, quote: Quote, extra: dict[str, Any]) -> tuple[int, str]:
        if quote.kind == "refund":
            return 2, "refund"
        if any(extra.get(k) for k in AUTOPAY_FIELDS):
            return 2, "autopay"
        if quote.category != "regular":
            return 2, "nonstandard"
        if quote.total > self.tenant.autonomy.max_auto_amount:
            return 2, "over_threshold"
        return 1, "regular"

    async def resolve_approval(self, approval_id: str, *, approve: bool, by: str) -> GuardResult:
        """Teacher clicked a button. Runs the write without the model."""
        approval = self.store.get_approval(approval_id)
        if approval is None:
            return GuardResult("rejected", "approval", reason=f"unknown approval {approval_id!r}")
        if not self.store.claim_approval(approval_id, "approved" if approve else "rejected", by):
            return GuardResult(
                "rejected",
                approval.tool,
                approval_id=approval_id,
                quote_id=approval.quote_id,
                reason="approval is already resolved",
            )
        if not approve:
            return GuardResult(
                "rejected",
                approval.tool,
                approval_id=approval_id,
                quote_id=approval.quote_id,
                reason="declined by the teacher",
            )
        quote = self.store.get_quote(approval.quote_id)
        assert quote is not None  # foreign key
        result = await self._execute(quote, approval.extra, level=2)
        self.store.set_approval_status(
            approval_id, "executed" if result.status in ("ok", "duplicate") else "failed"
        )
        return GuardResult(
            result.status,
            result.tool,
            data=result.data,
            reason=result.reason,
            approval_id=approval_id,
            quote_id=quote.id,
            level=2,
        )

    # internals
    async def _read(self, tool: str, args: dict[str, Any]) -> GuardResult:
        try:
            res = await self.mcp.call_tool(tool, args)
        except McpError as exc:
            return GuardResult("error", tool, reason=str(exc))
        if res.is_error:
            return GuardResult("error", tool, reason=redact(res.text)[:300])
        return GuardResult("ok", tool, data=res.data)

    def _check_autopay(self, quote: Quote, extra: dict[str, Any]) -> str | None:
        """Saving a card and charging a saved card need the parent's consent, and the card must
        be the one saved for this student. Normalises ``save_payment_method`` to ``optional``:
        the parent decides on the payment page."""
        if not extra:
            return None
        if not self.consent_for(quote.student_id):
            return "no autopay consent from the parent of this student"
        if extra.get("save_payment_method"):
            if extra.get("payment_method_id"):
                return "either save a new card or charge the saved one, not both"
            if extra["save_payment_method"] == "none":
                extra.pop("save_payment_method")
            else:
                extra["save_payment_method"] = "optional"
        method = extra.get("payment_method_id")
        if method and method != self.store.payment_method_for(quote.student_id):
            return "payment_method_id is not the card saved for this student"
        return None

    @staticmethod
    def _allowed_extra(tool: str, args: dict[str, Any]) -> dict[str, Any]:
        if tool != "create_payment":
            return {}
        return {k: args[k] for k in AUTOPAY_FIELDS if args.get(k)}

    def _duplicate(
        self, tool: str, quote: Quote, operation_id: str, status: str | None, url: str | None
    ) -> GuardResult:
        return GuardResult(
            "duplicate",
            tool,
            quote_id=quote.id,
            data={"id": operation_id, "status": status, "url": url},
            reason="this quote already has an operation; no new one was created",
        )

    async def _find_remote(self, quote: Quote) -> dict[str, Any] | None:
        if quote.kind != "refund":
            return None  # payments and invoices carry no searchable description in MCP
        assert quote.payment_id
        return await find_refund_by_tag(self.mcp.call_tool, quote.tag, payment_id=quote.payment_id)

    async def _list_all(self, tool: str, args: dict[str, Any]) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(LIST_MAX_PAGES):
            page_args = dict(args, limit=LIST_PAGE, **({"cursor": cursor} if cursor else {}))
            res = await self.mcp.call_tool(tool, page_args)
            if res.is_error or not isinstance(res.data, dict):
                raise LookupError(f"{tool} failed")
            items.extend(i for i in res.data.get("items", []) if isinstance(i, dict))
            nxt = res.data.get("next_cursor")
            cursor = nxt if isinstance(nxt, str) and nxt else None
            if not cursor:
                break
        return items

    async def _check_refund_balance(self, quote: Quote) -> str | None:
        assert quote.payment_id
        res = await self.mcp.call_tool("get_payment", {"id": quote.payment_id})
        if res.is_error or not isinstance(res.data, dict):
            return f"payment {quote.payment_id} not found"
        refunds = await self._list_all("get_refunds", {"payment_id": quote.payment_id})
        try:
            balance = refundable_balance(res.data, refunds)
        except RefundError as exc:
            return str(exc)
        if quote.total > balance:
            return f"refund {quote.total:.2f} is more than the refundable balance {balance:.2f}"
        return None

    def _build_args(self, quote: Quote, extra: dict[str, Any]) -> dict[str, Any]:
        receipt = build_receipt(self.tenant, quote.items, self.customer_for(quote.student_id))
        check_receipt(receipt, quote.total)
        args: dict[str, Any] = {
            "amount": amount_obj(quote.total),
            "description": quote.description,
            "receipt": receipt,
        }
        if quote.kind == "invoice":
            args["cart"] = build_cart(quote.items)
            args["expires_at"] = _ts(
                self.clock() + timedelta(days=self.tenant.invoice.expires_in_days)
            )
        elif quote.kind == "refund":
            args["payment_id"] = quote.payment_id
        else:
            args.update(extra)
        return args

    async def _execute(self, quote: Quote, extra: dict[str, Any], *, level: int) -> GuardResult:
        tool = quote.tool
        try:
            found = await self._find_remote(quote)
        except (LookupError, McpError) as exc:
            return GuardResult(
                "error",
                tool,
                quote_id=quote.id,
                level=level,
                reason=f"could not check for duplicates, nothing was created: {exc}",
            )
        if found is not None:
            return self._record_and_report(quote, found, "duplicate", level)
        if quote.kind == "refund":
            try:
                problem = await self._check_refund_balance(quote)
            except (LookupError, McpError) as exc:
                problem = f"could not check the refundable balance: {exc}"
            if problem:
                return GuardResult("rejected", tool, quote_id=quote.id, level=level, reason=problem)
        try:
            args = self._build_args(quote, extra)
        except (ReceiptError, ValueError) as exc:
            return GuardResult("rejected", tool, quote_id=quote.id, level=level, reason=str(exc))
        started = self.clock()
        try:
            res = await self.mcp.call_tool(tool, args)
        except McpError as exc:
            return await self._lost_response(quote, exc, started, level)
        if res.is_error:
            return GuardResult(
                "error", tool, quote_id=quote.id, level=level, reason=redact(res.text)[:300]
            )
        if not isinstance(res.data, dict) or not res.data.get("id"):
            return GuardResult(
                "unknown",
                tool,
                quote_id=quote.id,
                level=level,
                reason="YooKassa answered without an operation id",
            )
        return self._record_and_report(quote, res.data, "ok", level)

    async def _lost_response(
        self, quote: Quote, exc: McpError, started: datetime, level: int
    ) -> GuardResult:
        """The write may or may not have happened. Never retry; find out what we can."""
        tool = quote.tool
        candidates: list[dict[str, Any]] = []
        try:
            if quote.kind == "refund":
                found = await self._find_remote(quote)
                if found is not None:
                    return self._record_and_report(quote, found, "ok", level)
            elif quote.kind == "payment":
                candidates = await find_payment_candidates(
                    self.mcp.call_tool,
                    amount=f"{quote.total:.2f}",
                    since=started - timedelta(minutes=1),
                )
        except (LookupError, McpError):
            pass
        return GuardResult(
            "unknown",
            tool,
            quote_id=quote.id,
            level=level,
            data={"candidates": [c.get("id") for c in candidates]} if candidates else None,
            reason=f"{exc}; outcome unknown, do not repeat it; ask the teacher to check",
        )

    def _record_and_report(
        self, quote: Quote, op: dict[str, Any], status: Status, level: int
    ) -> GuardResult:
        amount = op.get("amount")
        if amount is not None and parse_amount(amount) != quote.total:
            log.warning("guard amount mismatch quote=%s op=%s", quote.id, op.get("id"))
        try:
            self.store.record_operation(
                quote.id,
                quote.tool,
                str(op["id"]),
                op.get("status"),
                op.get("url") or (op.get("confirmation") or {}).get("confirmation_url"),
                student_id=quote.student_id,
            )
        except DuplicateOperationError:
            existing = self.store.operation_for(quote.id)
            assert existing is not None
            return self._duplicate(
                quote.tool, quote, existing.operation_id, existing.status, existing.url
            )
        return GuardResult(status, quote.tool, data=op, quote_id=quote.id, level=level)
