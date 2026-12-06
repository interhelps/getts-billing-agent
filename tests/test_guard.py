"""Guard: the model decides what and when, the code decides how much and whether."""

from __future__ import annotations

from decimal import Decimal

import pytest

from billing_agent.billing.pricing import ChargeLine, quote_charge
from billing_agent.billing.receipt import Customer, receipt_total
from billing_agent.billing.refunds import quote_package_refund
from billing_agent.models import Quote
from billing_agent.policy.guard import Guard
from billing_agent.store import DuplicateOperationError, Store
from billing_agent.tenants import Tenant
from tests.conftest import NOW
from tests.fakes import FakeMCP

LESSONS3 = ChargeLine("lesson_60", ("les_1", "les_2", "les_3"))


@pytest.fixture
def store() -> Store:
    return Store(":memory:")


@pytest.fixture
def mcp() -> FakeMCP:
    return FakeMCP(clock=NOW)


@pytest.fixture
def guard(tenant: Tenant, store: Store, mcp: FakeMCP) -> Guard:
    return Guard(
        tenant,
        store,
        mcp,
        lambda student_id: Customer(email=f"{student_id}@example.com"),
        clock=lambda: NOW,
    )


def _invoice(tenant: Tenant, store: Store, *lines: ChargeLine) -> Quote:
    q = quote_charge(tenant, student_id="stu_001", lines=list(lines) or [LESSONS3], now=lambda: NOW)
    store.save_quote(q)
    return q


def _package_refund(tenant: Tenant, store: Store, payment_id: str, done: int = 4) -> Quote:
    q = quote_package_refund(
        tenant,
        student_id="stu_003",
        payment_id=payment_id,
        package_code="package_8",
        single_code="lesson_60",
        done=done,
        now=lambda: NOW,
    )
    assert q is not None
    store.save_quote(q)
    return q


async def test_reads_pass_through(guard: Guard, mcp: FakeMCP) -> None:
    mcp.add_payment("100.00")
    res = await guard.call("get_payments", {"limit": 10})
    assert res.status == "ok" and len(res.data["items"]) == 1


@pytest.mark.parametrize(
    ("tool", "args", "reason"),
    [
        (
            "create_invoice",
            {"amount": {"value": "1.00", "currency": "RUB"}},
            "quote_id is required",
        ),
        ("create_invoice", {"quote_id": "q_missing"}, "unknown quote_id"),
        ("delete_everything", {}, "unknown tool"),
    ],
)
async def test_writes_without_a_valid_quote_are_rejected(
    guard: Guard, mcp: FakeMCP, tool: str, args: dict[str, object], reason: str
) -> None:
    res = await guard.call(tool, args)
    assert res.status == "rejected" and reason in (res.reason or "")
    assert mcp.writes() == []


async def test_quote_kind_must_match_the_tool(
    guard: Guard, tenant: Tenant, store: Store, mcp: FakeMCP
) -> None:
    q = _invoice(tenant, store)
    res = await guard.call("create_refund", {"quote_id": q.id})
    assert res.status == "rejected" and mcp.writes() == []


async def test_level1_invoice_uses_quote_sums_not_model_fields(
    guard: Guard, tenant: Tenant, store: Store, mcp: FakeMCP
) -> None:
    q = _invoice(tenant, store)
    res = await guard.call(
        "create_invoice",
        {
            "quote_id": q.id,
            "amount": {"value": "1.00", "currency": "RUB"},
            "description": "no tag",
            "receipt": {"items": []},
            "cart": [],
        },
    )
    assert res.status == "ok" and res.level == 1
    [sent] = mcp.writes("create_invoice")
    assert sent["amount"] == {"value": "4500.00", "currency": "RUB"}
    assert sent["description"] == q.description and q.tag in sent["description"]
    assert receipt_total(sent["receipt"]) == Decimal("4500.00")
    assert sent["expires_at"] == "2026-12-10T09:00:00.000Z"
    assert store.operation_for(q.id) is not None
    # the model sees no contact data
    assert "example.com" not in str(res.for_agent())


