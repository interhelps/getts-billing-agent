"""Local development: run the bot with long polling (no public URL needed).

Run: ``uv run python -m billing_agent.bot``. It removes any webhook first, so do not run it
against the bot that serves the public stand.
"""

from __future__ import annotations

import asyncio
import logging

from billing_agent.agent.providers import describe as describe_llm
from billing_agent.bot.app import COMMANDS, build_bot, build_dispatcher
from billing_agent.config import get_settings
from billing_agent.notify import TelegramNotifier
from billing_agent.runtime import Runtime, running_tracker
from billing_agent.sandbox import running_sandboxes, telegram_sandboxes
from billing_agent.tenants import load_tenant


async def main() -> None:
    settings = get_settings()
    logging.basicConfig(level=settings.log_level)
    tenant = load_tenant(settings=settings)
    bot = build_bot(settings)
    notifier = TelegramNotifier(
        bot, teacher_chat_id=settings.teacher_chat_id, owner_chat_id=settings.owner_chat_id
    )
    runtime = Runtime(settings, tenant, notifier=notifier)
    logging.getLogger(__name__).info(
        "agent model: %s (%s)",
        "connected" if runtime.llm else "not configured: no API key",
        describe_llm(settings),
    )
    sandboxes = telegram_sandboxes(bot, settings, runtime.llm)
    dp = build_dispatcher(settings, tenant, runtime=runtime, sandboxes=sandboxes)
    await bot.delete_webhook(drop_pending_updates=False)
    await bot.set_my_commands(COMMANDS)
    interval = settings.tracker_interval_seconds
    async with running_tracker(runtime, interval), running_sandboxes(sandboxes, interval):
        await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
