"""Model provider behind one small interface, so tests run with a scripted model.

Providers: ``AnthropicLLM`` (below) and ``OpenAICompatLLM`` (``openai_compat.py``, Nebius by
default). ``FallbackLLM`` tries several in order.

``AnthropicLLM`` uses the Messages API (beta namespace for server-side refusal fallbacks):
- ``claude-opus-5-5`` by default, adaptive thinking (always on for this model), effort ``medium``;
- ``fallbacks: "default"`` so a safety decline is retried server-side on a fallback model;
- top-level ``cache_control`` caches the stable prefix (tools + system).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

import anthropic

log = logging.getLogger(__name__)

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


class FallbackLLM:
    """Tries models in order; the first answer wins. A model that failed is skipped for
    ``cooldown`` seconds so every step of a run does not wait for the same timeout again.

    All models in one chain must speak the same message format (all OpenAI-compatible, or all
    Anthropic): a run can switch models between steps."""

    def __init__(
        self,
        chain: Sequence[tuple[str, LLM]],
        *,
        cooldown: float = 120.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not chain:
            raise ValueError("empty model chain")
        self.chain = list(chain)
        self.cooldown = cooldown
        self.clock = clock
        self._failed_at: dict[str, float] = {}

    def _order(self) -> list[tuple[str, LLM]]:
        now = self.clock()
        ready = [c for c in self.chain if now - self._failed_at.get(c[0], -1e18) >= self.cooldown]
        cooling = [c for c in self.chain if c not in ready]
        return ready + cooling  # cooling models still get a last try

    async def create(
        self, *, system: str, tools: Sequence[dict[str, Any]], messages: list[dict[str, Any]]
    ) -> LLMResponse:
        errors: list[str] = []
        for name, llm in self._order():
            try:
                response = await llm.create(system=system, tools=tools, messages=messages)
            except LLMUnavailableError as exc:
                self._failed_at[name] = self.clock()
                errors.append(str(exc))
                log.warning("model %s failed (%s), trying the next one", name, exc)
                continue
            self._failed_at.pop(name, None)
            response.model = response.model or name
            return response
        raise LLMUnavailableError("all models failed: " + "; ".join(errors))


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
        if self.type == "reasoning":  # OpenAI-compatible reasoning models only
            return {"type": "reasoning", "text": self.text}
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
