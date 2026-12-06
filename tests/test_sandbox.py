"""Jury sandboxes: own school, store and tag per chat; limits; test cards next to links."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

import pytest

from billing_agent.agent.llm import ScriptedLLM, text, tool_use
from billing_agent.agent.loop import Event
from billing_agent.config import Settings
from billing_agent.notify import RecordingNotifier
from billing_agent.sandbox import (
    RUNS_PER_HOUR,
    SANDBOXES_PER_USER_PER_DAY,
    TEST_CARDS,
    SandboxLimitError,
    SandboxManager,
)
from billing_agent.tenants import load_tenant
from tests.fakes import FakeMCP
from tests.test_followups import DAY
from tests.test_refund_flow import last_result


def manager(llm: Any = None) -> tuple[SandboxManager, FakeMCP, dict[int, RecordingNotifier]]:
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    mcp = FakeMCP(clock=DAY)
    chats: dict[int, RecordingNotifier] = {}

    def notifier_for(chat_id: int) -> RecordingNotifier:
        return chats.setdefault(chat_id, RecordingNotifier())

    now = [DAY]
    m = SandboxManager(
        settings,
        notifier_for=notifier_for,
        llm=llm,
        mcp_factory=lambda: mcp,
        clock=lambda: now[0],
    )
    m._now = now  # type: ignore[attr-defined]
    return m, mcp, chats


def test_demo_profile_is_a_second_school_without_code_changes() -> None:
    tenant = load_tenant("demo-school", settings=Settings(_env_file=None))  # type: ignore[call-arg]
    assert tenant.school.id == "demo" and tenant.invoice.description_prefix == "DEMO"
    assert tenant.reminders.quiet_hours == ("00:00", "00:00")


async def test_sandbox_has_its_own_school_tag_and_receipt_contact() -> None:
    llm = ScriptedLLM(
        [
            [tool_use("s1", "quote_charge", student_id="stu_002", kind="package_prepaid")],
            lambda m: [tool_use("s2", "create_invoice", quote_id=last_result(m)["quote_id"])],
            lambda m: [
                tool_use(
                    "s3",
                    "send_message",
                    recipient_id="par_002",
                    student_id="stu_002",
                    kind="invoice",
                    text="Счёт: " + last_result(m)["data"]["url"],
                )
            ],
            [text("Готово.")],
        ]
    )
    m, mcp, chats = manager(llm)
    sandbox = m.create(chat_id=10, user_id=1)
    assert [s.id for s in sandbox.runtime.school.students()] == [
        "stu_001",
        "stu_002",
        "stu_004",
        "stu_009",
    ]
    assert sandbox.runtime.school.now() == DAY  # seed dates moved to today

    result = await m.run(sandbox, Event("billing_scan"))
    assert json.loads(result.tool_calls[1].result)["status"] == "ok"
    [args] = mcp.writes("create_invoice")
    assert args["description"].startswith(f"DEMO-{sandbox.code}-")
    assert args["receipt"]["customer"] == {"email": f"sandbox-{sandbox.code.lower()}@example.com"}
    [parent] = chats[10].to("par_002")
    assert parent.text.endswith(TEST_CARDS)

    other = m.create(chat_id=20, user_id=2)
    assert other.runtime.store.open_invoices() == []  # sandboxes never see each other


def test_limits_per_user_and_per_hour() -> None:
    m, _, _ = manager()
    for _ in range(SANDBOXES_PER_USER_PER_DAY):
        sandbox = m.reset(chat_id=10, user_id=1)
    with pytest.raises(SandboxLimitError):
        m.reset(chat_id=10, user_id=1)
    m._now[0] = DAY + timedelta(days=1, minutes=1)  # type: ignore[attr-defined]
    sandbox = m.reset(chat_id=10, user_id=1)

    for _ in range(RUNS_PER_HOUR):
        m.check_run(sandbox)
    with pytest.raises(SandboxLimitError):
        m.check_run(sandbox)
    m._now[0] += timedelta(hours=1, minutes=1)  # type: ignore[attr-defined]
    m.check_run(sandbox)


async def test_write_limit_per_sandbox() -> None:
    m, mcp, _ = manager()
    sandbox = m.create(chat_id=10, user_id=1)
    rt = sandbox.runtime
    rt.write_limits["create_invoice"] = 1

    def turns() -> list[Any]:
        return [
            [tool_use("a", "quote_charge", student_id="stu_002", kind="package_prepaid")],
            lambda msgs: [tool_use("b", "create_invoice", quote_id=last_result(msgs)["quote_id"])],
            [text("ok")],
        ]

    rt.llm = ScriptedLLM(turns())
    await rt.run_event(Event("billing_scan"))
    rt.store.close_operation(rt.store.open_invoices()[0].quote_id)
    rt.llm = ScriptedLLM(turns())
    result = await rt.run_event(Event("billing_scan"))
    refused = json.loads(result.tool_calls[1].result)
    assert refused["status"] == "rejected" and "limit" in refused["reason"]
    assert len(mcp.writes("create_invoice")) == 1


async def test_polling_only_for_active_sandboxes() -> None:
    m, _, _ = manager()
    m.create(chat_id=10, user_id=1)
    assert len(m.active()) == 1
    m._now[0] = DAY + timedelta(minutes=31)  # type: ignore[attr-defined]
    assert m.active() == []
    m._now[0] = DAY + timedelta(hours=25)  # type: ignore[attr-defined]
    m.cleanup()
    assert m.sandboxes == {}


async def test_journal_page_per_sandbox_token() -> None:
    from fastapi.testclient import TestClient

    from billing_agent.main import create_app

    m, _mcp, _ = manager()
    sandbox = m.create(chat_id=10, user_id=1)
    rt = sandbox.runtime
    from billing_agent.mcp.client import CallLogEntry

    rt.journal.add(
        CallLogEntry(
            at=DAY,
            tool="create_invoice",
            arguments={"description": "DEMO-X <b>", "receipt": {"customer": {"email": "***"}}},
            status="ok",
            duration_ms=420,
            attempt=1,
        )
    )
    for minute in (1, 2, 3):
        rt.journal.add(
            CallLogEntry(
                at=DAY + timedelta(minutes=minute),
                tool="get_invoice",
                arguments={"id": "in-1"},
                status="ok",
                duration_ms=60,
                attempt=1,
            )
        )
    settings = Settings(_env_file=None, telegram_bot_token="1:x")  # type: ignore[call-arg]
    app = create_app(settings, runtime=rt, sandboxes_override=m)
    client = TestClient(app)
    page = client.get(f"/journal/{sandbox.journal_token}")
    assert page.status_code == 200
    assert "create_invoice" in page.text and "420 мс" in page.text
    assert page.text.count("<td>get_invoice") == 1 and "×3 с" in page.text  # polls collapsed
    assert "<b>" not in page.text.split("<h2>Журнал MCP</h2>")[1]  # arguments are escaped
    assert client.get(f"/journal/{sandbox.code}").status_code == 404  # the short code never works
    assert client.get("/journal/" + "x" * 22).status_code == 404
