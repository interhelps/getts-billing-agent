"""Outgoing messages to the teacher, the owner and parents.

The agent addresses people by internal ID; this module resolves the chat. Until the jury sandbox
(step 5) gives each demo parent a chat, parent messages go to the teacher chat with a header,
so the demo shows exactly what the parent would get.
"""

from __future__ import annotations

import html
import logging
from dataclasses import dataclass, field
from typing import Protocol

from aiogram import Bot
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

log = logging.getLogger(__name__)

Buttons = list[tuple[str, str]]  # (text, callback_data)


class Notifier(Protocol):
    async def send(
        self,
        recipient_id: str,
        text: str,
        *,
        header: str | None = None,
        buttons: Buttons | None = None,
    ) -> bool: ...


@dataclass
class SentMessage:
    recipient_id: str
    text: str
    header: str | None
    buttons: Buttons | None


@dataclass
class RecordingNotifier:
    """For tests and dry runs: keeps messages instead of sending them."""

    sent: list[SentMessage] = field(default_factory=list)

    async def send(
        self,
        recipient_id: str,
        text: str,
        *,
        header: str | None = None,
        buttons: Buttons | None = None,
    ) -> bool:
        self.sent.append(SentMessage(recipient_id, text, header, buttons))
        return True

    def to(self, recipient_prefix: str) -> list[SentMessage]:
        return [m for m in self.sent if m.recipient_id.startswith(recipient_prefix)]


class TelegramNotifier:
    def __init__(self, bot: Bot, *, teacher_chat_id: str | None, owner_chat_id: str | None) -> None:
        self.bot = bot
        self.teacher_chat_id = teacher_chat_id
        self.owner_chat_id = owner_chat_id or teacher_chat_id

    def _chat_for(self, recipient_id: str) -> str | None:
        if recipient_id == "owner":
            return self.owner_chat_id
        # teacher, tch_* and (for now) par_* all land in the teacher chat
        return self.teacher_chat_id

    async def send(
        self,
        recipient_id: str,
        text: str,
        *,
        header: str | None = None,
        buttons: Buttons | None = None,
    ) -> bool:
        chat = self._chat_for(recipient_id)
        if not chat:
            log.warning("no chat configured for recipient %s", recipient_id)
            return False
        body = html.escape(text)
        if header:
            body = f"<b>{html.escape(header)}</b>\n{body}"
        markup = None
        if buttons:
            markup = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text=t, callback_data=d) for t, d in buttons]
                ]
            )
        await self.bot.send_message(chat, body, reply_markup=markup)
        return True
