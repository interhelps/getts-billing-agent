"""Follow-up runner and quiet hours for approved invoice links. FakeMCP, scripted model."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from billing_agent.agent.llm import LLMResponse, LLMUnavailableError, ScriptedLLM, text, tool_use
from billing_agent.agent.loop import Event
from billing_agent.agent.tools import in_quiet_hours, quiet_hours_end
from billing_agent.config import REPO_ROOT, Settings
from billing_agent.getts.seed_adapter import SeedSchool
from billing_agent.notify import RecordingNotifier
from billing_agent.runtime import Runtime
from billing_agent.store import Store
from billing_agent.tenants import Tenant
from tests.fakes import FakeMCP

MSK = ZoneInfo("Europe/Moscow")
DAY = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)  # 12:00 MSK
NIGHT = datetime(2026, 12, 6, 23, 30, tzinfo=UTC)  # 02:30 MSK


def runtime(tenant: Tenant, now: datetime, llm: Any = None) -> tuple[Runtime, FakeMCP]:
    mcp = FakeMCP(clock=now)
    school = SeedSchool(
        REPO_ROOT / "data/seed/getts.json",
        timezone=tenant.school.timezone,
        today=date(2026, 12, 7),
        clock=lambda: now,
    )
    rt = Runtime(
        Settings(_env_file=None),  # type: ignore[call-arg]
        tenant,
        notifier=RecordingNotifier(),
        school=school,
        store=Store(":memory:"),
        llm=llm,
        mcp_factory=lambda: mcp,
        clock=lambda: now,
    )
    return rt, mcp


def test_quiet_hours(tenant: Tenant) -> None:  # 21:00–09:00 Moscow
    night = NIGHT.astimezone(MSK)
    assert in_quiet_hours(tenant, night)
    assert quiet_hours_end(tenant, night) == night.replace(hour=9, minute=0)
    evening = datetime(2026, 12, 6, 22, 0, tzinfo=MSK)
    assert quiet_hours_end(tenant, evening) == datetime(2026, 12, 7, 9, 0, tzinfo=MSK)
    noon = DAY.astimezone(MSK)
    assert not in_quiet_hours(tenant, noon)
    assert quiet_hours_end(tenant, noon) == noon


async def test_due_followups_run_once_per_student(tenant: Tenant) -> None:
    llm = ScriptedLLM([[text("Проверил.")], [text("Проверил.")]])
    rt, _ = runtime(tenant, DAY, llm)
    past, future = DAY - timedelta(hours=1), DAY + timedelta(days=1)
    a = rt.store.add_followup("stu_002", past, "Отправить ссылку на счёт")
    b = rt.store.add_followup("stu_002", past, "Проверить оплату")
    c = rt.store.add_followup("stu_005", past, "Проверить согласование")
    later = rt.store.add_followup("stu_001", future, "Понедельничный счёт")

    results = await rt.run_followups()

    assert [r.event.type for r in results] == ["followup_due", "followup_due"]
    first = results[0].event.payload
    assert first["student_id"] == "stu_002"
    assert [f["followup_id"] for f in first["followups"]] == [a, b]
    assert "Отправить ссылку" in first["followups"][0]["reason"]
    assert results[1].event.payload["followups"][0]["followup_id"] == c
    sent = llm.requests[0]["messages"][0]["content"]
    assert "followup_due" in sent and "Проверить оплату" in sent
    # claimed: a second pass runs nothing; the future one is still waiting
    assert await rt.run_followups() == []
    assert [f[0] for f in rt.store.due_followups(future)] == [later]


async def test_followups_limit_per_pass(tenant: Tenant) -> None:
    rt, _ = runtime(tenant, DAY, ScriptedLLM([]))
    for student in ("stu_001", "stu_002", "stu_004", "stu_005"):
        rt.store.add_followup(student, DAY - timedelta(minutes=5), "проверить")
    assert len(await rt.run_followups(max_students=3)) == 3
    assert len(await rt.run_followups(max_students=3)) == 1


async def test_followups_wait_when_no_model_can_run(tenant: Tenant) -> None:
    rt, _ = runtime(tenant, DAY)
    rt.llm = None
    fid = rt.store.add_followup("stu_002", DAY - timedelta(minutes=5), "проверить")
    assert await rt.run_followups() == []
    assert [f[0] for f in rt.store.due_followups(DAY)] == [fid]

    class Down:
        async def create(self, **_: Any) -> LLMResponse:
            raise LLMUnavailableError("all models failed")

    rt.llm = Down()
    [result] = await rt.run_followups()
    assert result.stop == "llm_unavailable"
    assert [f[0] for f in rt.store.due_followups(DAY)] == [fid]  # back in the queue


async def approve_two_packages(rt: Runtime) -> dict[str, Any]:
    result = await rt.run_event(Event("billing_scan"))
    pending = json.loads(result.tool_calls[1].result)
    assert pending["status"] == "pending_approval"
    done = await rt.resolve_approval(pending["approval_id"], approve=True, by="tg:1")
    assert done.status == "ok"
    return pending


def package_turns() -> list[Any]:
    return [
        [
            tool_use(
                "t1",
                "quote_charge",
                student_id="stu_005",
                kind="package_prepaid",
                also_student_ids=["stu_006"],
            )
        ],
        lambda m: [
            tool_use(
                "t2",
                "create_invoice",
                quote_id=json.loads(m[-1]["content"][0]["content"])["quote_id"],
            )
        ],
        [text("Ждёт подтверждения.")],
    ]


async def test_approved_link_waits_for_quiet_hours_to_end(tenant: Tenant) -> None:
    rt, mcp = runtime(tenant, NIGHT, ScriptedLLM(package_turns()))
    await approve_two_packages(rt)

    assert len(mcp.writes("create_invoice")) == 1  # the invoice exists
    assert rt.notifier.to("par_005") == []  # type: ignore[attr-defined]  # but nobody woke up
    [(_, student, due_at, reason)] = rt.store.due_followups(NIGHT + timedelta(days=1))
    assert student == "stu_005"
    assert datetime.fromisoformat(due_at).astimezone(MSK).hour == 9
    assert "ссылку" in reason


async def test_approved_link_goes_out_at_once_in_the_day(tenant: Tenant) -> None:
    rt, _ = runtime(tenant, DAY, ScriptedLLM(package_turns()))
    await approve_two_packages(rt)
    assert any("Оплатить" in m.text for m in rt.notifier.to("par_005"))  # type: ignore[attr-defined]
    assert rt.store.due_followups(DAY + timedelta(days=30)) == []


async def test_run_followups_now_does_not_wait(tenant: Tenant) -> None:
    rt, _ = runtime(tenant, DAY, ScriptedLLM([[text("Готово.")]]))
    fid = rt.store.add_followup("stu_001", DAY + timedelta(days=3), "Понедельничный счёт")
    [result] = await rt.run_followups_now()
    assert result.event.payload["followups"][0]["followup_id"] == fid
    assert await rt.run_followups_now() == []


def test_demo_mode_turns_quiet_hours_off() -> None:
    from billing_agent.tenants import load_tenant

    demo = load_tenant(settings=Settings(_env_file=None, demo_mode=True))  # type: ignore[call-arg]
    assert not in_quiet_hours(demo, NIGHT.astimezone(MSK))
    normal = load_tenant(settings=Settings(_env_file=None))  # type: ignore[call-arg]
    assert in_quiet_hours(normal, NIGHT.astimezone(MSK))
