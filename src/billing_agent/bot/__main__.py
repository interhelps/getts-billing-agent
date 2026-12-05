"""Local development: run the bot with long polling (no public URL needed).

Run: ``uv run python -m billing_agent.bot``. It removes any webhook first, so do not run it
against the bot that serves the public stand.
"""

from __future__ import annotations

import asyncio
import logging

from billing_agent.bot.app import COMMANDS, build_bot, build_dispatcher
from billing_agent.config import get_settings
from billing_agent.tenants import load_tenant


async def main() -> None:
    settings = get_settings()
    logging.basicConfig(level=settings.log_level)
    tenant = load_tenant(settings=settings)
    bot = build_bot(settings)
    dp = build_dispatcher(settings, tenant)
    await bot.delete_webhook(drop_pending_updates=False)
    await bot.set_my_commands(COMMANDS)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
