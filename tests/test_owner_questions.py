"""Step 6: the owner asks about money. Totals come from ``school_report`` (code adds them),
names reach the owner only through ``{name:…}`` placeholders. FakeMCP, scripted model."""

from __future__ import annotations

import json
from decimal import Decimal

from billing_agent.agent.llm import ScriptedLLM, text, tool_use
from billing_agent.agent.tools import render_names
from billing_agent.tenants import Tenant
from tests.test_agent_flows import toolbox_for
from tests.test_followups import DAY, runtime
from tests.test_refund_flow import paid_package


async def test_school_report_totals(tenant: Tenant) -> None:
    rt, mcp = runtime(tenant, DAY)
    await paid_package(rt, mcp)
    out, err = await (await toolbox_for(rt, mcp)).execute("school_report", {})
    assert not err
    report = json.loads(out)
    [paid_op] = rt.store.operations("create_invoice", student_id="stu_002")
    quote = rt.store.get_quote(paid_op.quote_id)
    assert quote is not None
    assert report["paid"] == {"amount": str(quote.total), "count": 1}
    assert report["pending"]["count"] == 0
    assert report["refunded"]["amount"] == "0.00"
    debt = report["not_invoiced"]
    assert debt["items"], "the seed has done lessons without an invoice"
    assert Decimal(debt["amount"]) == sum(Decimal(d["amount"]) for d in debt["items"])
    assert report["unpaid_total"] == debt["amount"]
    assert "stu_005" in report["packages_due"]


async def test_owner_question_answer_gets_names(tenant: Tenant) -> None:
    rt, _ = runtime(tenant, DAY)
    rt.llm = ScriptedLLM(
        [
            [tool_use("o1", "school_report")],
            [text("Не оплачено: {name:stu_001} — 3000.00 ₽.")],
        ]
    )
    result = await rt.handle_owner_question("Кто не оплатил?")
    sent = rt.llm.requests[0]["messages"][0]["content"]  # type: ignore[attr-defined]
    assert "owner_question" in sent
    assert json.loads(result.tool_calls[0].result)["currency"] == "RUB"
    answer = rt.for_staff(result.summary)
    assert "{name:" not in answer
    assert rt.school.display_name("stu_001") in answer


async def test_send_message_to_owner_needs_no_student(tenant: Tenant) -> None:
    rt, mcp = runtime(tenant, DAY)
    tb = await toolbox_for(rt, mcp)
    out, err = await tb.execute(
        "send_message", {"recipient_id": "owner", "kind": "info", "text": "Итог: {name:stu_001}"}
    )
    assert not err, out
    [msg] = rt.notifier.to("owner")  # type: ignore[attr-defined]
    assert rt.school.display_name("stu_001") in msg.text
    out, err = await tb.execute(
        "send_message", {"recipient_id": "par_002", "kind": "info", "text": "Здравствуйте"}
    )
    assert err and "student_id" in out


def test_render_names_leaves_unknown_ids(tenant: Tenant) -> None:
    rt, _ = runtime(tenant, DAY)
    assert render_names("{name:stu_999} и {name:par_002}", rt.school).startswith("stu_999 и ")
