"""Wires one school together: data, store, MCP, guard, agent, tracker, notifier.

Used by the bot (polling) and the web app (webhook). Agent runs are serialized with a lock:
two runs at once could quote the same lessons twice.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime
from typing import Any, Protocol

from mcp.types import Tool

from billing_agent.agent.llm import LLM, AnthropicLLM
from billing_agent.agent.loop import Event, RunResult, render_system_prompt, run_agent
from billing_agent.agent.tools import Toolbox, mcp_tool_definitions
from billing_agent.billing.tracker import TrackerEvent, poll_invoices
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


def has_llm_credentials(settings: Settings) -> bool:
    return bool(
        (settings.anthropic_api_key and settings.anthropic_api_key.get_secret_value())
        or os.environ.get("ANTHROPIC_API_KEY")
        or os.environ.get("ANTHROPIC_AUTH_TOKEN")
    )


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
    ) -> None:
        self.settings = settings
        self.tenant = tenant
        self.notifier = notifier
        self.clock = clock
        if school is None:
            seed = tenant.data_source.seed_path or ""
            school = SeedSchool(REPO_ROOT / seed, timezone=tenant.school.timezone, clock=clock)
        self.school = school
        self.store = store or Store(settings.database_path)
        if llm is None and has_llm_credentials(settings):
            key = (
                settings.anthropic_api_key.get_secret_value()
                if settings.anthropic_api_key
                else None
            )
            llm = AnthropicLLM(api_key=key or None, model=settings.llm_model)
        self.llm = llm
        self.journal = CallJournal()
        self._mcp_factory = mcp_factory or (
            lambda: client_from_tenant(tenant, settings, self.journal)
        )
        self._mcp_tools: list[dict[str, Any]] | None = None
        self._run_lock = asyncio.Lock()
        self.system_prompt = render_system_prompt(tenant)

    def guard(self, mcp: McpSession) -> Guard:
        return Guard(self.tenant, self.store, mcp, self.school.customer_for, clock=self.clock)

    async def _tools(self, mcp: McpSession) -> list[dict[str, Any]]:
        if self._mcp_tools is None:
            self._mcp_tools = mcp_tool_definitions(await mcp.list_tools())
        return self._mcp_tools

    async def run_event(self, event: Event) -> RunResult:
        if self.llm is None:
            return RunResult(event, "Модель не подключена: нет ANTHROPIC_API_KEY.", 0, "no_llm")
        async with self._run_lock, self._mcp_factory() as mcp:
            toolbox = Toolbox(
                tenant=self.tenant,
                school=self.school,
                store=self.store,
                guard=self.guard(mcp),
                notifier=self.notifier,
                mcp_tools=await self._tools(mcp),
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
        if not self.store.open_invoices():
            return []
        async with self._mcp_factory() as mcp:
            return await poll_invoices(
                store=self.store, school=self.school, mcp=mcp, notifier=self.notifier
            )

    async def tracker_loop(self, interval: float = 15.0) -> None:
        while True:
            try:
                await self.poll_once()
            except Exception:
                log.exception("payment tracker poll failed")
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
        return result

    async def _send_invoice_link(self, student_id: str, op: dict[str, Any], total: str) -> None:
        student = self.school.student(student_id)
        if student is None or not op.get("url"):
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
async def running_tracker(runtime: Runtime, interval: float) -> Any:
    task = asyncio.create_task(runtime.tracker_loop(interval), name="payment-tracker")
    try:
        yield task
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
