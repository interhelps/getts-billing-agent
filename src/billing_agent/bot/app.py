"""Bot and dispatcher factory shared by the webhook (FastAPI) and local polling."""

from __future__ import annotations

from typing import TYPE_CHECKING

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import BotCommand

from billing_agent.bot.handlers import RoleStore, build_router
from billing_agent.config import Settings
from billing_agent.tenants import Tenant

if TYPE_CHECKING:
    from billing_agent.runtime import Runtime
    from billing_agent.sandbox import SandboxManager

COMMANDS = [
    BotCommand(command="start", description="Начать"),
    BotCommand(command="scan", description="Рассчитать неделю"),
    BotCommand(command="followups", description="Выполнить напоминания сейчас (демо)"),
    BotCommand(command="role", description="Сменить роль (демо)"),
    BotCommand(command="help", description="Помощь"),
]
WEBHOOK_PATH = "/telegram/webhook"


def build_bot(settings: Settings) -> Bot:
    if settings.telegram_bot_token is None:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not set")
    return Bot(
        token=settings.telegram_bot_token.get_secret_value(),
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )


def build_dispatcher(
    settings: Settings,
    tenant: Tenant,
    roles: RoleStore | None = None,
    runtime: Runtime | None = None,
    sandboxes: SandboxManager | None = None,
) -> Dispatcher:
    dp = Dispatcher()
    dp.include_router(
        build_router(
            school_name=tenant.school.name,
            roles=roles or RoleStore(),
            teacher_chat_id=settings.teacher_chat_id,
            owner_chat_id=settings.owner_chat_id,
            runtime=runtime,
            parent_id=settings.demo_parent_id,
            sandboxes=sandboxes,
            public_base_url=settings.public_base_url,
        )
    )
    return dp


def webhook_url(settings: Settings) -> str | None:
    if not settings.public_base_url:
        return None
    return settings.public_base_url.rstrip("/") + WEBHOOK_PATH