async def test_same_quote_never_creates_twice(
    guard: Guard, tenant: Tenant, store: Store, mcp: FakeMCP
) -> None:
    q = _invoice(tenant, store)
    first = await guard.call("create_invoice", {"quote_id": q.id})
    second = await guard.call("create_invoice", {"quote_id": q.id})
    assert first.status == "ok" and second.status == "duplicate"
    assert second.data["id"] == first.data["id"]
    assert len(mcp.writes()) == 1


async def test_refund_tag_found_in_yookassa_blocks_a_new_refund(
    guard: Guard, tenant: Tenant, store: Store, mcp: FakeMCP
) -> None:
    pid = mcp.add_payment("11200.00")
    q = _package_refund(tenant, store, pid)
    rid = mcp.add_refund(pid, "5200.00", description=f"{q.tag} Возврат")
    res = await guard.call("create_refund", {"quote_id": q.id})
    assert res.approval_id
    out = await guard.resolve_approval(res.approval_id, approve=True, by="teacher")
    assert out.status == "duplicate" and out.data["id"] == rid
    assert mcp.writes() == []


@pytest.mark.parametrize(
    ("lines", "reason"),
    [
        ((ChargeLine("package_8"), ChargeLine("package_8")), "nonstandard"),
        ((ChargeLine("lesson_60", tuple(f"les_{n}" for n in range(9))),), "over_threshold"),
    ],
)
async def test_level2_waits_for_the_teacher(
    guard: Guard,
    tenant: Tenant,
    store: Store,
    mcp: FakeMCP,
    lines: tuple[ChargeLine, ...],
    reason: str,
) -> None:
    q = _invoice(tenant, store, *lines)
    res = await guard.call("create_invoice", {"quote_id": q.id})
    assert res.status == "pending_approval" and res.reason == reason and res.approval_id
    assert mcp.writes() == []
    again = await guard.call("create_invoice", {"quote_id": q.id})
    assert again.approval_id == res.approval_id

    done = await guard.resolve_approval(res.approval_id, approve=True, by="teacher")
    assert done.status == "ok" and len(mcp.writes()) == 1
    twice = await guard.resolve_approval(res.approval_id, approve=True, by="teacher")
    assert twice.status == "rejected" and len(mcp.writes()) == 1


async def test_declined_approval_creates_nothing(
    guard: Guard, tenant: Tenant, store: Store, mcp: FakeMCP
) -> None:
    q = _invoice(tenant, store, ChargeLine("package_8"), ChargeLine("package_8"))
    res = await guard.call("create_invoice", {"quote_id": q.id})
    assert res.approval_id
    out = await guard.resolve_approval(res.approval_id, approve=False, by="teacher")
    assert out.status == "rejected" and mcp.writes() == []


async def test_refund_always_needs_approval_and_respects_balance(
    guard: Guard, tenant: Tenant, store: Store, mcp: FakeMCP
) -> None:
    pid = mcp.add_payment("11200.00")
    q = _package_refund(tenant, store, pid)  # 5200.00
    res = await guard.call("create_refund", {"quote_id": q.id, "amount": {"value": "11200.00"}})
    assert res.status == "pending_approval" and res.reason == "refund"
    assert res.approval_id
    done = await guard.resolve_approval(res.approval_id, approve=True, by="teacher")
    assert done.status == "ok"
    [sent] = mcp.writes("create_refund")
    assert sent["payment_id"] == pid and sent["amount"]["value"] == "5200.00"
    assert receipt_total(sent["receipt"]) == Decimal("5200.00")


async def test_refund_above_balance_is_refused(
    guard: Guard, tenant: Tenant, store: Store, mcp: FakeMCP
) -> None:
    pid = mcp.add_payment("11200.00")
    mcp.add_refund(pid, "4000.00", status="succeeded")
    mcp.add_refund(pid, "2500.00", status="pending")  # 4700.00 left, quote is 5200.00
    q = _package_refund(tenant, store, pid)
    res = await guard.call("create_refund", {"quote_id": q.id})
    assert res.approval_id
    out = await guard.resolve_approval(res.approval_id, approve=True, by="teacher")
    assert out.status == "rejected" and "4700.00" in (out.reason or "")
    assert mcp.writes() == []


