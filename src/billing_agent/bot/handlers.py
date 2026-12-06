"""Telegram handlers: /start, /help, demo role switch, jury entry point."""

from __future__ import annotations

import asyncio
import html
import logging
from typing import TYPE_CHECKING, Any

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

from billing_agent.agent.loop import Event
from billing_agent.bot import texts
from billing_agent.sandbox import (
    DEMO_REFUND_STUDENT,
    TEST_CARDS,
    Sandbox,
    SandboxLimitError,
    SandboxManager,
)

if TYPE_CHECKING:
    from billing_agent.runtime import Runtime

log = logging.getLogger(__name__)

CB_JURY = "jury:start"
CB_HOW = "info:how"
CB_SCAN = "agent:scan"
CB_APPROVE = "apr:"
CB_CHECK = "jury:check"
CB_REFUND = "jury:refund"
CB_RESET = "jury:reset"
CB_CARDS = "jury:cards"
CB_OWNER = "jury:owner"
CB_REMIND = "jury:remind"


def jury_keyboard() -> InlineKeyboardMarkup:
    def row(label: str, data: str) -> list[InlineKeyboardButton]:
        return [InlineKeyboardButton(text=label, callback_data=data)]

    return InlineKeyboardMarkup(
        inline_keyboard=[
            row(texts.BTN_SCAN, CB_SCAN),
            row(texts.BTN_CHECK, CB_CHECK),
            row(texts.BTN_REMIND, CB_REMIND),
            row(texts.BTN_REFUND, CB_REFUND),
            row(texts.BTN_OWNER, CB_OWNER),
            row(texts.BTN_CARDS, CB_CARDS),
            row(texts.BTN_RESET, CB_RESET),
        ]
    )


class RoleStore:
    """Demo role per chat. In memory for now; moves to SQLite with the sandbox (step 5)."""

    def __init__(self) -> None:
        self._roles: dict[int, str] = {}

    def get(self, chat_id: int) -> str | None:
        return self._roles.get(chat_id)

    def set(self, chat_id: int, role: str) -> None:
        if role not in texts.ROLES:
            raise ValueError(f"unknown role {role!r}")
        self._roles[chat_id] = role


def start_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=texts.BTN_TRY_AS_JURY, callback_data=CB_JURY)],
            [InlineKeyboardButton(text=texts.BTN_SCAN, callback_data=CB_SCAN)],
            [InlineKeyboardButton(text=texts.BTN_HOW_IT_WORKS, callback_data=CB_HOW)],
        ]
    )


def roles_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=role) for role in texts.ROLES]],
        resize_keyboard=True,
        is_persistent=True,
    )


def default_role(
    chat_id: int, teacher_chat_id: str | None, owner_chat_id: str | None
) -> str | None:
    if teacher_chat_id and str(chat_id) == teacher_chat_id:
        return texts.ROLE_TEACHER
    if owner_chat_id and str(chat_id) == owner_chat_id:
        return texts.ROLE_OWNER
    return None


