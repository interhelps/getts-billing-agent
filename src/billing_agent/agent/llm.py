"""Model provider behind one small interface, so tests run with a scripted model.

``AnthropicLLM`` uses the Messages API (beta namespace for server-side refusal fallbacks):
- ``claude-opus-5-5`` by default, adaptive thinking (always on for this model), effort ``medium``;
- ``fallbacks: "default"`` so a safety decline is retried server-side on a fallback model;
- top-level ``cache_control`` caches the stable prefix (tools + system).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

import anthropic

DEFAULT_MODEL = "claude-opus-5-5"
FALLBACK_BETA = "server-side-fallback-2026-07-01"


@dataclass
class LLMResponse:
    content: list[Any]
    """Content blocks as returned (SDK objects or ``Block``); passed back unchanged."""
    stop_reason: str | None
    usage: dict[str, int] = field(default_factory=dict)
    model: str | None = None


class LLM(Protocol):
    async def create(
        self, *, system: str, tools: Sequence[dict[str, Any]], messages: list[dict[str, Any]]
    ) -> LLMResponse: ...


class LLMUnavailableError(RuntimeError):
    """No credentials, or the provider failed after the SDK's own retries."""


class AnthropicLLM:
    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str | None = None,
        effort: str = "medium",
        max_tokens: int = 16000,
    ) -> None:
        # Without api_key the SDK resolves ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN / a profile.
        self.client = (
            anthropic.AsyncAnthropic(api_key=api_key) if api_key else anthropic.AsyncAnthropic()
        )
        self.model = model or DEFAULT_MODEL
        self.effort = effort
        self.max_tokens = max_tokens

    def _request(
        self, system: str, tools: Sequence[dict[str, Any]], messages: list[dict[str, Any]]
    ) -> dict[str, Any]:
        return {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "system": system,
            "tools": list(tools),
            "messages": messages,
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": self.effort},
            "cache_control": {"type": "ephemeral"},
            "betas": [FALLBACK_BETA],
            "fallbacks": "default",
        }

    async def create(
        self, *, system: str, tools: Sequence[dict[str, Any]], messages: list[dict[str, Any]]
    ) -> LLMResponse:
        try:
            response = await self.client.beta.messages.create(
                **self._request(system, tools, messages)
            )
        except anthropic.AuthenticationError as exc:
            raise LLMUnavailableError("model credentials are missing or invalid") from exc
        except anthropic.RateLimitError as exc:
            raise LLMUnavailableError("model rate limit, try again later") from exc
        except anthropic.APIStatusError as exc:
            raise LLMUnavailableError(f"model API error {exc.status_code}") from exc
        except anthropic.APIConnectionError as exc:
            raise LLMUnavailableError("model API is unreachable") from exc
        usage = response.usage
        return LLMResponse(
            content=list(response.content),
            stop_reason=response.stop_reason,
            usage={
                "input": usage.input_tokens,
                "output": usage.output_tokens,
                "cache_read": usage.cache_read_input_tokens or 0,
                "cache_write": usage.cache_creation_input_tokens or 0,
            },
            model=response.model,
        )


@dataclass
class Block:
    """A content block with the same attributes as SDK blocks (for the scripted model)."""

    type: str
    text: str = ""
    id: str = ""
    name: str = ""
    input: dict[str, Any] = field(default_factory=dict)

    def to_param(self) -> dict[str, Any]:
        if self.type == "tool_use":
            return {"type": "tool_use", "id": self.id, "name": self.name, "input": self.input}
        return {"type": "text", "text": self.text}


def text(value: str) -> Block:
    return Block("text", text=value)


def tool_use(id: str, name: str, **arguments: Any) -> Block:
    return Block("tool_use", id=id, name=name, input=arguments)


Turn = list[Block] | Callable[[list[dict[str, Any]]], list[Block]]


@dataclass
class ScriptedLLM:
    """Returns prepared turns in order and records what it was sent. A turn may be a function
    of the messages so far, to use IDs that earlier tool results returned."""

    turns: list[Turn]
    requests: list[dict[str, Any]] = field(default_factory=list)

    async def create(
        self, *, system: str, tools: Sequence[dict[str, Any]], messages: list[dict[str, Any]]
    ) -> LLMResponse:
        self.requests.append({"system": system, "tools": list(tools), "messages": list(messages)})
        if not self.turns:
            return LLMResponse([text("Готово.")], "end_turn")
        turn = self.turns.pop(0)
        blocks = turn(messages) if callable(turn) else turn
        stop = "tool_use" if any(b.type == "tool_use" for b in blocks) else "end_turn"
        return LLMResponse(list(blocks), stop)
