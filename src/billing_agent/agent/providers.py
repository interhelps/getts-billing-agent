"""Builds the model client from settings: which provider, which models, in which order.

``LLM_PROVIDER``:
- ``nebius`` (default): Nebius Token Factory, ``NEBIUS_API_KEY``; Kimi K3.1 Pro, then GLM-5.4;
- ``openai_compat``: any OpenAI-compatible API, ``LLM_API_KEY`` and ``LLM_BASE_URL``;
- ``anthropic``: the Claude API, ``ANTHROPIC_API_KEY`` (or the SDK's own credential lookup).

``LLM_MODEL`` overrides the first model. ``LLM_FALLBACK_MODELS`` is a comma-separated list on
the same provider (``none`` turns fallback off).
"""

from __future__ import annotations

import os

from billing_agent.agent.llm import LLM, AnthropicLLM, FallbackLLM
from billing_agent.agent.openai_compat import (
    NEBIUS_BASE_URL,
    NEBIUS_FALLBACK_MODELS,
    NEBIUS_MODEL,
    OpenAICompatLLM,
)
from billing_agent.config import Settings

PROVIDERS = ("nebius", "openai_compat", "anthropic")


def _secret(value: object) -> str | None:
    get = getattr(value, "get_secret_value", None)
    secret = get() if get else None
    return secret or None


def _fallbacks(settings: Settings, default: tuple[str, ...]) -> list[str]:
    raw = (settings.llm_fallback_models or "").strip()
    if raw.lower() == "none":
        return []
    if not raw:
        return list(default)
    return [m.strip() for m in raw.split(",") if m.strip()]


def describe(settings: Settings) -> str:
    """Provider and model chain for logs. Never includes a key."""
    provider = settings.llm_provider
    if provider == "anthropic":
        return f"anthropic: {settings.llm_model or 'claude-opus-5-5'}"
    default_model = NEBIUS_MODEL if provider == "nebius" else ""
    default_fallbacks = NEBIUS_FALLBACK_MODELS if provider == "nebius" else ()
    models = [settings.llm_model or default_model, *_fallbacks(settings, default_fallbacks)]
    return f"{provider}: " + " → ".join(m for m in models if m)


def build_llm(settings: Settings) -> LLM | None:
    """The configured model client, or ``None`` when its key is not set."""
    provider = settings.llm_provider
    if provider not in PROVIDERS:
        raise ValueError(f"LLM_PROVIDER must be one of {', '.join(PROVIDERS)}, not {provider!r}")

    if provider == "anthropic":
        key = _secret(settings.anthropic_api_key)
        env = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
        if not (key or any(os.environ.get(name) for name in env)):
            return None
        return AnthropicLLM(api_key=key, model=settings.llm_model or None)

    if provider == "nebius":
        key = _secret(settings.nebius_api_key)
        base_url = settings.llm_base_url or NEBIUS_BASE_URL
        models = [settings.llm_model or NEBIUS_MODEL, *_fallbacks(settings, NEBIUS_FALLBACK_MODELS)]
    else:
        key = _secret(settings.llm_api_key)
        if not settings.llm_base_url or not settings.llm_model:
            raise ValueError("LLM_PROVIDER=openai_compat needs LLM_BASE_URL and LLM_MODEL")
        base_url = settings.llm_base_url
        models = [settings.llm_model, *_fallbacks(settings, ())]
    if not key:
        return None

    chain: list[tuple[str, LLM]] = [
        (
            model,
            OpenAICompatLLM(
                api_key=key,
                model=model,
                base_url=base_url,
                max_tokens=settings.llm_max_tokens,
                reasoning_effort=settings.llm_reasoning_effort or None,
            ),
        )
        for model in dict.fromkeys(models)  # unique, order kept
    ]
    return chain[0][1] if len(chain) == 1 else FallbackLLM(chain)
