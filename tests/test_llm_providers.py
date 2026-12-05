"""OpenAI-compatible provider, fallback chain and provider selection. No network."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import pytest
from openai.types.chat import ChatCompletion, ChatCompletionMessage

from billing_agent.agent.llm import (
    Block,
    FallbackLLM,
    LLMResponse,
    LLMUnavailableError,
    text,
    tool_use,
)
from billing_agent.agent.loop import Event, run_agent
from billing_agent.agent.openai_compat import (
    ERROR_PREFIX,
    NEBIUS_BASE_URL,
    OpenAICompatLLM,
    from_openai_message,
    to_openai_messages,
    to_openai_tools,
)
from billing_agent.agent.providers import build_llm, describe
from billing_agent.config import Settings

TOOL = {
    "name": "list_students",
    "description": "Список учеников",
    "input_schema": {"type": "object", "properties": {"limit": {"type": "integer"}}},
}


def completion(message: dict[str, Any], finish: str, usage: dict[str, Any] | None = None) -> Any:
    return ChatCompletion.model_validate(
        {
            "id": "c",
            "object": "chat.completion",
            "created": 0,
            "model": "moonshotai/Kimi-K3.1-Pro",
            "choices": [{"index": 0, "finish_reason": finish, "message": message}],
            "usage": usage
            or {
                "prompt_tokens": 100,
                "completion_tokens": 20,
                "total_tokens": 120,
                "prompt_tokens_details": {"cached_tokens": 60},
            },
        }
    )


class FakeCompletions:
    def __init__(self, replies: list[Any]) -> None:
        self.replies = replies
        self.requests: list[dict[str, Any]] = []

    async def create(self, **request: Any) -> Any:
        self.requests.append(request)
        return self.replies.pop(0)


def fake_llm(replies: list[Any], **kwargs: Any) -> tuple[OpenAICompatLLM, FakeCompletions]:
    llm = OpenAICompatLLM(api_key="test", model="moonshotai/Kimi-K3.1-Pro", **kwargs)
    completions = FakeCompletions(replies)

    class Chat:
        pass

    class Client:
        chat = Chat()

    Client.chat.completions = completions  # type: ignore[attr-defined]
    llm.client = Client()  # type: ignore[assignment]
    return llm, completions


# conversion


def test_tools_become_functions() -> None:
    assert to_openai_tools([TOOL]) == [
        {
            "type": "function",
            "function": {
                "name": "list_students",
                "description": "Список учеников",
                "parameters": TOOL["input_schema"],
            },
        }
    ]


def test_messages_round_trip_to_chat_format() -> None:
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "Событие: billing_scan"},
        {
            "role": "assistant",
            "content": [
                Block("reasoning", text="нужно посмотреть учеников"),
                text("Смотрю."),
                tool_use("call_1", "list_students", limit=5),
                tool_use("call_2", "get_student_context", student_id="stu_1"),
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "call_1", "content": "[]"},
                {
                    "type": "tool_result",
                    "tool_use_id": "call_2",
                    "content": '{"error":"нет"}',
                    "is_error": True,
                },
            ],
        },
    ]
    out = to_openai_messages("SYSTEM", messages)
    assert out[0] == {"role": "system", "content": "SYSTEM"}
    assert out[1] == {"role": "user", "content": "Событие: billing_scan"}
    assistant = out[2]
    assert assistant["content"] == "Смотрю."
    assert assistant["reasoning_content"] == "нужно посмотреть учеников"
    assert [c["id"] for c in assistant["tool_calls"]] == ["call_1", "call_2"]
    assert json.loads(assistant["tool_calls"][1]["function"]["arguments"]) == {
        "student_id": "stu_1"
    }
    assert out[3] == {"role": "tool", "tool_call_id": "call_1", "content": "[]"}
    assert out[4]["content"] == ERROR_PREFIX + '{"error":"нет"}'
    assert len(out) == 5


def test_reply_becomes_blocks() -> None:
    message = ChatCompletionMessage.model_validate(
        {
            "role": "assistant",
            "content": None,
            "reasoning_content": "думаю",
            "tool_calls": [
                {"id": "a", "type": "function", "function": {"name": "f", "arguments": '{"x":1}'}},
                {"id": "b", "type": "function", "function": {"name": "g", "arguments": "{bad"}},
            ],
        }
    )
    blocks = from_openai_message(message)
    assert [(b.type, b.text) for b in blocks[:1]] == [("reasoning", "думаю")]
    assert blocks[1].input == {"x": 1}
    # broken JSON never runs a tool with guessed input: the toolbox rejects the unknown argument
    assert blocks[2].input == {"_invalid_json": "{bad"}


# client


async def test_create_maps_tool_calls_usage_and_effort() -> None:
    reply = completion(
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "a", "type": "function", "function": {"name": "f", "arguments": "{}"}}
            ],
        },
        "tool_calls",
    )
    llm, completions = fake_llm([reply], reasoning_effort="low")
    user = [{"role": "user", "content": "x"}]
    response = await llm.create(system="S", tools=[TOOL], messages=user)
    assert response.stop_reason == "tool_use"
    assert response.usage == {"input": 40, "output": 20, "cache_read": 60}
    request = completions.requests[0]
    assert request["model"] == "moonshotai/Kimi-K3.1-Pro"
    assert request["extra_body"] == {"reasoning_effort": "low"}
    assert request["tools"][0]["function"]["name"] == "list_students"


@pytest.mark.parametrize(
    ("finish", "stop"),
    [("stop", "end_turn"), ("length", "max_tokens"), ("content_filter", "refusal")],
)
async def test_finish_reasons(finish: str, stop: str) -> None:
    llm, _ = fake_llm([completion({"role": "assistant", "content": "ok"}, finish)])
    response = await llm.create(system="S", tools=[], messages=[{"role": "user", "content": "x"}])
    assert response.stop_reason == stop


async def test_unreachable_api_is_unavailable_not_a_crash() -> None:
    llm = OpenAICompatLLM(
        api_key="test", model="m", base_url="http://127.0.0.1:9/v1", timeout=2, max_retries=0
    )
    with pytest.raises(LLMUnavailableError, match="unreachable"):
        await llm.create(system="S", tools=[], messages=[{"role": "user", "content": "x"}])


async def test_agent_loop_runs_on_openai_format() -> None:
    first = completion(
        {
            "role": "assistant",
            "content": None,
            "reasoning_content": "сначала список",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "list_students", "arguments": "{}"},
                }
            ],
        },
        "tool_calls",
    )
    second = completion({"role": "assistant", "content": "Долгов нет."}, "stop")
    llm, completions = fake_llm([first, second])

    class Toolbox:
        def definitions(self) -> list[dict[str, Any]]:
            return [TOOL]

        async def execute(self, name: str, arguments: dict[str, Any]) -> tuple[str, bool]:
            return json.dumps({"students": []}), False

    result = await run_agent(
        Event("billing_scan"),
        llm=llm,
        toolbox=Toolbox(),  # type: ignore[arg-type]
        system="S",
        now=datetime(2026, 12, 7, 10, 0),
        timezone="Europe/Moscow",
    )
    assert result.stop == "end_turn"
    assert result.summary == "Долгов нет."
    sent = completions.requests[1]["messages"]
    assert sent[2]["tool_calls"][0]["id"] == "call_1"
    assert sent[2]["reasoning_content"] == "сначала список"
    assert sent[3] == {"role": "tool", "tool_call_id": "call_1", "content": '{"students": []}'}


# fallback


class Flaky:
    def __init__(self, fail: bool) -> None:
        self.fail = fail
        self.calls = 0

    async def create(self, **_: Any) -> LLMResponse:
        self.calls += 1
        if self.fail:
            raise LLMUnavailableError("down")
        return LLMResponse([text("ok")], "end_turn")


async def test_fallback_switches_and_cools_down() -> None:
    now = [0.0]
    primary, backup = Flaky(fail=True), Flaky(fail=False)
    chain = FallbackLLM([("kimi", primary), ("glm", backup)], cooldown=60, clock=lambda: now[0])
    args: dict[str, Any] = {"system": "S", "tools": [], "messages": []}

    first = await chain.create(**args)
    assert first.model == "glm"
    assert (primary.calls, backup.calls) == (1, 1)

    await chain.create(**args)  # primary is cooling down: backup goes first
    assert (primary.calls, backup.calls) == (1, 2)

    now[0] = 61
    primary.fail = False
    third = await chain.create(**args)
    assert third.model == "kimi"
    assert primary.calls == 2


async def test_fallback_reports_all_failures() -> None:
    chain = FallbackLLM([("a", Flaky(fail=True)), ("b", Flaky(fail=True))])
    with pytest.raises(LLMUnavailableError, match="all models failed"):
        await chain.create(system="S", tools=[], messages=[])


# provider selection


@pytest.fixture(autouse=True)
def _no_real_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("NEBIUS_API_KEY", "LLM_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)


def settings(**values: Any) -> Settings:
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


def test_nebius_is_default_with_kimi_then_glm() -> None:
    assert build_llm(settings()) is None  # no key, no model
    llm = build_llm(settings(nebius_api_key="secret-value"))
    assert isinstance(llm, FallbackLLM)
    assert [name for name, _ in llm.chain] == ["moonshotai/Kimi-K3.1-Pro", "zai-org/GLM-5.4"]
    client = llm.chain[0][1]
    assert isinstance(client, OpenAICompatLLM)
    assert str(client.client.base_url).rstrip("/") == NEBIUS_BASE_URL
    text_ = describe(settings(nebius_api_key="secret-value"))
    assert "secret-value" not in text_
    assert text_ == "nebius: moonshotai/Kimi-K3.1-Pro → zai-org/GLM-5.4"


def test_fallback_can_be_turned_off_or_replaced() -> None:
    single = build_llm(settings(nebius_api_key="k", llm_fallback_models="none"))
    assert isinstance(single, OpenAICompatLLM)
    custom = build_llm(settings(nebius_api_key="k", llm_fallback_models="a/b, c/d"))
    assert isinstance(custom, FallbackLLM)
    assert [n for n, _ in custom.chain] == ["moonshotai/Kimi-K3.1-Pro", "a/b", "c/d"]


def test_bad_provider_settings_fail_loudly() -> None:
    with pytest.raises(ValueError, match="LLM_PROVIDER"):
        build_llm(settings(llm_provider="gigachat"))
    with pytest.raises(ValueError, match="LLM_BASE_URL"):
        build_llm(settings(llm_provider="openai_compat", llm_api_key="k"))


def test_anthropic_still_available() -> None:
    assert build_llm(settings(llm_provider="anthropic")) is None
    llm = build_llm(settings(llm_provider="anthropic", anthropic_api_key="k"))
    assert type(llm).__name__ == "AnthropicLLM"
