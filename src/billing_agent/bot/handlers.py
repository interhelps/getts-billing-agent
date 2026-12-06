"""Telegram handlers: /start, /help, demo role switch, jury entry point."""

from __future__ import annotations

import asyncio
import html
import logging
from typing import TYPE_CHECKING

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

if TYPE_CHECKING:
    from billing_agent.runtime import Runtime

log = logging.getLogger(__name__)

CB_JURY = "jury:start"
CB_HOW = "info:how"
CB_SCAN = "agent:scan"
CB_APPROVE = "apr:"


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
) -> Router:
    router = Router(name="core")
    background: set[asyncio.Task[None]] = set()

    def role_of(chat_id: int) -> str | None:
        return roles.get(chat_id) or default_role(chat_id, teacher_chat_id, owner_chat_id)

    async def run_scan(message: Message) -> None:
        assert runtime is not None
        try:
            result = await runtime.run_event(Event("billing_scan", {"trigger": "teacher_button"}))
            await message.answer(
                texts.scan_done(html.escape(result.summary), len(result.tool_calls), result.stop)
            )
        except Exception:
            log.exception("billing_scan failed")
            await message.answer("Расчёт не удался, подробности в журнале.")

    async def start_scan(message: Message, chat_id: int) -> None:
        if role_of(chat_id) != texts.ROLE_TEACHER:
            await message.answer(texts.SCAN_TEACHER_ONLY)
            return
        if runtime is None or runtime.llm is None:
            await message.answer(texts.NO_AGENT)
            return
        if runtime._run_lock.locked():
            await message.answer(texts.SCAN_BUSY)
            return
        await message.answer(texts.SCAN_STARTED)
        # Do not hold the webhook request open while the agent works.
        task = asyncio.create_task(run_scan(message))
        background.add(task)
        task.add_done_callback(background.discard)

    async def run_followups(message: Message) -> None:
        assert runtime is not None
        try:
            results = await runtime.run_followups_now()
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
        if runtime is None or runtime.llm is None:
            await message.answer(texts.NO_AGENT)
            return
        await message.answer(texts.FOLLOWUPS_STARTED)
        task = asyncio.create_task(run_followups(message))
        background.add(task)
        task.add_done_callback(background.discard)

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

    @router.callback_query(F.data == CB_JURY)
    async def on_jury(callback: CallbackQuery) -> None:
        await callback.answer()
        if callback.message is not None:
            await callback.message.answer(texts.JURY_SOON, reply_markup=roles_keyboard())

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
        if msg is None or runtime is None:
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
        result = await runtime.resolve_approval(
            parts[2], approve=parts[1] == "y", by=f"tg:{callback.from_user.id}"
        )
        await msg.edit_reply_markup(reply_markup=None)
        await msg.answer(texts.approval_result(result.status, result.reason))

    async def run_parent(message: Message, text: str) -> None:
        assert runtime is not None
        try:
            result = await runtime.handle_parent_message(parent_id, text)
            if result.stop != "end_turn":
                await message.answer(f"(Агент остановился: {result.stop})")
        except Exception:
            log.exception("parent_message failed")
            await message.answer("Сообщение не обработано, подробности в журнале.")

    # Last: anything not handled above gets a hint instead of silence.
    @router.message()
    async def on_other(message: Message) -> None:
        if (
            message.text
            and role_of(message.chat.id) == texts.ROLE_PARENT
            and runtime is not None
            and runtime.llm is not None
        ):
            await message.answer(texts.PARENT_RECEIVED)
            task = asyncio.create_task(run_parent(message, message.text))
            background.add(task)
            task.add_done_callback(background.discard)
            return
        await message.answer(texts.FREE_TEXT)

    return router
