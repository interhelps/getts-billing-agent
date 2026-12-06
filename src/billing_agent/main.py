"""FastAPI entry point: Telegram webhook and health check. The dashboard comes in step 7."""

from __future__ import annotations

import hashlib
import hmac
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from aiogram import Bot, Dispatcher
from aiogram.types import Update
from fastapi import FastAPI, Header, HTTPException, Request

from billing_agent.bot.app import COMMANDS, WEBHOOK_PATH, build_bot, build_dispatcher, webhook_url
from billing_agent.config import Settings, get_settings
from billing_agent.dashboard import mount_dashboard
from billing_agent.notify import TelegramNotifier
from billing_agent.runtime import Runtime, running_tracker
from billing_agent.sandbox import SandboxManager, running_sandboxes, telegram_sandboxes
from billing_agent.tenants import load_tenant

log = logging.getLogger(__name__)


def telegram_secret_token(secret: str) -> str:
    """Telegram allows only ``A-Z a-z 0-9 _ -`` in a webhook secret; hosting platforms may
    generate base64. The hex SHA-256 of the configured secret is always valid."""
    return hashlib.sha256(secret.encode()).hexdigest()


def create_app(
    settings: Settings | None = None,
    bot: Bot | None = None,
    dp: Dispatcher | None = None,
    runtime: Runtime | None = None,
    sandboxes_override: SandboxManager | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    tenant = load_tenant(settings=settings)
    bot = bot or build_bot(settings)
    if runtime is None and dp is None:
        notifier = TelegramNotifier(
            bot, teacher_chat_id=settings.teacher_chat_id, owner_chat_id=settings.owner_chat_id
        )
        runtime = Runtime(settings, tenant, notifier=notifier)
    sandboxes = sandboxes_override
    if sandboxes is None and dp is None and runtime is not None:
        sandboxes = telegram_sandboxes(bot, settings, runtime.llm)
    dp = dp or build_dispatcher(settings, tenant, runtime=runtime, sandboxes=sandboxes)
    secret = settings.telegram_webhook_secret

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        url = webhook_url(settings)
        if url and secret is not None:
            await bot.set_webhook(
                url,
                secret_token=telegram_secret_token(secret.get_secret_value()),
                allowed_updates=["message", "callback_query"],
            )
            await bot.set_my_commands(COMMANDS)
            log.info("telegram webhook set")
        else:
            log.warning("PUBLIC_BASE_URL or TELEGRAM_WEBHOOK_SECRET is empty: webhook not set")
        if runtime is not None:
            interval = settings.tracker_interval_seconds
            async with running_tracker(runtime, interval), running_sandboxes(sandboxes, interval):
                yield
        else:
            yield
        await bot.session.close()

    app = FastAPI(title="GETTS Billing Agent", lifespan=lifespan)

    main_token = settings.dashboard_token.get_secret_value() if settings.dashboard_token else ""

    def resolve(token: str) -> tuple[Runtime, str] | None:
        sandbox = sandboxes.by_token(token) if sandboxes is not None else None
        if sandbox is not None:
            return sandbox.runtime, f"Песочница {sandbox.code}: журнал MCP"
        if runtime is not None and len(main_token) >= 16 and hmac.compare_digest(token, main_token):
            return runtime, f"{tenant.school.name}: журнал MCP"
        return None

    mount_dashboard(app, resolve)

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {"ok": True, "tenant": tenant.school.id}

    @app.post(WEBHOOK_PATH)
    async def telegram_webhook(
        request: Request,
        x_telegram_bot_api_secret_token: str | None = Header(default=None),
    ) -> dict[str, bool]:
        expected = telegram_secret_token(secret.get_secret_value()) if secret is not None else None
        if (
            not expected
            or not x_telegram_bot_api_secret_token
            or not hmac.compare_digest(x_telegram_bot_api_secret_token, expected)
        ):
            raise HTTPException(status_code=403, detail="forbidden")
        update = Update.model_validate(await request.json(), context={"bot": bot})
        await dp.feed_update(bot, update)
        return {"ok": True}

    return app


def app_factory() -> FastAPI:
    """For ``uvicorn billing_agent.main:app_factory --factory``."""
    return create_app()