def build_router(
    *,
    school_name: str,
    roles: RoleStore,
    teacher_chat_id: str | None = None,
    owner_chat_id: str | None = None,
    runtime: Runtime | None = None,
    parent_id: str = "par_002",
    sandboxes: SandboxManager | None = None,
    public_base_url: str | None = None,
) -> Router:
    router = Router(name="core")
    background: set[asyncio.Task[None]] = set()

    def role_of(chat_id: int) -> str | None:
        return roles.get(chat_id) or default_role(chat_id, teacher_chat_id, owner_chat_id)

    def sandbox_of(chat_id: int) -> Sandbox | None:
        return sandboxes.get(chat_id) if sandboxes is not None else None

    def runtime_of(chat_id: int) -> Runtime | None:
        sandbox = sandbox_of(chat_id)
        return sandbox.runtime if sandbox is not None else runtime

    def in_background(coro: Any) -> None:
        # Do not hold the webhook request open while the agent works.
        task = asyncio.create_task(coro)
        background.add(task)
        task.add_done_callback(background.discard)

    async def count_run(message: Message) -> bool:
        """In a sandbox, one agent run counts against its limits."""
        sandbox = sandbox_of(message.chat.id)
        if sandbox is None or sandboxes is None:
            return True
        try:
            sandboxes.check_run(sandbox)
        except SandboxLimitError as exc:
            await message.answer(str(exc))
            return False
        return True

    async def run_scan(message: Message, rt: Runtime) -> None:
        try:
            result = await rt.run_event(Event("billing_scan", {"trigger": "teacher_button"}))
            await message.answer(
                texts.scan_done(
                    html.escape(result.summary), len(result.tool_calls), result.stop, result.usage
                )
            )
        except Exception:
            log.exception("billing_scan failed")
            await message.answer("Расчёт не удался, подробности в журнале.")

    async def start_scan(message: Message, chat_id: int) -> None:
        if role_of(chat_id) != texts.ROLE_TEACHER:
            await message.answer(texts.SCAN_TEACHER_ONLY)
            return
        rt = runtime_of(chat_id)
        if rt is None or rt.llm is None:
            await message.answer(texts.NO_AGENT)
            return
        if rt._run_lock.locked():
            await message.answer(texts.SCAN_BUSY)
            return
        if not await count_run(message):
            return
        await message.answer(texts.SCAN_STARTED)
        in_background(run_scan(message, rt))

    async def run_followups(message: Message, rt: Runtime) -> None:
        try:
            results = await rt.run_followups_now()
            results += await rt.run_reminders(max_students=10, force=True)
            if not results:
                await message.answer(texts.FOLLOWUPS_NONE)
                return
            runs = [
                (str(r.event.payload.get("student_id")), html.escape(r.summary), r.stop)
                for r in results
            ]
            await message.answer(texts.followups_done(runs))
        except Exception:
            log.exception("follow-up run failed")
            await message.answer("Напоминания не выполнены, подробности в журнале.")

    @router.message(Command("followups"))
    async def on_followups(message: Message) -> None:
        if role_of(message.chat.id) != texts.ROLE_TEACHER:
            await message.answer(texts.SCAN_TEACHER_ONLY)
            return
        rt = runtime_of(message.chat.id)
        if rt is None or rt.llm is None:
            await message.answer(texts.NO_AGENT)
            return
        if not await count_run(message):
            return
        await message.answer(texts.FOLLOWUPS_STARTED)
        in_background(run_followups(message, rt))

    @router.message(CommandStart())
    async def on_start(message: Message) -> None:
        chat_id = message.chat.id
        role = roles.get(chat_id) or default_role(chat_id, teacher_chat_id, owner_chat_id)
        if role and roles.get(chat_id) is None:
            roles.set(chat_id, role)
        await message.answer(texts.start_text(school_name, role), reply_markup=start_keyboard())

    @router.message(Command("help"))
    async def on_help(message: Message) -> None:
        await message.answer(texts.HELP)

    @router.message(Command("role"))
    async def on_role(message: Message) -> None:
        await message.answer(texts.CHOOSE_ROLE, reply_markup=roles_keyboard())

    @router.message(F.text.in_(texts.ROLES))
    async def on_role_chosen(message: Message) -> None:
        assert message.text is not None
        roles.set(message.chat.id, message.text)
        await message.answer(texts.role_set(message.text))

    async def open_sandbox(callback: CallbackQuery, *, reset: bool) -> None:
        await callback.answer()
        msg = callback.message if isinstance(callback.message, Message) else None
        if msg is None:
            return
        if sandboxes is None:
            await msg.answer(texts.NO_AGENT)
            return
        try:
            make = sandboxes.reset if reset else sandboxes.create
            sandbox = make(msg.chat.id, callback.from_user.id)
        except SandboxLimitError as exc:
            await msg.answer(str(exc))
            return
        roles.set(msg.chat.id, texts.ROLE_TEACHER)
        await msg.answer(texts.role_set(texts.ROLE_TEACHER), reply_markup=roles_keyboard())
        journal = (
            f"{public_base_url.rstrip('/')}/journal/{sandbox.journal_token}"
            if public_base_url
            else None
        )
        await msg.answer(texts.jury_intro(sandbox.code, journal), reply_markup=jury_keyboard())

    @router.callback_query(F.data == CB_JURY)
    async def on_jury(callback: CallbackQuery) -> None:
        await open_sandbox(callback, reset=False)

    @router.callback_query(F.data == CB_RESET)
    async def on_reset(callback: CallbackQuery) -> None:
        await open_sandbox(callback, reset=True)

    @router.callback_query(F.data == CB_CARDS)
    async def on_cards(callback: CallbackQuery) -> None:
        await callback.answer()
        if isinstance(callback.message, Message):
            await callback.message.answer(TEST_CARDS)

    @router.callback_query(F.data == CB_REMIND)
    async def on_remind(callback: CallbackQuery) -> None:
        await callback.answer()
        msg = callback.message if isinstance(callback.message, Message) else None
        if msg is None:
            return
        sandbox = sandbox_of(msg.chat.id)
        if sandbox is None:
            await msg.answer(texts.JURY_NO_SANDBOX)
            return
        if sandbox.runtime.llm is None:
            await msg.answer(texts.NO_AGENT)
            return
        if not await count_run(msg):
            return
        await msg.answer(texts.FOLLOWUPS_STARTED)
        in_background(run_followups(msg, sandbox.runtime))

    @router.callback_query(F.data == CB_CHECK)
    async def on_check(callback: CallbackQuery) -> None:
        await callback.answer()
        msg = callback.message if isinstance(callback.message, Message) else None
        if msg is None:
            return
        sandbox = sandbox_of(msg.chat.id)
        if sandbox is None or sandboxes is None:
            await msg.answer(texts.JURY_NO_SANDBOX)
            return
        sandboxes.touch(sandbox)
        await msg.answer(texts.JURY_CHECKING)
        events = await sandbox.runtime.poll_once()
        if not events:
            await msg.answer(texts.JURY_NOTHING_NEW)

    @router.callback_query(F.data == CB_REFUND)
    async def on_refund(callback: CallbackQuery) -> None:
        await callback.answer()
        msg = callback.message if isinstance(callback.message, Message) else None
        if msg is None:
            return
        sandbox = sandbox_of(msg.chat.id)
        if sandbox is None:
            await msg.answer(texts.JURY_NO_SANDBOX)
            return
        if not sandbox.runtime.store.paid_invoices(DEMO_REFUND_STUDENT):
            await msg.answer(texts.JURY_REFUND_NEEDS_PAYMENT)
            return
        if sandbox.runtime.llm is None:
            await msg.answer(texts.NO_AGENT)
            return
        if not await count_run(msg):
            return
        await msg.answer(f"<i>Родитель:</i> {html.escape(texts.JURY_REFUND_TEXT)}")
        await msg.answer(texts.PARENT_RECEIVED)
        in_background(run_parent(msg, sandbox.runtime, texts.JURY_REFUND_TEXT))

    @router.callback_query(F.data == CB_HOW)
    async def on_how(callback: CallbackQuery) -> None:
        await callback.answer()
        if callback.message is not None:
            await callback.message.answer(texts.HOW_IT_WORKS)

    @router.message(Command("scan"))
    async def on_scan_command(message: Message) -> None:
        await start_scan(message, message.chat.id)

    @router.callback_query(F.data == CB_SCAN)
    async def on_scan_button(callback: CallbackQuery) -> None:
        await callback.answer()
        if isinstance(callback.message, Message):
            await start_scan(callback.message, callback.message.chat.id)

    @router.callback_query(F.data.startswith(CB_APPROVE))
    async def on_approval(callback: CallbackQuery) -> None:
        msg = callback.message if isinstance(callback.message, Message) else None
        rt = runtime_of(msg.chat.id) if msg is not None else None
        if msg is None or rt is None:
            await callback.answer()
            return
        if role_of(msg.chat.id) != texts.ROLE_TEACHER:
            await callback.answer(texts.APPROVE_TEACHER_ONLY, show_alert=True)
            return
        parts = (callback.data or "").split(":")
        if len(parts) != 3 or parts[1] not in ("y", "n"):
            await callback.answer()
            return
        await callback.answer("Выполняю…" if parts[1] == "y" else "Отклоняю…")
        result = await rt.resolve_approval(
            parts[2], approve=parts[1] == "y", by=f"tg:{callback.from_user.id}"
        )
        await msg.edit_reply_markup(reply_markup=None)
        await msg.answer(texts.approval_result(result.status, result.reason))

    async def run_parent(message: Message, rt: Runtime, text: str) -> None:
        try:
            result = await rt.handle_parent_message(parent_id, text)
            if result.stop != "end_turn":
                await message.answer(f"(Агент остановился: {result.stop})")
        except Exception:
            log.exception("parent_message failed")
            await message.answer("Сообщение не обработано, подробности в журнале.")

    async def run_owner(message: Message, rt: Runtime, text: str) -> None:
        try:
            result = await rt.handle_owner_question(text)
            answer = html.escape(rt.for_staff(result.summary or "Нет ответа."))
            tail = "" if result.stop == "end_turn" else f"\n\n(Агент остановился: {result.stop})"
            await message.answer(f"<b>Ответ владельцу</b>\n{answer}{tail}")
        except Exception:
            log.exception("owner_question failed")
            await message.answer("Вопрос не обработан, подробности в журнале.")

    async def ask_owner(message: Message, rt: Runtime | None, text: str) -> None:
        if rt is None or rt.llm is None:
            await message.answer(texts.NO_AGENT)
            return
        if not await count_run(message):
            return
        await message.answer(texts.OWNER_RECEIVED)
        in_background(run_owner(message, rt, text))

    @router.callback_query(F.data == CB_OWNER)
    async def on_owner(callback: CallbackQuery) -> None:
        await callback.answer()
        msg = callback.message if isinstance(callback.message, Message) else None
        if msg is None:
            return
        sandbox = sandbox_of(msg.chat.id)
        if sandbox is None:
            await msg.answer(texts.JURY_NO_SANDBOX)
            return
        await msg.answer(f"<i>Владелец:</i> {html.escape(texts.JURY_OWNER_TEXT)}")
        await ask_owner(msg, sandbox.runtime, texts.JURY_OWNER_TEXT)

    # Last: anything not handled above gets a hint instead of silence.
    @router.message()
    async def on_other(message: Message) -> None:
        rt = runtime_of(message.chat.id)
        if (
            message.text
            and role_of(message.chat.id) == texts.ROLE_PARENT
            and rt is not None
            and rt.llm is not None
        ):
            if not await count_run(message):
                return
            await message.answer(texts.PARENT_RECEIVED)
            in_background(run_parent(message, rt, message.text))
            return
        if message.text and role_of(message.chat.id) == texts.ROLE_OWNER:
            await ask_owner(message, rt, message.text)
            return
        await message.answer(texts.FREE_TEXT)

    return router
