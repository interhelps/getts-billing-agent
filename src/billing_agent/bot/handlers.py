"""Telegram handlers: /start, /help, demo role switch, jury entry point."""

from __future__ import annotations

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

from billing_agent.bot import texts

CB_JURY = "jury:start"
CB_HOW = "info:how"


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
) -> Router:
    router = Router(name="core")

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

    # Last: anything not handled above gets a hint instead of silence.
    @router.message()
    async def on_other(message: Message) -> None:
        await message.answer(texts.FREE_TEXT)

    return router
