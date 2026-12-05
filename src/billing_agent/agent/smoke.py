"""One cheap live call per configured model: does it answer and call a tool?

    uv run python -m billing_agent.agent.smoke

No YooKassa calls and no school data: one fake tool and one short instruction. Prints the
model, stop reason, tool call, token usage and time; never the key.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from billing_agent.agent.llm import LLM, Block, FallbackLLM, LLMUnavailableError
from billing_agent.agent.providers import build_llm, describe
from billing_agent.config import get_settings

TOOL = {
    "name": "list_students",
    "description": "Список учеников школы с их ID.",
    "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
}
SYSTEM = "Ты помощник по биллингу. Отвечай кратко по-русски."
TASK = "Вызови инструмент list_students, затем назови ID учеников."
RESULT = '{"students": [{"id": "stu_001"}, {"id": "stu_002"}]}'


def _param(block: Any) -> Any:
    return block.to_param() if isinstance(block, Block) else block


async def check(name: str, llm: LLM) -> bool:
    started = time.monotonic()
    try:
        response = await llm.create(
            system=SYSTEM, tools=[TOOL], messages=[{"role": "user", "content": TASK}]
        )
    except LLMUnavailableError as exc:
        print(f"✗ {name}: {exc}")
        return False
    uses = [b for b in response.content if getattr(b, "type", "") == "tool_use"]
    calls = [b.name for b in uses]
    took = time.monotonic() - started
    print(
        f"{'✓' if calls == ['list_students'] else '?'} {name}: stop={response.stop_reason} "
        f"tools={calls} usage={response.usage} {took:.1f}s"
    )
    if calls != ["list_students"]:
        return False
    # second turn: the tool result (and any reasoning) goes back, a text answer must come out
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": TASK},
        {"role": "assistant", "content": [_param(b) for b in response.content]},
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": uses[0].id, "content": RESULT},
            ],
        },
    ]
    try:
        final = await llm.create(system=SYSTEM, tools=[TOOL], messages=messages)
    except LLMUnavailableError as exc:
        print(f"✗ {name} turn 2: {exc}")
        return False
    answer = " ".join(b.text for b in final.content if getattr(b, "type", "") == "text")
    ok = final.stop_reason == "end_turn" and "stu_" in answer
    print(f"{'✓' if ok else '?'} {name} turn 2: stop={final.stop_reason} answer={answer[:120]!r}")
    return ok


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
