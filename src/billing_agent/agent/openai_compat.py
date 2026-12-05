"""Any OpenAI-compatible chat API (Nebius Token Factory by default) behind the ``LLM`` interface.

The agent loop speaks Anthropic-shaped messages (``tool_use`` / ``tool_result`` blocks). This
module converts them to Chat Completions (``tool_calls`` / ``role: tool``) and converts the reply
back to ``Block`` objects, so the loop, the toolbox and the tests do not change.

Reasoning models (Kimi K3.1 Pro thinks on every call) return ``reasoning_content``. It is kept as
a ``reasoning`` block and sent back on the assistant turn, so the model keeps its own reasoning
between tool calls.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from typing import Any

import openai

from billing_agent.agent.llm import Block, LLMResponse, LLMUnavailableError

log = logging.getLogger(__name__)

NEBIUS_BASE_URL = "https://api.tokenfactory.nebius.com/v1"
NEBIUS_MODEL = "moonshotai/Kimi-K3.1-Pro"
NEBIUS_FALLBACK_MODELS = ("zai-org/GLM-5.4",)

_STOP = {"tool_calls": "tool_use", "length": "max_tokens", "content_filter": "refusal"}
ERROR_PREFIX = "[ошибка инструмента] "


def to_openai_tools(tools: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t.get("description", ""),
                "parameters": t.get("input_schema") or {"type": "object", "properties": {}},
            },
        }
        for t in tools
    ]


def _block(item: Any) -> dict[str, Any]:
    if isinstance(item, Block):
        return item.to_param()
    if isinstance(item, dict):
        return item
    raise TypeError(f"unsupported content block {type(item).__name__}")


def _tool_result_text(block: dict[str, Any]) -> str:
    content = block.get("content", "")
    if isinstance(content, list):
        content = "\n".join(c.get("text", "") for c in content if isinstance(c, dict))
    text = str(content)
    return ERROR_PREFIX + text if block.get("is_error") else text


def to_openai_messages(system: str, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [{"role": "system", "content": system}]
    for message in messages:
        role, content = message["role"], message["content"]
        if isinstance(content, str):
            out.append({"role": role, "content": content})
            continue
        blocks = [_block(b) for b in content]
        if role == "assistant":
            texts = [b["text"] for b in blocks if b["type"] == "text" and b.get("text")]
            reasoning = [b["text"] for b in blocks if b["type"] == "reasoning" and b.get("text")]
            calls = [
                {
                    "id": b["id"],
                    "type": "function",
                    "function": {
                        "name": b["name"],
                        "arguments": json.dumps(b.get("input") or {}, ensure_ascii=False),
                    },
                }
                for b in blocks
                if b["type"] == "tool_use"
            ]
            msg: dict[str, Any] = {"role": "assistant", "content": "\n".join(texts) or None}
            if calls:
                msg["tool_calls"] = calls
            if reasoning:
                msg["reasoning_content"] = "\n".join(reasoning)
            out.append(msg)
            continue
        # user turn: tool results become ``role: tool`` messages, in order, then any text
        texts = []
        for b in blocks:
            if b["type"] == "tool_result":
                out.append(
                    {
                        "role": "tool",
                        "tool_call_id": b["tool_use_id"],
                        "content": _tool_result_text(b),
                    }
                )
            elif b["type"] == "text":
                texts.append(b["text"])
        if texts:
            out.append({"role": "user", "content": "\n".join(texts)})
    return out


def _arguments(raw: str | None) -> dict[str, Any]:
    """Tool arguments as a dict. Broken JSON becomes an argument no tool accepts, so the toolbox
    answers with an error and the model can try again; a tool never runs on guessed input."""
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        return {"_invalid_json": raw[:500]}
    return value if isinstance(value, dict) else {"_invalid_json": raw[:500]}


def from_openai_message(message: Any) -> list[Block]:
    blocks: list[Block] = []
    extra = getattr(message, "model_extra", None) or {}
    reasoning = extra.get("reasoning_content") or extra.get("reasoning")
    if reasoning:
        blocks.append(Block("reasoning", text=str(reasoning)))
    if message.content:
        blocks.append(Block("text", text=message.content))
    for call in message.tool_calls or []:
        function = getattr(call, "function", None)
        if function is None:  # not a function call
            continue
        blocks.append(
            Block("tool_use", id=call.id, name=function.name, input=_arguments(function.arguments))
        )
    return blocks


class OpenAICompatLLM:
    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        base_url: str = NEBIUS_BASE_URL,
        max_tokens: int = 16000,
        reasoning_effort: str | None = None,
        timeout: float = 180.0,
        max_retries: int = 1,
    ) -> None:
        self.client = openai.AsyncOpenAI(
            api_key=api_key, base_url=base_url, timeout=timeout, max_retries=max_retries
        )
        self.model = model
        self.max_tokens = max_tokens
        self.reasoning_effort = reasoning_effort

    def _request(
        self, system: str, tools: Sequence[dict[str, Any]], messages: list[dict[str, Any]]
    ) -> dict[str, Any]:
        request: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "messages": to_openai_messages(system, messages),
            "tools": to_openai_tools(tools),
        }
        if self.reasoning_effort:
            request["extra_body"] = {"reasoning_effort": self.reasoning_effort}
        return request

    async def create(
        self, *, system: str, tools: Sequence[dict[str, Any]], messages: list[dict[str, Any]]
    ) -> LLMResponse:
        try:
            response = await self.client.chat.completions.create(
                **self._request(system, tools, messages)
            )
        except openai.AuthenticationError as exc:
            raise LLMUnavailableError(f"{self.model}: credentials are missing or invalid") from exc
        except openai.RateLimitError as exc:
            raise LLMUnavailableError(f"{self.model}: rate limit or no credits left") from exc
        except openai.APIStatusError as exc:
            raise LLMUnavailableError(f"{self.model}: API error {exc.status_code}") from exc
        except openai.APIConnectionError as exc:  # includes timeouts
            raise LLMUnavailableError(f"{self.model}: API is unreachable or timed out") from exc
        if not response.choices:
            raise LLMUnavailableError(f"{self.model}: empty response")
        choice = response.choices[0]
        blocks = from_openai_message(choice.message)
        has_calls = any(b.type == "tool_use" for b in blocks)
        stop = "tool_use" if has_calls else _STOP.get(choice.finish_reason or "", "end_turn")
        usage: dict[str, int] = {}
        if response.usage is not None:
            details = response.usage.prompt_tokens_details
            cached = (details.cached_tokens or 0) if details else 0
            usage = {
                "input": response.usage.prompt_tokens - cached,
                "output": response.usage.completion_tokens,
                "cache_read": cached,
            }
        return LLMResponse(content=blocks, stop_reason=stop, usage=usage, model=response.model)
