"""One cheap live call per configured model: does it answer and call a tool?

    uv run python -m billing_agent.agent.smoke

No YooKassa calls and no school data: one fake tool and one short instruction. Prints the
model, stop reason, tool call, token usage and time; never the key.
"""

from __future__ import annotations

import asyncio
import time

from billing_agent.agent.llm import LLM, FallbackLLM, LLMUnavailableError
from billing_agent.agent.providers import build_llm, describe
from billing_agent.config import get_settings

TOOL = {
    "name": "list_students",
    "description": "Список учеников школы с их ID.",
    "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
}
SYSTEM = "Ты помощник по биллингу. Отвечай кратко по-русски."
TASK = "Вызови инструмент list_students, чтобы узнать учеников."


async def check(name: str, llm: LLM) -> bool:
    started = time.monotonic()
    try:
        response = await llm.create(
            system=SYSTEM, tools=[TOOL], messages=[{"role": "user", "content": TASK}]
        )
    except LLMUnavailableError as exc:
        print(f"✗ {name}: {exc}")
        return False
    calls = [b.name for b in response.content if getattr(b, "type", "") == "tool_use"]
    took = time.monotonic() - started
    print(
        f"{'✓' if calls == ['list_students'] else '?'} {name}: stop={response.stop_reason} "
        f"tools={calls} usage={response.usage} {took:.1f}s"
    )
    return calls == ["list_students"]


async def main() -> int:
    settings = get_settings()
    print(describe(settings))
    llm = build_llm(settings)
    if llm is None:
        print("no API key for this provider")
        return 1
    chain = llm.chain if isinstance(llm, FallbackLLM) else [(settings.llm_model or "model", llm)]
    results = [await check(name, model) for name, model in chain]
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
