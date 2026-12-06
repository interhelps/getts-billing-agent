"""Level 1 flow end to end with FakeMCP and a scripted model (no network, no API key)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from typing import Any

import pytest

from billing_agent.agent.llm import LLMResponse, LLMUnavailableError, ScriptedLLM, text, tool_use
from billing_agent.agent.loop import MAX_STEPS, Event, render_system_prompt
from billing_agent.agent.tools import Toolbox, mcp_tool_definitions
from billing_agent.billing.scan import student_status
from billing_agent.config import REPO_ROOT, Settings
from billing_agent.getts.seed_adapter import SeedSchool
from billing_agent.notify import RecordingNotifier
from billing_agent.runtime import Runtime
from billing_agent.store import Store
from billing_agent.tenants import Tenant
from tests.fakes import FakeMCP

NOW = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)  # 12:00 in Moscow, the seed's day
PII = ("Воронцов", "Тимофей", "Орлова", "@example.com", "79001234501")


def last_result(messages: list[dict[str, Any]], index: int = 0) -> Any:
    return json.loads(messages[-1]["content"][index]["content"])


@pytest.fixture
def mcp() -> FakeMCP:
    return FakeMCP(clock=NOW)


@pytest.fixture
def notifier() -> RecordingNotifier:
    return RecordingNotifier()


def make_runtime(
    tenant: Tenant, mcp: FakeMCP, notifier: RecordingNotifier, llm: Any = None
) -> Runtime:
    school = SeedSchool(
        REPO_ROOT / "data/seed/getts.json",
        timezone=tenant.school.timezone,
        today=date(2026, 12, 7),
        clock=lambda: NOW,
    )
    return Runtime(
        Settings(_env_file=None),  # type: ignore[call-arg]
        tenant,
        notifier=notifier,
        school=school,
        store=Store(":memory:"),
        llm=llm,
        mcp_factory=lambda: mcp,
        clock=lambda: NOW,
    )


def weekly_debt_turns() -> list[Any]:
    def quote(messages: list[dict[str, Any]]) -> list[Any]:
        ctx = last_result(messages)
        ids = [
            x["lesson_id"]
            for x in ctx["lessons"]
            if x["status"] == "done"
            and x["billing"] == "per_lesson"
            and not x["paid"]
            and not x["on_open_invoice"]
        ]
        return [
            tool_use(
                "t3", "quote_charge", student_id="stu_001", kind="lessons_done", lesson_ids=ids
            )
        ]

    def invoice(messages: list[dict[str, Any]]) -> list[Any]:
        q = last_result(messages)
        # the model tries to set its own amount: the guard must ignore it
        return [
            tool_use(
                "t4",
                "create_invoice",
                quote_id=q["quote_id"],
                amount={"value": "1.00", "currency": "RUB"},
            )
        ]

    def message(messages: list[dict[str, Any]]) -> list[Any]:
        url = last_result(messages)["data"]["url"]
        return [
            tool_use(
                "t5",
                "send_message",
                recipient_id="par_001",
                student_id="stu_001",
                kind="invoice",
                text=f"{{parent_name}}, здравствуйте. Счёт за 3 занятия {{student_name}}: "
                "4500.00 ₽. "
                f"Оплатить до 10 декабря: {url}",
            )
        ]

    return [
        [tool_use("t1", "list_students", filter="due")],
        [tool_use("t2", "get_student_context", student_id="stu_001")],
        quote,
        invoice,
        message,
        [text("Выставлен счёт stu_001 на 4500.00 ₽, ссылка отправлена родителю.")],
    ]


async def test_weekly_debt_invoice_then_payment_and_receipt(
    tenant: Tenant, mcp: FakeMCP, notifier: RecordingNotifier
) -> None:
    llm = ScriptedLLM(weekly_debt_turns())
    rt = make_runtime(tenant, mcp, notifier, llm)

    result = await rt.run_event(Event("billing_scan", {"trigger": "test"}))

    assert result.stop == "end_turn" and result.steps == 6
    assert not any(c.is_error for c in result.tool_calls), result.tool_calls
    [sent] = mcp.writes("create_invoice")
    assert sent["amount"] == {"value": "4500.00", "currency": "RUB"}
    assert sent["cart"][0]["quantity"] == 3
    [to_parent] = notifier.to("par_001")
    assert "Елена" in to_parent.text and "Тимофей" in to_parent.text
    assert "https://yookassa.ru/my/i/" in to_parent.text
    # the model saw no names or contacts, and the cached prefix stayed the same
    seen = json.dumps([r["messages"] for r in llm.requests], ensure_ascii=False)
    assert not any(p in seen for p in PII)
    assert len({r["system"] for r in llm.requests}) == 1

    # payment tracker: pending → paid → receipt pending → receipt succeeded
    [op] = rt.store.open_invoices()
    assert await rt.poll_once() == []
    pid = mcp.pay_invoice(op.operation_id, receipt="pending")
    assert [e.kind for e in await rt.poll_once()] == ["receipt_pending"]
    assert rt.store.paid_lesson_ids() == set()
    mcp.set_receipt_status(pid, "succeeded")
    assert [e.kind for e in await rt.poll_once()] == ["paid"]
    assert rt.store.open_invoices() == []
    assert len(rt.store.paid_lesson_ids()) == 3
    assert any("Оплачено" in m.text for m in notifier.to("teacher"))
    assert any("спасибо" in m.text for m in notifier.to("par_001"))
    assert student_status(rt.school, rt.store, "stu_001", rt.school.now()).unpaid_lessons == ()
    # nothing left to poll: no MCP session is opened
    sessions = mcp.sessions
    assert await rt.poll_once() == [] and mcp.sessions == sessions


async def test_lessons_on_an_open_invoice_cannot_be_quoted_again(
    tenant: Tenant, mcp: FakeMCP, notifier: RecordingNotifier
) -> None:
    turns = weekly_debt_turns()[:4]
    turns.append(
        [
            tool_use(
                "t9",
                "quote_charge",
                student_id="stu_001",
                kind="lessons_done",
                lesson_ids=["les_0065"],
            )
        ]
    )
    rt = make_runtime(tenant, mcp, notifier, ScriptedLLM(turns))
    result = await rt.run_event(Event("billing_scan"))
    assert result.tool_calls[-1].is_error
    assert "open invoice" in result.tool_calls[-1].result
    assert len(mcp.writes()) == 1


async def test_two_packages_wait_for_the_teacher_then_go_out(
    tenant: Tenant, mcp: FakeMCP, notifier: RecordingNotifier
) -> None:
    turns: list[Any] = [
        [
            tool_use(
                "t1",
                "quote_charge",
                student_id="stu_005",
                kind="package_prepaid",
                also_student_ids=["stu_006"],
            )
        ],
        lambda m: [tool_use("t2", "create_invoice", quote_id=last_result(m)["quote_id"])],
        [text("Продление двух пакетов ждёт подтверждения преподавателя.")],
    ]
    rt = make_runtime(tenant, mcp, notifier, ScriptedLLM(turns))
    result = await rt.run_event(Event("billing_scan"))

    quote = json.loads(result.tool_calls[0].result)
    assert quote["total"] == "22400.00" and quote["needs_approval"] is True
    pending = json.loads(result.tool_calls[1].result)
    assert pending["status"] == "pending_approval" and pending["reason"] == "nonstandard"
    assert mcp.writes() == []
    [card] = notifier.to("teacher")
    assert card.buttons and card.buttons[0][1] == f"apr:y:{pending['approval_id']}"
    assert "22400.00" in card.text

    done = await rt.resolve_approval(pending["approval_id"], approve=True, by="tg:1")
    assert done.status == "ok"
    [sent] = mcp.writes("create_invoice")
    assert sent["amount"]["value"] == "22400.00" and len(sent["cart"]) == 2
    assert any("Оплатить" in m.text for m in notifier.to("par_005"))
    again = await rt.resolve_approval(pending["approval_id"], approve=True, by="tg:1")
    assert again.status == "rejected" and len(mcp.writes()) == 1


async def toolbox_for(rt: Runtime, mcp: FakeMCP) -> Toolbox:
    return Toolbox(
        tenant=rt.tenant,
        school=rt.school,
        store=rt.store,
        guard=rt.guard(mcp),
        notifier=rt.notifier,
        mcp_tools=mcp_tool_definitions(await mcp.list_tools()),
    )


async def test_domain_tool_guardrails(
    tenant: Tenant, mcp: FakeMCP, notifier: RecordingNotifier
) -> None:
    rt = make_runtime(tenant, mcp, notifier)
    tb = await toolbox_for(rt, mcp)

    out, err = await tb.execute(
        "quote_charge",
        {"student_id": "stu_001", "kind": "lessons_done", "lesson_ids": ["les_0001"]},
    )
    assert err and "not chargeable" in out  # another student's lesson
    out, err = await tb.execute(
        "send_message",
        {"recipient_id": "par_002", "student_id": "stu_001", "kind": "info", "text": "x"},
    )
    assert err and "not the parent" in out
    reminder = {
        "recipient_id": "par_002",
        "student_id": "stu_002",
        "kind": "reminder",
        "text": "Напоминаем",
    }
    out, err = await tb.execute("send_message", reminder)
    assert err and "nothing to remind" in out  # no unpaid invoice yet
    out, _ = await tb.execute("quote_charge", {"student_id": "stu_002", "kind": "package_prepaid"})
    out, err = await tb.execute("create_invoice", {"quote_id": json.loads(out)["quote_id"]})
    assert not err, out
    assert (await tb.execute("send_message", reminder))[1] is False
    out, err = await tb.execute("send_message", reminder)
    assert err and "24 hours" in out
    out, err = await tb.execute("mark_paid", {"student_id": "stu_001", "operation_id": "in-x"})
    assert err
    out, err = await tb.execute("no_such_tool", {})
    assert err
    out, err = await tb.execute("get_student_context", {"student_id": "stu_001", "extra": 1})
    assert err and "bad arguments" in out


async def test_parent_messages_reach_the_model_without_names(
    tenant: Tenant, mcp: FakeMCP, notifier: RecordingNotifier
) -> None:
    rt = make_runtime(tenant, mcp, notifier)
    tb = await toolbox_for(rt, mcp)
    out, err = await tb.execute("get_student_context", {"student_id": "stu_005"})
    assert not err
    assert not any(p in out for p in PII)
    assert "{student_name}" in out


def test_create_tools_ask_only_for_quote_id(tenant: Tenant) -> None:
    import asyncio

    defs = {d["name"]: d for d in mcp_tool_definitions(asyncio.run(FakeMCP().list_tools()))}
    assert len(defs) == 9
    for name in ("create_invoice", "create_payment", "create_refund"):
        props = defs[name]["input_schema"]["properties"]
        assert defs[name]["input_schema"]["required"] == ["quote_id"]
        assert not {"amount", "receipt", "cart", "description"} & set(props)
    assert "save_payment_method" in defs["create_payment"]["input_schema"]["properties"]
    assert list(defs) == sorted(defs)


def test_system_prompt_is_rendered_and_stable(tenant: Tenant) -> None:
    prompt = render_system_prompt(tenant)
    assert "{{" not in prompt and "GETTS" in prompt and "12000.00" in prompt
    assert prompt == render_system_prompt(tenant)


async def test_loop_stops_at_the_step_limit(
    tenant: Tenant, mcp: FakeMCP, notifier: RecordingNotifier
) -> None:
    turns: list[Any] = [[tool_use(f"t{n}", "list_students", filter="all")] for n in range(20)]
    rt = make_runtime(tenant, mcp, notifier, ScriptedLLM(turns))
    result = await rt.run_event(Event("billing_scan"))
    assert result.stop == "max_steps" and result.steps == MAX_STEPS


async def test_no_model_and_failing_model(
    tenant: Tenant, mcp: FakeMCP, notifier: RecordingNotifier
) -> None:
    rt = make_runtime(tenant, mcp, notifier)
    rt.llm = None
    assert (await rt.run_event(Event("billing_scan"))).stop == "no_llm"

    class Down:
        async def create(self, **_: Any) -> LLMResponse:
            raise LLMUnavailableError("model API is unreachable")

    rt.llm = Down()
    result = await rt.run_event(Event("billing_scan"))
    assert result.stop == "llm_unavailable" and mcp.writes() == []
    with pytest.raises(ValueError):
        await rt.run_event(Event("delete_all"))


async def test_tracker_reports_unpaid_expired_invoice(
    tenant: Tenant, mcp: FakeMCP, notifier: RecordingNotifier
) -> None:
    rt = make_runtime(tenant, mcp, notifier, ScriptedLLM(weekly_debt_turns()))
    await rt.run_event(Event("billing_scan"))
    [op] = rt.store.open_invoices()
    mcp.invoices[op.operation_id]["status"] = "canceled"
    events = await rt.poll_once()
    assert [e.kind for e in events] == ["invoice_closed"]
    assert rt.store.open_invoices() == []
    assert rt.store.paid_lesson_ids() == set()
    # the lessons can be invoiced again
    assert len(student_status(rt.school, rt.store, "stu_001", rt.school.now()).unpaid_lessons) == 3
