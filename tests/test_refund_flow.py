"""Step 4: a parent asks for a refund → quote by school rules → teacher approval →
create_refund with a receipt → parent told → refund receipt tracked. FakeMCP, scripted model."""

from __future__ import annotations

import json
from typing import Any

from billing_agent.agent.llm import ScriptedLLM, text, tool_use
from billing_agent.agent.loop import Event
from billing_agent.runtime import Runtime
from billing_agent.tenants import Tenant
from tests.fakes import FakeMCP
from tests.test_followups import DAY, runtime


def last_result(m: list[dict[str, Any]]) -> dict[str, Any]:
    return json.loads(m[-1]["content"][0]["content"])  # type: ignore[no-any-return]


async def paid_package(rt: Runtime, mcp: FakeMCP) -> str:
    """stu_002's package invoice, paid with a registered receipt. Returns our invoice id."""
    rt.llm = ScriptedLLM(
        [
            [tool_use("t1", "quote_charge", student_id="stu_002", kind="package_prepaid")],
            lambda m: [tool_use("t2", "create_invoice", quote_id=last_result(m)["quote_id"])],
            [text("Счёт отправлен.")],
        ]
    )
    result = await rt.run_event(Event("billing_scan"))
    assert json.loads(result.tool_calls[1].result)["status"] == "ok"
    [op] = rt.store.open_invoices("stu_002")
    mcp.pay_invoice(op.operation_id, receipt="succeeded")
    assert [e.kind for e in await rt.poll_once()] == ["paid"]
    assert "ФД № 3225890024" in rt.notifier.to("teacher")[-1].text  # type: ignore[attr-defined]
    return op.operation_id


async def test_refund_for_a_cancelled_lesson_end_to_end(tenant: Tenant) -> None:
    rt, mcp = runtime(tenant, DAY)
    invoice_id = await paid_package(rt, mcp)
    rt.llm = ScriptedLLM(
        [
            [
                tool_use(
                    "r1",
                    "quote_refund",
                    student_id="stu_002",
                    operation_id=invoice_id,
                    kind="lessons",
                    lesson_ids=["les_0037"],  # cancelled by the student two days ahead
                )
            ],
            lambda m: [tool_use("r2", "create_refund", quote_id=last_result(m)["quote_id"])],
            [text("Передал преподавателю.")],
        ]
    )
    result = await rt.handle_parent_message("par_002", "Верните, пожалуйста, за 19 ноября")
    sent = rt.llm.requests[0]["messages"][0]["content"]  # type: ignore[attr-defined]
    assert "parent_message" in sent and "stu_002" in sent
    quote = json.loads(result.tool_calls[0].result)
    assert quote["total"] == "1500.00" and quote["needs_approval"] is True
    pending = json.loads(result.tool_calls[1].result)
    assert pending["status"] == "pending_approval"
    assert mcp.writes("create_refund") == []  # nothing moves before the teacher
    card = rt.notifier.to("teacher")[-1]  # type: ignore[attr-defined]
    assert "Возврат" in card.text

    done = await rt.resolve_approval(pending["approval_id"], approve=True, by="tg:1")
    assert done.status == "ok"
    [args] = mcp.writes("create_refund")
    assert args["amount"]["value"] == "1500.00"
    assert args["receipt"]["items"][0]["amount"]["value"] == "1500.00"
    paid_payment = rt.store.operation_by_id(invoice_id)
    assert paid_payment is not None and args["payment_id"] == paid_payment.payment_id
    assert any("Возврат 1500.00" in m.text for m in rt.notifier.to("par_002"))  # type: ignore[attr-defined]

    assert await rt.poll_once() == []  # refund receipt still pending
    [refund] = rt.store.operations("create_refund", open_only=True)
    mcp.set_refund_receipt_status(refund.operation_id, "succeeded")
    assert [e.kind for e in await rt.poll_once()] == ["refund_done"]
    assert rt.store.operations("create_refund", open_only=True) == []
    assert any("Чек возврата" in m.text for m in rt.notifier.to("teacher"))  # type: ignore[attr-defined]

    # the same lesson cannot be refunded twice
    again, is_error = await rt_toolbox_quote(rt, mcp, invoice_id, ["les_0037"])
    assert is_error and "already refunded" in again


async def rt_toolbox_quote(
    rt: Runtime, mcp: FakeMCP, invoice_id: str, lessons: list[str]
) -> tuple[str, bool]:
    toolbox = await rt_toolbox(rt, mcp)
    return await toolbox.execute(
        "quote_refund",
        {
            "student_id": "stu_002",
            "operation_id": invoice_id,
            "kind": "lessons",
            "lesson_ids": lessons,
        },
    )


async def rt_toolbox(rt: Runtime, mcp: FakeMCP) -> Any:
    from billing_agent.agent.tools import Toolbox

    return Toolbox(rt.tenant, rt.school, rt.store, rt.guard(mcp), rt.notifier, mcp_tools=[])


async def test_refund_rules_and_sources(tenant: Tenant) -> None:
    rt, mcp = runtime(tenant, DAY)
    # no payment through us yet: nothing to refund to
    out, is_error = await rt_toolbox_quote(rt, mcp, "in-unknown", ["les_0037"])
    assert is_error and "paid invoice" in out
    invoice_id = await paid_package(rt, mcp)
    done_lesson = next(x.id for x in rt.school.lessons("stu_002") if x.status == "done")
    out, is_error = await rt_toolbox_quote(rt, mcp, invoice_id, [done_lesson])
    assert not is_error
    reply = json.loads(out)
    assert reply["refund"] is None and reply["decisions"][0]["refundable"] is False
    out, is_error = await rt_toolbox_quote(rt, mcp, invoice_id, ["les_0032"])  # stu_005's lesson
    assert is_error and "not this student's" in out
