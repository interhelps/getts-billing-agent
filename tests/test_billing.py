"""Invariants of money in code: pricing, receipts, refunds, tags."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from billing_agent.billing.dedupe import (
    ALPHABET,
    find_payment_candidates,
    find_refund_by_tag,
    find_tag,
    has_tag,
    new_tag,
)
from billing_agent.billing.money import MoneyError, amount_obj, fmt, parse_amount, to_money
from billing_agent.billing.pricing import ChargeLine, PricingError, quote_charge
from billing_agent.billing.receipt import (
    Customer,
    ReceiptError,
    build_cart,
    build_receipt,
    check_receipt,
)
from billing_agent.billing.refunds import (
    LessonInfo,
    RefundError,
    lesson_decision,
    package_refund_amount,
    quote_lesson_refund,
    quote_package_refund,
    refundable_balance,
)
from billing_agent.config import REPO_ROOT
from billing_agent.tenants import Tenant
from tests.conftest import NOW
from tests.fakes import FakeMCP

EMAIL = Customer(email="sandbox-test@example.com")
LESSONS3 = ChargeLine("lesson_60", ("les_1", "les_2", "les_3"))


# money
@pytest.mark.parametrize("bad", [1500.0, True, "15.001", "-1.00", "abc", "NaN", "Infinity"])
def test_to_money_rejects_float_and_bad_values(bad: Any) -> None:
    with pytest.raises(MoneyError):
        to_money(bad)


def test_money_formats_with_two_decimals() -> None:
    assert fmt(Decimal("1500")) == "1500.00"
    assert amount_obj(Decimal("0.5")) == {"value": "0.50", "currency": "RUB"}
    assert parse_amount({"value": "3000.00", "currency": "RUB"}) == Decimal("3000.00")
    with pytest.raises(MoneyError):
        parse_amount({"value": "1.00", "currency": "USD"})


# pricing
def test_weekly_debt_quote_is_regular_and_tagged(tenant: Tenant) -> None:
    q = quote_charge(tenant, student_id="stu_001", lines=[LESSONS3], now=lambda: NOW)
    assert q.total == Decimal("4500.00")
    assert q.category == "regular"
    assert q.items[0].quantity == 3 and q.items[0].unit_price == Decimal("1500.00")
    assert q.items[0].payment_mode == "full_payment"
    assert re.fullmatch(rf"GETTS-[{ALPHABET}]{{4}}", q.tag)
    assert q.description.startswith(q.tag) and len(q.description) <= 128
    assert q.lesson_ids == ("les_1", "les_2", "les_3")


def test_package_quote_is_prepayment(tenant: Tenant) -> None:
    q = quote_charge(tenant, student_id="stu_002", lines=[ChargeLine("package_8")])
    assert q.total == Decimal("11200.00")
    assert q.items[0].quantity == 1 and q.items[0].payment_mode == "full_prepayment"


def test_two_packages_are_nonstandard(tenant: Tenant) -> None:
    q = quote_charge(
        tenant, student_id="stu_005", lines=[ChargeLine("package_8"), ChargeLine("package_8")]
    )
    assert q.total == Decimal("22400.00")
    assert q.category == "nonstandard"


@pytest.mark.parametrize(
    "lines",
    [
        [],
        [ChargeLine("lesson_999", ("les_1",))],
        [ChargeLine("lesson_60", ())],
        [ChargeLine("lesson_60", ("les_1", "les_1"))],
        [ChargeLine("lesson_60", ("les_1",)), ChargeLine("lesson_60", ("les_1",))],
        [ChargeLine("package_8", ("les_1",))],
    ],
)
def test_bad_charge_lines_are_refused(tenant: Tenant, lines: list[ChargeLine]) -> None:
    with pytest.raises(PricingError):
        quote_charge(tenant, student_id="stu_001", lines=lines)


def test_sandbox_prefix_goes_into_the_tag(tenant: Tenant) -> None:
    q = quote_charge(tenant, student_id="stu_001", lines=[LESSONS3], tag_prefix="DEMO-J7K2")
    assert q.tag.startswith("DEMO-J7K2-")


# receipt
def test_receipt_total_equals_quote_and_amount_is_per_unit(tenant: Tenant) -> None:
    q = quote_charge(tenant, student_id="stu_001", lines=[LESSONS3])
    receipt = build_receipt(tenant, q.items, EMAIL)
    check_receipt(receipt, q.total)
    item = receipt["items"][0]
    assert item["amount"] == {"value": "1500.00", "currency": "RUB"}
    assert item["quantity"] == 3 and item["measure"] == "piece"
    assert receipt["internet"] is True
    assert receipt["customer"] == {"email": "sandbox-test@example.com"}
    assert build_cart(q.items) == [
        {
            "description": q.items[0].description,
            "price": {"value": "1500.00", "currency": "RUB"},
            "quantity": 3,
        }
    ]


def _broken(tenant: Tenant, mutate: Any) -> tuple[dict[str, Any], Decimal]:
    q = quote_charge(tenant, student_id="stu_001", lines=[LESSONS3])
    receipt = build_receipt(tenant, q.items, EMAIL)
    mutate(receipt)
    return receipt, q.total


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r: r["items"][0].update(amount={"value": "1499.99", "currency": "RUB"}),
        lambda r: r["items"][0].update(measure="hour"),
        lambda r: r["items"][0].update(quantity=1.5),
        lambda r: r["items"][0].update(description="x" * 129),
        lambda r: r["items"][0].update(vat_code=13),
        lambda r: r.update(internet=False),
        lambda r: r.update(customer={}),
        lambda r: r.update(customer={"phone": "+79001234567"}),
        lambda r: r.update(items=[]),
    ],
)
def test_check_receipt_refuses_broken_receipts(tenant: Tenant, mutate: Any) -> None:
    receipt, total = _broken(tenant, mutate)
    with pytest.raises(ReceiptError):
        check_receipt(receipt, total)


def test_check_receipt_refuses_one_kopeck_off(tenant: Tenant) -> None:
    receipt, total = _broken(tenant, lambda r: None)
    with pytest.raises(ReceiptError, match=r"4500\.00"):
        check_receipt(receipt, total + Decimal("0.01"))


def test_customer_needs_a_valid_contact() -> None:
    assert Customer(phone="79001234567").to_api() == {"phone": "79001234567"}
    for bad in ({}, {"phone": "89001234567"}, {"email": "no-at-sign"}):
        with pytest.raises(ValidationError):
            Customer(**bad)


# refunds
START = datetime(2026, 12, 3, 15, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("status", "before", "ok"),
    [
        ("cancelled_by_student", timedelta(hours=24), True),
        ("cancelled_by_student", timedelta(hours=23, minutes=59), False),
        ("cancelled_by_teacher", timedelta(hours=1), True),
        ("done", None, False),
        ("scheduled", None, False),
    ],
)
def test_lesson_refund_rule(status: str, before: timedelta | None, ok: bool) -> None:
    cancelled = START - before if before else None
    assert lesson_decision(LessonInfo("les_1", START, status, cancelled)).refundable is ok


def test_package_refund_matches_seed_scenario(tenant: Tenant) -> None:
    # refund_request: 11200.00 - 4 done x 1500.00 = 5200.00
    amount = package_refund_amount(
        tenant, package_code="package_8", single_code="lesson_60", done=4
    )
    assert amount == Decimal("5200.00")
    assert (
        package_refund_amount(tenant, package_code="package_8", single_code="lesson_60", done=8)
        == 0
    )
    with pytest.raises(RefundError):
        package_refund_amount(tenant, package_code="lesson_60", single_code="lesson_60", done=1)
    q = quote_package_refund(
        tenant,
        student_id="stu_003",
        payment_id="p" * 36,
        package_code="package_8",
        single_code="lesson_60",
        done=4,
    )
    assert q is not None and q.total == Decimal("5200.00") and q.kind == "refund"
    assert q.items[0].payment_mode == "full_prepayment"
    assert len(q.description) <= 250 and q.tag in q.description


def test_lesson_refund_quote_only_counts_refundable_lessons(tenant: Tenant) -> None:
    lessons = [
        LessonInfo("les_1", START, "cancelled_by_student", START - timedelta(hours=30)),
        LessonInfo("les_2", START, "cancelled_by_student", START - timedelta(hours=2)),
    ]
    q, decisions = quote_lesson_refund(
        tenant, student_id="stu_008", payment_id="p" * 36, lessons=lessons, single_code="lesson_60"
    )
    assert q is not None and q.total == Decimal("1500.00") and q.lesson_ids == ("les_1",)
    assert [d.refundable for d in decisions] == [True, False]
    late = quote_lesson_refund(
        tenant,
        student_id="stu_008",
        payment_id="p" * 36,
        lessons=lessons[1:],
        single_code="lesson_60",
    )
    assert late[0] is None


def test_refundable_balance_counts_succeeded_and_pending() -> None:
    payment = {"status": "succeeded", "amount": {"value": "11200.00", "currency": "RUB"}}
    refunds = [
        {"status": "succeeded", "amount": {"value": "1500.00", "currency": "RUB"}},
        {"status": "pending", "amount": {"value": "1500.00", "currency": "RUB"}},
        {"status": "canceled", "amount": {"value": "5000.00", "currency": "RUB"}},
    ]
    assert refundable_balance(payment, refunds) == Decimal("8200.00")
    with pytest.raises(RefundError):
        refundable_balance({**payment, "status": "pending"}, [])


# tags
def test_tags_are_unambiguous_and_matched_exactly() -> None:
    tag = new_tag("GETTS")
    assert re.fullmatch(rf"GETTS-[{ALPHABET}]{{4}}", tag)
    assert not set(tag[6:]) & set("01IO")
    assert has_tag(f"{tag} Занятие", tag)
    assert not has_tag(f"{tag}X Занятие", tag)
    assert not has_tag(f"X{tag}", tag)
    assert find_tag("оплата GETTS-K7QM за неделю", "GETTS") == "GETTS-K7QM"
    assert find_tag("DEMO-J7K2-K7QM", "GETTS") is None
    with pytest.raises(ValueError):
        new_tag("getts")


async def test_payment_candidates_match_amount_and_time_only() -> None:
    mcp = FakeMCP(page_size=2, clock=NOW)
    for _ in range(3):
        mcp.add_payment("100.00")
    mcp.add_payment("11200.00", status="canceled")
    target = mcp.add_payment("11200.00")
    found = await find_payment_candidates(
        mcp.call_tool, amount="11200.00", since=NOW - timedelta(minutes=1)
    )
    assert [p["id"] for p in found] == [target]
    assert len([c for c in mcp.calls if c[0] == "get_payments"]) == 3
    later = await find_payment_candidates(
        mcp.call_tool, amount="11200.00", since=NOW + timedelta(minutes=1)
    )
    assert later == []


async def test_refund_found_by_tag() -> None:
    mcp = FakeMCP()
    pid = mcp.add_payment("3000.00")
    mcp.add_refund(pid, "1500.00", description="GETTS-AAA2 other")
    rid = mcp.add_refund(pid, "1500.00", description="GETTS-K7QM Возврат")
    found = await find_refund_by_tag(mcp.call_tool, "GETTS-K7QM", payment_id=pid)
    assert found is not None and found["id"] == rid
    assert await find_refund_by_tag(mcp.call_tool, "GETTS-ZZZZ", payment_id=pid) is None


def test_real_payment_responses_have_no_description() -> None:
    """Why tags cannot be searched in payments (captured from the test shop, 5 December)."""
    fixtures = REPO_ROOT / "tests" / "fixtures"
    payment = json.loads((fixtures / "get_payment_paid.json").read_text())["data"]
    listed = json.loads((fixtures / "get_payments_one.json").read_text())["data"]["items"][0]
    invoice = json.loads((fixtures / "get_invoice_paid.json").read_text())["data"]
    assert "description" not in payment and "description" not in listed
    assert invoice["payment_details"]["id"] == payment["id"]
    receipt = json.loads((fixtures / "get_receipts_paid.json").read_text())["data"]["items"][0]
    item = receipt["items"][0]
    assert item["amount"]["value"] == "1500.00" and item["quantity"] == 2
    assert receipt["tax_system_code"] == 2 and item["vat_code"] == 1


def test_real_refund_responses_carry_the_tag_and_reduce_the_balance() -> None:
    """Captured from the test shop: refunds keep description, so the tag search works."""
    fixtures = REPO_ROOT / "tests" / "fixtures"
    refunds = json.loads((fixtures / "get_refunds_one.json").read_text())["data"]["items"]
    payment = json.loads((fixtures / "get_payment_paid.json").read_text())["data"]
    assert find_tag(refunds[0]["description"], "GETTS") is None  # probe tag P003 is not 4 chars
    assert has_tag(refunds[0]["description"], "GETTS-P003")
    assert refundable_balance(payment, refunds) == Decimal("1500.00")
    receipt = json.loads((fixtures / "get_receipts_refund.json").read_text())["data"]["items"][0]
    assert receipt["type"] == "refund" and receipt["refund_id"] == refunds[0]["id"]
