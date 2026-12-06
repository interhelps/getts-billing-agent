"""Wires one school together: data, store, MCP, guard, agent, tracker, notifier.

Used by the bot (polling) and the web app (webhook). Agent runs are serialized with a lock:
two runs at once could quote the same lessons twice.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from mcp.types import Tool

from billing_agent.agent.llm import LLM
from billing_agent.agent.loop import Event, RunResult, render_system_prompt, run_agent
from billing_agent.agent.providers import build_llm
from billing_agent.agent.tools import (
    Toolbox,
    awaiting_payment,
    in_quiet_hours,
    mcp_tool_definitions,
    quiet_hours_end,
    render_names,
)
from billing_agent.billing.tracker import TrackerEvent, poll_invoices, poll_payments, poll_refunds
from billing_agent.config import REPO_ROOT, Settings
from billing_agent.getts.adapter import SchoolData
from billing_agent.getts.seed_adapter import SeedSchool
from billing_agent.mcp.client import CallJournal, ToolCallResult, client_from_tenant
from billing_agent.notify import Notifier
from billing_agent.policy.guard import Guard, GuardResult
from billing_agent.store import Store
from billing_agent.tenants import Tenant

log = logging.getLogger(__name__)


class McpSession(Protocol):
    async def call_tool(
        self, name: str, arguments: dict[str, Any] | None = None
    ) -> ToolCallResult: ...
    async def list_tools(self) -> list[Tool]: ...


McpFactory = Callable[[], AbstractAsyncContextManager[McpSession]]


class Runtime:
    def __init__(
        self,
        settings: Settings,
        tenant: Tenant,
        *,
        notifier: Notifier,
        school: SchoolData | None = None,
        store: Store | None = None,
        llm: LLM | None = None,
        mcp_factory: McpFactory | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        tag_prefix: str | None = None,
        write_limits: dict[str, int] | None = None,
    ) -> None:
        self.tag_prefix = tag_prefix
        self.write_limits = write_limits or {}
        self.settings = settings
        self.tenant = tenant
        self.notifier = notifier
        self.clock = clock
        if school is None:
            seed = tenant.data_source.seed_path or ""
            school = SeedSchool(REPO_ROOT / seed, timezone=tenant.school.timezone, clock=clock)
        self.school = school
        self.store = store or Store(settings.database_path)
        self.llm = llm if llm is not None else build_llm(settings)
        self.journal = CallJournal()
        self._mcp_factory = mcp_factory or (
            lambda: client_from_tenant(tenant, settings, self.journal)
        )
        self._mcp_tools: list[dict[str, Any]] | None = None
        self._run_lock = asyncio.Lock()
        self.system_prompt = render_system_prompt(tenant)

    def guard(self, mcp: McpSession) -> Guard:
        return Guard(
            self.tenant,
            self.store,
            mcp,
            self.school.customer_for,
            clock=self.clock,
            consent_for=self._autopay_consent,
            write_limits=self.write_limits,
        )

    def _autopay_consent(self, student_id: str) -> bool:
        student = self.school.student(student_id)
        return bool(student and self.school.autopay_consent(student.parent_id))

    async def _tools(self, mcp: McpSession) -> list[dict[str, Any]]:
        if self._mcp_tools is None:
            self._mcp_tools = mcp_tool_definitions(await mcp.list_tools())
        return self._mcp_tools

    async def run_event(self, event: Event) -> RunResult:
        if self.llm is None:
            return RunResult(event, "Модель не подключена: нет ключа API модели.", 0, "no_llm")
        async with self._run_lock, self._mcp_factory() as mcp:
            toolbox = Toolbox(
                tenant=self.tenant,
                school=self.school,
                store=self.store,
                guard=self.guard(mcp),
                notifier=self.notifier,
                mcp_tools=await self._tools(mcp),
                tag_prefix=self.tag_prefix,
            )
            return await run_agent(
                event,
                llm=self.llm,
                toolbox=toolbox,
                system=self.system_prompt,
                now=self.school.now(),
                timezone=self.tenant.school.timezone,
            )

    async def poll_once(self) -> list[TrackerEvent]:
        if not (
            self.store.open_invoices()
            or self.store.operations("create_refund", open_only=True)
            or self.store.operations("create_payment", open_only=True)
        ):
            return []
        async with self._mcp_factory() as mcp:
            invoices = await poll_invoices(
                store=self.store, school=self.school, mcp=mcp, notifier=self.notifier
            )
            refunds = await poll_refunds(
                store=self.store, school=self.school, mcp=mcp, notifier=self.notifier
            )
            payments = await poll_payments(
                store=self.store, school=self.school, mcp=mcp, notifier=self.notifier
            )
            return [*invoices, *refunds, *payments]

    async def tracker_loop(self, interval: float = 15.0) -> None:
        while True:
            try:
                await self.poll_once()
            except Exception:
                log.exception("payment tracker poll failed")
            await asyncio.sleep(interval)

    async def run_followups(self, max_students: int = 3) -> list[RunResult]:
        """Runs the agent for follow-ups that are due: one run per student, all of that
        student's due follow-ups in one event. At most ``max_students`` runs per call; the rest
        wait for the next call. Without a model nothing is claimed."""
        if self.llm is None:
            return []
        by_student: dict[str, list[tuple[int, str, str]]] = {}
        for fid, student_id, due_at, reason in self.store.due_followups(self.school.now()):
            by_student.setdefault(student_id, []).append((fid, due_at, reason))
        results = []
        for student_id, items in list(by_student.items())[:max_students]:
            ids = self.store.claim_followups([fid for fid, _, _ in items])
            if not ids:
                continue
            event = Event(
                "followup_due",
                {
                    "student_id": student_id,
                    "followups": [
                        {"followup_id": fid, "due_at": due_at, "reason": reason}
                        for fid, due_at, reason in items
                        if fid in ids
                    ],
                },
            )
            try:
                result = await self.run_event(event)
            except Exception:
                self.store.reopen_followups(ids)
                raise
            if result.stop in ("llm_unavailable", "no_llm"):
                self.store.reopen_followups(ids)
            log.info("followup run student=%s ids=%s stop=%s", student_id, ids, result.stop)
            results.append(result)
        return results

    def reminders_due(self, *, force: bool = False) -> list[dict[str, Any]]:
        """Students whose unpaid invoice may need a reminder. Code checks the limits; the agent
        reads the conversation and decides. ``force`` (demo): skip the waiting times, keep
        the limit per invoice and quiet hours."""
        now = self.school.now()
        rules = self.tenant.reminders
        if in_quiet_hours(self.tenant, now):
            return []
        gap = timedelta(hours=rules.min_hours_between)
        out = []
        for student in self.school.students():
            unpaid = awaiting_payment(self.store, student.id)
            if not unpaid or self.store.has_open_followup(student.id):
                continue  # nothing to pay, or the agent already planned this (e.g. a promise)
            first = min(q.created_at for _, q in unpaid)
            sent = self.store.messages_since(student.parent_id, "reminder", first)
            if sent >= rules.max_per_invoice:
                continue
            checked = self.store.reminder_checked_at(student.id)
            if not force and (
                now - first < gap
                or self.store.messages_since(student.parent_id, "reminder", now - gap)
                or (checked is not None and now - checked < gap)
            ):
                continue
            out.append(
                {
                    "student_id": student.id,
                    "parent_id": student.parent_id,
                    "invoices": [
                        {
                            "operation_id": op.operation_id,
                            "total": f"{q.total:.2f}",
                            "created": q.created_at.astimezone(now.tzinfo).strftime(
                                "%Y-%m-%d %H:%M"
                            ),
                        }
                        for op, q in unpaid
                    ],
                    "reminders_sent": sent,
                    "reminders_left": rules.max_per_invoice - sent,
                }
            )
        return out

    async def run_reminders(self, max_students: int = 3, *, force: bool = False) -> list[RunResult]:
        """One ``reminder_due`` run per student. The check is recorded before the run, so a
        student is looked at again only after ``min_hours_between``."""
        if self.llm is None:
            return []
        results = []
        for payload in self.reminders_due(force=force)[:max_students]:
            self.store.mark_reminder_check(payload["student_id"], self.school.now())
            result = await self.run_event(Event("reminder_due", payload))
            log.info("reminder run student=%s stop=%s", payload["student_id"], result.stop)
            results.append(result)
        return results

    async def handle_parent_message(self, parent_id: str, text: str) -> RunResult:
        """A parent wrote to the school. Names and contacts are scrubbed before the model."""
        students = [s.id for s in self.school.students() if s.parent_id == parent_id]
        return await self.run_event(
            Event(
                "parent_message",
                {"parent_id": parent_id, "student_ids": students, "text": self.school.scrub(text)},
            )
        )

    async def handle_owner_question(self, text: str) -> RunResult:
        """The owner asked about money. The answer is the run's final text (see ``for_staff``)."""
        return await self.run_event(Event("owner_question", {"text": self.school.scrub(text)}))

    def for_staff(self, text: str) -> str:
        """Puts names into ``{name:stu_…}`` placeholders. Only for teacher and owner chats."""
        return render_names(text, self.school)

    async def run_followups_now(self, max_students: int = 10) -> list[RunResult]:
        """Demo/testing: runs every open follow-up at once instead of at its scheduled time."""
        moved = self.store.advance_followups(self.school.now())
        log.info("follow-ups moved to now: %s", moved)
        return await self.run_followups(max_students=max_students)

    async def followup_loop(self, interval: float = 60.0) -> None:
        while True:
            try:
                await self.run_followups()
                await self.run_reminders()
            except Exception:
                log.exception("follow-up run failed")
            await asyncio.sleep(interval)

    async def resolve_approval(self, approval_id: str, *, approve: bool, by: str) -> GuardResult:
        async with self._run_lock, self._mcp_factory() as mcp:
            result = await self.guard(mcp).resolve_approval(approval_id, approve=approve, by=by)
        quote = self.store.get_quote(result.quote_id) if result.quote_id else None
        if (
            result.status == "ok"
            and quote is not None
            and quote.kind == "invoice"
            and isinstance(result.data, dict)
        ):
            await self._send_invoice_link(quote.student_id, result.data, f"{quote.total:.2f}")
        if (
            result.status == "ok"
            and quote is not None
            and quote.kind == "payment"
            and isinstance(result.data, dict)
        ):
            await self._tell_payment(quote.student_id, result.data, f"{quote.total:.2f}")
        if result.status == "ok" and quote is not None and quote.kind == "refund":
            await self._tell_refund(quote.student_id, f"{quote.total:.2f}")
        return result

    async def _tell_payment(self, student_id: str, op: dict[str, Any], total: str) -> None:
        """Approved payment: a first payment needs the parent on the payment page (the card is
        saved there); a charge of the saved card goes through on its own."""
        url = (op.get("confirmation") or {}).get("confirmation_url") or op.get("url")
        if url:
            await self._send_invoice_link(student_id, {**op, "url": url}, total)
            return
        await self.notifier.send(
            "teacher",
            f"Автоплатёж {total} ₽ отправлен ({self.school.display_name(student_id)}): "
            f"статус {op.get('status')}. Чек и оплату отслеживаю.",
        )

    async def _tell_refund(self, student_id: str, total: str) -> None:
        """Refund approved and created: the parent hears the amount and the timing."""
        student = self.school.student(student_id)
        if student is None:
            return
        now = self.school.now()
        if in_quiet_hours(self.tenant, now):
            self.store.add_followup(
                student_id,
                quiet_hours_end(self.tenant, now),
                f"Возврат {total} ₽ оформлен ночью. Сообщи родителю сумму и что деньги придут "
                "на карту в течение нескольких рабочих дней, чек — на почту.",
            )
            return
        parent = self.school.display_name(student.parent_id)
        await self.notifier.send(
            student.parent_id,
            f"{parent.split()[0]}, здравствуйте. Возврат {total} ₽ оформлен. Деньги придут "
            "на карту, с которой была оплата, обычно за несколько рабочих дней. "
            "Чек возврата придёт на почту.",
            header=f"Сообщение родителю: {parent}",
        )
        self.store.log_message(student.parent_id, "info", "refund created", at=now)

    async def _send_invoice_link(self, student_id: str, op: dict[str, Any], total: str) -> None:
        student = self.school.student(student_id)
        if student is None or not op.get("url"):
            return
        now = self.school.now()
        if in_quiet_hours(self.tenant, now):
            # Quiet hours: the follow-up runner sends the link when they end.
            self.store.add_followup(
                student_id,
                quiet_hours_end(self.tenant, now),
                f"Счёт {op.get('id')} на {total} ₽ подтверждён преподавателем ночью. "
                "Отправь родителю ссылку на оплату (url в open_invoices),"
                " если счёт ещё не оплачен.",
            )
            return
        parent = self.school.display_name(student.parent_id)
        child = self.school.display_name(student_id).split()[0]
        await self.notifier.send(
            student.parent_id,
            f"{parent.split()[0]}, здравствуйте. Счёт за занятия {child}: {total} ₽.\n"
            f"Оплатить: {op['url']}",
            header=f"Сообщение родителю: {parent}",
        )
        self.store.log_message(
            student.parent_id, "invoice", "invoice link after approval", at=self.school.now()
        )


@contextlib.asynccontextmanager
async def running_tracker(
    runtime: Runtime, interval: float, followup_interval: float = 60.0
) -> Any:
    """Background loops: payment tracker (code only) and follow-up runner (agent runs)."""
    tasks = [
        asyncio.create_task(runtime.tracker_loop(interval), name="payment-tracker"),
        asyncio.create_task(runtime.followup_loop(followup_interval), name="followups"),
    ]
    try:
        yield tasks
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
