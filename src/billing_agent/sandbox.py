"""Jury sandboxes: each Telegram chat gets its own school, store and agent runtime.

A sandbox is a copy of the ``demo-school`` profile (3 students, seed dates moved to today) with
its own SQLite file, the tag prefix ``DEMO-<code>`` and a placeholder receipt contact. One person
plays every role: teacher cards, parent messages and owner answers all go to that chat.

The test shop and the MCP token are shared, so every sandbox has limits: agent runs per hour,
writes per sandbox, sandboxes per user per day, and a daily agent run budget for all sandboxes.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from billing_agent.agent.llm import LLM
from billing_agent.agent.loop import Event, RunResult
from billing_agent.billing.receipt import Customer
from billing_agent.config import REPO_ROOT, Settings
from billing_agent.getts.seed_adapter import SeedSchool
from billing_agent.notify import Notifier
from billing_agent.runtime import McpFactory, Runtime
from billing_agent.store import Store
from billing_agent.tenants import Tenant, load_tenant

log = logging.getLogger(__name__)

SANDBOX_TENANT = "demo-school"
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
RUNS_PER_HOUR = 20
SANDBOXES_PER_USER_PER_DAY = 3
MAX_OPEN_SANDBOXES = 50
DAILY_RUN_BUDGET = 300
WRITE_LIMITS = {"create_invoice": 5, "create_refund": 3, "create_payment": 3}
ACTIVE_FOR = timedelta(minutes=30)
KEEP_FOR = timedelta(hours=24)
# The student whose parent the jury plays, and the refundable lesson of the demo seed
# (cancelled by the student two days ahead).
DEMO_PARENT_ID = "par_002"
DEMO_REFUND_STUDENT = "stu_002"

# From the YooKassa testing page (yookassa.ru/developers/payment-acceptance/
# testing-and-going-live/testing): cards without 3-D Secure also work for autopay.
TEST_CARDS = (
    "Тестовые карты ЮKassa: 5555 5555 5555 4444 (Mastercard) или 2202 4743 0132 2987 (Мир). "
    "Срок — любая будущая дата, CVC — любые 3 цифры."
)


class SandboxLimitError(Exception):
    """A limit is reached; the text is safe to show to the jury."""


class SandboxSchool(SeedSchool):
    """Demo school data with a placeholder receipt contact instead of the seed contacts."""

    def __init__(self, path: Path, *, email: str, **kwargs: Any) -> None:
        super().__init__(path, **kwargs)
        self._sandbox_email = email

    def customer_for(self, student_id: str) -> Customer:
        return Customer(email=self._sandbox_email)


class CardsNotifier:
    """Adds the test card numbers to every parent message that carries a payment link."""

    def __init__(self, inner: Notifier) -> None:
        self.inner = inner

    async def send(
        self,
        recipient_id: str,
        text: str,
        *,
        header: str | None = None,
        buttons: list[tuple[str, str]] | None = None,
    ) -> bool:
        if recipient_id.startswith("par_") and "https://" in text:
            text = f"{text}\n\n{TEST_CARDS}"
        return await self.inner.send(recipient_id, text, header=header, buttons=buttons)


@dataclass
class Sandbox:
    code: str
    chat_id: int
    runtime: Runtime
    created_at: datetime
    last_active: datetime
    runs: deque[datetime] = field(default_factory=deque)
    journal_token: str = field(default_factory=lambda: secrets.token_urlsafe(16))

    @property
    def tag_prefix(self) -> str:
        return f"DEMO-{self.code}"


def new_code(choice: Callable[[str], str] = secrets.choice) -> str:
    return "".join(choice(CODE_ALPHABET) for _ in range(4))


class SandboxManager:
    def __init__(
        self,
        settings: Settings,
        *,
        notifier_for: Callable[[int], Notifier],
        llm: LLM | None,
        mcp_factory: McpFactory | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        root: Path | None = None,
        tenant: Tenant | None = None,
    ) -> None:
        self.settings = settings
        self.notifier_for = notifier_for
        self.llm = llm
        self.mcp_factory = mcp_factory
        self.clock = clock
        self.root = root  # None: stores in memory (tests)
        self.tenant = tenant or load_tenant(SANDBOX_TENANT, settings=settings)
        self.sandboxes: dict[int, Sandbox] = {}
        self.created_by: dict[int, deque[datetime]] = {}
        self.day_runs: deque[datetime] = deque()

    def get(self, chat_id: int) -> Sandbox | None:
        return self.sandboxes.get(chat_id)

    def by_token(self, token: str) -> Sandbox | None:
        return next(
            (s for s in self.sandboxes.values() if secrets.compare_digest(s.journal_token, token)),
            None,
        )

    def create(self, chat_id: int, user_id: int) -> Sandbox:
        now = self.clock()
        self.cleanup()
        made = self.created_by.setdefault(user_id, deque())
        while made and now - made[0] > timedelta(days=1):
            made.popleft()
        if len(made) >= SANDBOXES_PER_USER_PER_DAY:
            raise SandboxLimitError(
                f"Лимит: {SANDBOXES_PER_USER_PER_DAY} песочницы в сутки на человека. "
                "Продолжайте в текущей."
            )
        if chat_id not in self.sandboxes and len(self.sandboxes) >= MAX_OPEN_SANDBOXES:
            raise SandboxLimitError("Сейчас открыто слишком много песочниц. Попробуйте позже.")
        old = self.sandboxes.pop(chat_id, None)
        if old is not None:
            old.runtime.store.close()
        code = new_code()
        while any(s.code == code for s in self.sandboxes.values()):
            code = new_code()
        if self.root is not None:
            self.root.mkdir(parents=True, exist_ok=True)
            store = Store(self.root / f"{code.lower()}.sqlite3")
        else:
            store = Store(":memory:")
        school = SandboxSchool(
            REPO_ROOT / (self.tenant.data_source.seed_path or ""),
            email=f"sandbox-{code.lower()}@example.com",
            timezone=self.tenant.school.timezone,
            clock=self.clock,
        )
        runtime = Runtime(
            self.settings,
            self.tenant,
            notifier=CardsNotifier(self.notifier_for(chat_id)),
            school=school,
            store=store,
            llm=self.llm,
            mcp_factory=self.mcp_factory,
            clock=self.clock,
            tag_prefix=f"DEMO-{code}",
            write_limits=WRITE_LIMITS,
        )
        if self.llm is None:
            runtime.llm = None
        sandbox = Sandbox(code, chat_id, runtime, created_at=now, last_active=now)
        self.sandboxes[chat_id] = sandbox
        made.append(now)
        log.info("sandbox created code=%s", code)
        return sandbox

    def reset(self, chat_id: int, user_id: int) -> Sandbox:
        """A fresh sandbox. Operations already made in the shop stay there, unseen by it."""
        return self.create(chat_id, user_id)

    def check_run(self, sandbox: Sandbox) -> None:
        """Counts one agent run, or raises when a limit is reached."""
        now = self.clock()
        while sandbox.runs and now - sandbox.runs[0] > timedelta(hours=1):
            sandbox.runs.popleft()
        while self.day_runs and now - self.day_runs[0] > timedelta(days=1):
            self.day_runs.popleft()
        if len(sandbox.runs) >= RUNS_PER_HOUR:
            raise SandboxLimitError(
                f"Лимит: {RUNS_PER_HOUR} запусков агента в час на песочницу. Подождите немного."
            )
        if len(self.day_runs) >= DAILY_RUN_BUDGET:
            raise SandboxLimitError("Дневной бюджет агента на стенде исчерпан. Попробуйте завтра.")
        sandbox.runs.append(now)
        self.day_runs.append(now)
        sandbox.last_active = now

    async def run(self, sandbox: Sandbox, event: Event) -> RunResult:
        self.check_run(sandbox)
        return await sandbox.runtime.run_event(event)

    async def parent_message(self, sandbox: Sandbox, text: str) -> RunResult:
        self.check_run(sandbox)
        return await sandbox.runtime.handle_parent_message(DEMO_PARENT_ID, text)

    def touch(self, sandbox: Sandbox) -> None:
        sandbox.last_active = self.clock()

    def active(self) -> list[Sandbox]:
        now = self.clock()
        return [s for s in self.sandboxes.values() if now - s.last_active <= ACTIVE_FOR]

    def cleanup(self) -> None:
        now = self.clock()
        for chat_id, sandbox in list(self.sandboxes.items()):
            if now - sandbox.created_at > KEEP_FOR:
                sandbox.runtime.store.close()
                del self.sandboxes[chat_id]

    async def poll_once(self) -> None:
        """Payment tracker for active sandboxes only (code, no model)."""
        for sandbox in self.active():
            try:
                await sandbox.runtime.poll_once()
            except Exception:
                log.exception("sandbox %s poll failed", sandbox.code)

    async def followups_once(self) -> None:
        for sandbox in self.active():
            rt = sandbox.runtime
            try:
                if rt.store.due_followups(rt.school.now()):
                    self.check_run(sandbox)
                    await rt.run_followups(max_students=3)
                if rt.reminders_due():
                    self.check_run(sandbox)
                    await rt.run_reminders(max_students=1)
            except SandboxLimitError:
                continue
            except Exception:
                log.exception("sandbox %s follow-ups failed", sandbox.code)

    async def loop(self, interval: float = 15.0, followup_every: int = 4) -> None:
        tick = 0
        while True:
            await self.poll_once()
            if tick % followup_every == 0:
                await self.followups_once()
                self.cleanup()
            tick += 1
            await asyncio.sleep(interval)


def telegram_sandboxes(bot: Any, settings: Settings, llm: LLM | None) -> SandboxManager:
    """Sandboxes for the live bot: each chat is its own teacher, parent and owner."""
    from billing_agent.notify import TelegramNotifier

    def notifier_for(chat_id: int) -> Notifier:
        chat = str(chat_id)
        return TelegramNotifier(bot, teacher_chat_id=chat, owner_chat_id=chat)

    root = Path(settings.database_path).parent / "sandboxes"
    return SandboxManager(settings, notifier_for=notifier_for, llm=llm, root=root)


@contextlib.asynccontextmanager
async def running_sandboxes(manager: SandboxManager | None, interval: float) -> Any:
    if manager is None:
        yield None
        return
    task = asyncio.create_task(manager.loop(interval), name="sandboxes")
    try:
        yield task
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
