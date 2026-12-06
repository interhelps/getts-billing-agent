"""Autopay for stu_007 (parent consent on file): first payment saves the card on the YooKassa
page, the next renewal charges the saved card. Both wait for the teacher. FakeMCP, scripted."""

from __future__ import annotations

import json
from typing import Any

from billing_agent.agent.llm import ScriptedLLM, text, tool_use
from billing_agent.agent.loop import Event
from billing_agent.runtime import Runtime
from billing_agent.tenants import Tenant
from tests.test_followups import DAY, runtime
from tests.test_refund_flow import last_result


def renewal(**payment_args: Any) -> ScriptedLLM:
    return ScriptedLLM(
        [
            [
                tool_use(
                    "a1",
                    "quote_charge",
                    student_id="stu_007",
                    kind="package_prepaid",
                    channel="payment",
                )
            ],
            lambda m: [
                tool_use(
                    "a2", "create_payment", quote_id=last_result(m)["quote_id"], **payment_args
                )
            ],
            [text("Ждёт подтверждения.")],
        ]
    )


async def approve_last(rt: Runtime, result: Any) -> dict[str, Any]:
    pending = json.loads(result.tool_calls[1].result)
    assert pending["status"] == "pending_approval" and pending["reason"] == "autopay"
    done = await rt.resolve_approval(pending["approval_id"], approve=True, by="tg:1")
    assert done.status == "ok"
    return done.data  # type: ignore[return-value]


async def test_autopay_saves_card_then_charges_it(tenant: Tenant) -> None:
    rt, mcp = runtime(tenant, DAY, renewal(save_payment_method="required"))
    # 1. first payment: the card is saved on the payment page
    first = await approve_last(rt, await rt.run_event(Event("billing_scan")))
    [sent] = mcp.writes("create_payment")
    assert sent["save_payment_method"] == "optional"  # the parent decides on the page
    assert sent["amount"]["value"] == "11200.00" and sent["receipt"]["items"]
    link = [m.text for m in rt.notifier.to("par_006")]  # type: ignore[attr-defined]
    assert any(first["confirmation"]["confirmation_url"] in t for t in link)

    method = mcp.pay_payment(first["id"])
    assert method and [e.kind for e in await rt.poll_once()] == []  # receipt pending
    assert rt.store.payment_method_for("stu_007") == method
    mcp.set_receipt_status(first["id"], "succeeded")
    assert [e.kind for e in await rt.poll_once()] == ["paid"]

    # 2. next renewal: the saved card, no parent action
    rt.llm = renewal(payment_method_id=method)
    second = await approve_last(rt, await rt.run_event(Event("billing_scan")))
    assert second["status"] == "succeeded"
    assert mcp.writes("create_payment")[-1]["payment_method_id"] == method
    assert any("Автоплатёж" in m.text for m in rt.notifier.to("teacher"))  # type: ignore[attr-defined]
    mcp.set_receipt_status(second["id"], "succeeded")
    assert [e.kind for e in await rt.poll_once()] == ["paid"]
    assert mcp.writes("create_invoice") == []


async def test_autopay_refused_without_consent_or_with_a_foreign_card(tenant: Tenant) -> None:
    # stu_002's parent gave no consent
    rt, mcp = runtime(tenant, DAY)
    rt.llm = ScriptedLLM(
        [
            [
                tool_use(
                    "a1",
                    "quote_charge",
                    student_id="stu_002",
                    kind="package_prepaid",
                    channel="payment",
                )
            ],
            lambda m: [
                tool_use(
                    "a2",
                    "create_payment",
                    quote_id=last_result(m)["quote_id"],
                    save_payment_method="optional",
                )
            ],
            [text("Нет согласия.")],
        ]
    )
    result = await rt.run_event(Event("billing_scan"))
    refused = json.loads(result.tool_calls[1].result)
    assert refused["status"] == "rejected" and "consent" in refused["reason"]
    assert mcp.writes() == []

    rt.llm = renewal(payment_method_id="pm-invented")
    result = await rt.run_event(Event("billing_scan"))
    refused = json.loads(result.tool_calls[1].result)
    assert refused["status"] == "rejected" and "saved" in refused["reason"]
    assert mcp.writes() == []