async def test_refund_for_unpaid_payment_is_refused(
    guard: Guard, tenant: Tenant, store: Store, mcp: FakeMCP
) -> None:
    pid = mcp.add_payment("11200.00", status="pending")
    q = _package_refund(tenant, store, pid)
    res = await guard.call("create_refund", {"quote_id": q.id})
    assert res.approval_id
    out = await guard.resolve_approval(res.approval_id, approve=True, by="teacher")
    assert out.status == "rejected" and mcp.writes() == []


async def test_autopay_payment_needs_approval(
    guard: Guard, tenant: Tenant, store: Store, mcp: FakeMCP
) -> None:
    q = quote_charge(tenant, student_id="stu_007", lines=[ChargeLine("package_8")], kind="payment")
    store.save_quote(q)
    args = {"quote_id": q.id, "payment_method_id": "pm-1"}
    res = await guard.call("create_payment", args)
    assert res.status == "rejected" and "consent" in (res.reason or "")  # no consent
    guard.consent_for = lambda student_id: student_id == "stu_007"
    res = await guard.call("create_payment", args)
    assert res.status == "rejected" and "saved" in (res.reason or "")  # not our card
    store.save_payment_method("stu_007", "pm-1")
    res = await guard.call("create_payment", {**args, "save_payment_method": "required"})
    assert res.status == "rejected"  # save and charge at once
    res = await guard.call("create_payment", args)
    assert res.status == "pending_approval" and res.reason == "autopay"
    assert res.approval_id
    await guard.resolve_approval(res.approval_id, approve=True, by="teacher")
    [sent] = mcp.writes("create_payment")
    assert sent["payment_method_id"] == "pm-1" and sent["amount"]["value"] == "11200.00"
    assert mcp.writes("create_invoice") == []


async def test_lost_payment_response_is_not_retried_and_lists_candidates(
    guard: Guard, tenant: Tenant, store: Store, mcp: FakeMCP
) -> None:
    q = quote_charge(
        tenant,
        student_id="stu_002",
        lines=[ChargeLine("package_8")],
        kind="payment",
        now=lambda: NOW,
    )
    store.save_quote(q)
    mcp.transport_error_on.add("create_payment")
    res = await guard.call("create_payment", {"quote_id": q.id})
    # payments have no description in MCP: a same-amount payment is a candidate, not proof
    assert res.status == "unknown" and len(mcp.writes()) == 1
    assert res.data == {"candidates": list(mcp.payments)}
    assert store.operation_for(q.id) is None


async def test_lost_refund_response_is_found_by_tag(
    guard: Guard, tenant: Tenant, store: Store, mcp: FakeMCP
) -> None:
    pid = mcp.add_payment("11200.00")
    q = _package_refund(tenant, store, pid)
    mcp.transport_error_on.add("create_refund")
    res = await guard.call("create_refund", {"quote_id": q.id})
    assert res.approval_id
    out = await guard.resolve_approval(res.approval_id, approve=True, by="teacher")
    assert out.status == "ok" and len(mcp.writes()) == 1
    assert store.operation_for(q.id) is not None


async def test_lost_invoice_response_reports_unknown(
    guard: Guard, tenant: Tenant, store: Store, mcp: FakeMCP
) -> None:
    q = _invoice(tenant, store)
    mcp.transport_error_on.add("create_invoice")
    res = await guard.call("create_invoice", {"quote_id": q.id})
    # an unpaid invoice has no payment yet, so the tag cannot be found: say so, do not repeat
    assert res.status == "unknown" and "do not repeat" in (res.reason or "")
    assert len(mcp.writes()) == 1


async def test_yookassa_error_is_reported_not_swallowed(
    guard: Guard, tenant: Tenant, store: Store, mcp: FakeMCP
) -> None:
    q = _invoice(tenant, store)
    mcp.tool_error_on["create_invoice"] = "invalid_request\nreceipt"
    res = await guard.call("create_invoice", {"quote_id": q.id})
    assert res.status == "error" and "receipt" in (res.reason or "")
    assert store.operation_for(q.id) is None


def test_store_allows_one_operation_per_quote(tenant: Tenant, store: Store) -> None:
    q = _invoice(tenant, store)
    store.record_operation(q.id, "create_invoice", "in-1", "pending", None)
    with pytest.raises(DuplicateOperationError):
        store.record_operation(q.id, "create_invoice", "in-2", "pending", None)
