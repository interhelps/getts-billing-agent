"""Step 6: payment reminders. Code finds unpaid invoices and checks the waiting time, quiet hours
and the limit per invoice; the agent reads the conversation and decides. FakeMCP, scripted model."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from typing import Any

from billing_agent.agent.llm import ScriptedLLM, text, tool_use
from billing_agent.config import REPO_ROOT, Settings
from billing_agent.getts.seed_adapter import SeedSchool
from billing_agent.notify import RecordingNotifier
from billing_agent.runtime import Runtime
from billing_agent.store import Store
from billing_agent.tenants import Tenant
from tests.fakes import FakeMCP
from tests.test_agent_flows import toolbox_for
from tests.test_followups import DAY

REMINDER = {"recipient_id": "par_002", "student_id": "stu_002", "kind": "reminder", "text": "x"}


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def make(tenant: Tenant) -> tuple[Runtime, FakeMCP, Clock]:
    clock = Clock(DAY)
    mcp = FakeMCP(clock=DAY)
    school = SeedSchool(
        REPO_ROOT / "data/seed/getts.json",
        timezone=tenant.school.timezone,
        today=date(2026, 12, 7),
        clock=clock,
    )
    rt = Runtime(
        Settings(_env_file=None),  # type: ignore[call-arg]
        tenant,
        notifier=RecordingNotifier(),
        school=school,
        store=Store(":memory:"),
        mcp_factory=lambda: mcp,
        clock=clock,
    )
    return rt, mcp, clock


async def open_invoice(rt: Runtime, mcp: FakeMCP) -> str:
    tb = await toolbox_for(rt, mcp)
    out, _ = await tb.execute("quote_charge", {"student_id": "stu_002", "kind": "package_prepaid"})
    out, err = await tb.execute("create_invoice", {"quote_id": json.loads(out)["quote_id"]})
    assert not err, out
    return str(json.loads(out)["data"]["id"])


def due_students(rt: Runtime, **kw: Any) -> list[str]:
    return [d["student_id"] for d in rt.reminders_due(**kw)]


async def test_reminder_waits_for_the_interval(tenant: Tenant) -> None:  # getts: 24 h, max 2
    rt, mcp, clock = make(tenant)
    await open_invoice(rt, mcp)
    assert due_students(rt) == []  # the invoice is new
    assert due_students(rt, force=True) == ["stu_002"]  # demo button skips the wait
    clock.now = DAY + timedelta(hours=25)
    [due] = rt.reminders_due()
    assert due["parent_id"] == "par_002"
    assert due["reminders_sent"] == 0 and due["reminders_left"] == 2
    assert due["invoices"][0]["total"] == "11200.00"


async def test_run_sends_one_reminder_then_waits(tenant: Tenant) -> None:
    rt, mcp, clock = make(tenant)
    await open_invoice(rt, mcp)
    clock.now = DAY + timedelta(hours=25)
    rt.llm = ScriptedLLM(
        [
            [tool_use("c1", "get_student_context", student_id="stu_002")],
            [tool_use("r1", "send_message", **REMINDER)],
            [text("Напомнил.")],
        ]
    )
    [result] = await rt.run_reminders()
    assert result.event.type == "reminder_due"
    assert json.loads(result.tool_calls[1].result)["sent"] is True
    assert rt.notifier.to("par_002")  # type: ignore[attr-defined]
    assert due_students(rt) == []  # checked and reminded just now


async def test_agent_may_decide_not_to_remind(tenant: Tenant) -> None:
    rt, mcp, clock = make(tenant)
    await open_invoice(rt, mcp)
    clock.now = DAY + timedelta(hours=25)
    rt.llm = ScriptedLLM([[text("Родитель обещал оплатить в пятницу, жду.")]])
    await rt.run_reminders()
    assert rt.notifier.to("par_002") == []  # type: ignore[attr-defined]
    assert due_students(rt) == []  # not asked again before the next interval
    clock.now += timedelta(hours=25)
    assert due_students(rt) == ["stu_002"]


async def test_no_reminder_at_night_after_payment_or_with_a_plan(tenant: Tenant) -> None:
    rt, mcp, clock = make(tenant)
    invoice_id = await open_invoice(rt, mcp)
    clock.now = DAY + timedelta(hours=11)  # 23:00 Moscow: quiet hours
    assert due_students(rt, force=True) == []
    clock.now = DAY + timedelta(hours=25)
    rt.store.add_followup("stu_002", clock.now + timedelta(days=2), "обещал оплатить")
    assert due_students(rt) == []  # the agent already planned this
    rt.store.claim_followups([1])
    assert due_students(rt) == ["stu_002"]
    mcp.pay_invoice(invoice_id, receipt="pending")
    await rt.poll_once()
    assert due_students(rt, force=True) == []  # paid, the receipt is on its way


async def test_limit_per_invoice(tenant: Tenant) -> None:
    rt, mcp, clock = make(tenant)
    await open_invoice(rt, mcp)
    tb = await toolbox_for(rt, mcp)
    for _ in range(2):
        clock.now += timedelta(hours=25)
        out, err = await tb.execute("send_message", REMINDER)
        assert not err, out
    clock.now += timedelta(hours=25)
    out, err = await tb.execute("send_message", REMINDER)
    assert err and "limit" in out
    assert due_students(rt, force=True) == []
