from typing import Any
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.methods import AnswerCallbackQuery, SendMessage
from aiogram.types import Update
from fastapi.testclient import TestClient
from pydantic import SecretStr

from billing_agent.bot import texts
from billing_agent.bot.app import WEBHOOK_PATH, build_dispatcher
from billing_agent.bot.handlers import CB_JURY, RoleStore, default_role
from billing_agent.config import Settings
from billing_agent.main import create_app, telegram_secret_token
from billing_agent.tenants import load_tenant

TOKEN = "123456:TEST-token-not-real"
SECRET = "s" * 64
CHAT = 42


def settings(**kw: Any) -> Settings:
    base: dict[str, Any] = {
        "telegram_bot_token": SecretStr(TOKEN),
        "telegram_webhook_secret": SecretStr(SECRET),
        "teacher_chat_id": "1001",
        "owner_chat_id": "1002",
    }
    base.update(kw)
    return Settings(_env_file=None, **base)


def message_update(text: str, chat_id: int = CHAT, update_id: int = 1) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "date": 1764950000,
            "chat": {"id": chat_id, "type": "private"},
            "from": {"id": chat_id, "is_bot": False, "first_name": "T"},
            "text": text,
            **(
                {"entities": [{"type": "bot_command", "offset": 0, "length": len(text)}]}
                if text.startswith("/")
                else {}
            ),
        },
    }


def callback_update(data: str, chat_id: int = CHAT) -> dict[str, Any]:
    return {
        "update_id": 99,
        "callback_query": {
            "id": "cb1",
            "chat_instance": "ci",
            "data": data,
            "from": {"id": chat_id, "is_bot": False, "first_name": "T"},
            "message": {
                "message_id": 5,
                "date": 1764950000,
                "chat": {"id": chat_id, "type": "private"},
                "text": "x",
            },
        },
    }


class Recorder:
    """Replaces Bot.__call__ so no request leaves the test."""

    def __init__(self) -> None:
        self.calls: list[Any] = []

    async def __call__(self, method: Any, request_timeout: int | None = None) -> Any:
        self.calls.append(method)
        return True

    def sent_texts(self) -> list[str]:
        return [c.text for c in self.calls if isinstance(c, SendMessage)]


@pytest.fixture
def bot(monkeypatch: pytest.MonkeyPatch) -> tuple[Bot, Recorder]:
    b = Bot(token=TOKEN)
    rec = Recorder()
    monkeypatch.setattr(b, "__call__", rec)
    monkeypatch.setattr(Bot, "__call__", lambda self, m, request_timeout=None: rec(m))
    return b, rec


async def feed(bot: Bot, roles: RoleStore, raw: dict[str, Any], s: Settings | None = None) -> None:
    s = s or settings()
    dp = build_dispatcher(s, load_tenant("getts", settings=s), roles)
    await dp.feed_update(bot, Update.model_validate(raw, context={"bot": bot}))


async def test_start_greets_with_school_name_and_jury_button(bot: tuple[Bot, Recorder]) -> None:
    b, rec = bot
    await feed(b, RoleStore(), message_update("/start"))
    [sent] = [c for c in rec.calls if isinstance(c, SendMessage)]
    assert "GETTS" in sent.text
    buttons = [btn.text for row in sent.reply_markup.inline_keyboard for btn in row]
    assert texts.BTN_TRY_AS_JURY in buttons


async def test_start_sets_teacher_role_for_teacher_chat(bot: tuple[Bot, Recorder]) -> None:
    b, rec = bot
    roles = RoleStore()
    await feed(b, roles, message_update("/start", chat_id=1001))
    assert roles.get(1001) == texts.ROLE_TEACHER
    assert texts.ROLE_TEACHER in rec.sent_texts()[0]


async def test_role_switch(bot: tuple[Bot, Recorder]) -> None:
    b, rec = bot
    roles = RoleStore()
    await feed(b, roles, message_update(texts.ROLE_PARENT))
    assert roles.get(CHAT) == texts.ROLE_PARENT
    assert texts.ROLE_PARENT in rec.sent_texts()[0]


async def test_free_text_gets_a_hint_not_silence(bot: tuple[Bot, Recorder]) -> None:
    b, rec = bot
    await feed(b, RoleStore(), message_update("Hello"))
    assert rec.sent_texts() == [texts.FREE_TEXT]


async def test_jury_button_answers_callback(bot: tuple[Bot, Recorder]) -> None:
    b, rec = bot
    await feed(b, RoleStore(), callback_update(CB_JURY))
    assert any(isinstance(c, AnswerCallbackQuery) for c in rec.calls)
    assert rec.sent_texts() == [texts.NO_AGENT]  # no sandbox manager on this bot


def test_default_role() -> None:
    assert default_role(1, "1", "2") == texts.ROLE_TEACHER
    assert default_role(2, "1", "2") == texts.ROLE_OWNER
    assert default_role(3, "1", "2") is None
    assert default_role(3, None, None) is None


def test_role_store_rejects_unknown_role() -> None:
    with pytest.raises(ValueError):
        RoleStore().set(1, "Бухгалтер")


@pytest.fixture
def client(bot: tuple[Bot, Recorder]) -> tuple[TestClient, AsyncMock]:
    b, _ = bot
    s = settings(public_base_url=None)
    dp = build_dispatcher(s, load_tenant("getts", settings=s))
    dp.feed_update = AsyncMock()  # type: ignore[method-assign]
    return TestClient(create_app(s, bot=b, dp=dp)), dp.feed_update


def test_healthz(client: tuple[TestClient, AsyncMock]) -> None:
    c, _ = client
    assert c.get("/healthz").json() == {"ok": True, "tenant": "getts"}


@pytest.mark.parametrize("header", [None, "wrong", SECRET[:-1], SECRET])
def test_webhook_rejects_bad_secret(
    client: tuple[TestClient, AsyncMock], header: str | None
) -> None:
    c, feed_update = client
    headers = {"X-Telegram-Bot-Api-Secret-Token": header} if header else {}
    r = c.post(WEBHOOK_PATH, json=message_update("/start"), headers=headers)
    assert r.status_code == 403
    feed_update.assert_not_awaited()


def test_webhook_accepts_good_secret(client: tuple[TestClient, AsyncMock]) -> None:
    c, feed_update = client
    r = c.post(
        WEBHOOK_PATH,
        json=message_update("/start"),
        headers={"X-Telegram-Bot-Api-Secret-Token": telegram_secret_token(SECRET)},
    )
    assert r.status_code == 200
    feed_update.assert_awaited_once()


async def test_scan_is_for_the_teacher_only(bot: tuple[Bot, Recorder]) -> None:
    b, rec = bot
    await feed(b, RoleStore(), message_update("/scan"))
    assert rec.sent_texts() == [texts.SCAN_TEACHER_ONLY]


async def test_scan_without_agent_says_so(bot: tuple[Bot, Recorder]) -> None:
    b, rec = bot
    await feed(b, RoleStore(), message_update("/scan", chat_id=1001))
    assert rec.sent_texts() == [texts.NO_AGENT]


def test_render_external_url_is_the_public_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RENDER_EXTERNAL_URL", "https://getts.onrender.com")
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    assert s.public_base_url == "https://getts.onrender.com"
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://stand.example")
    assert Settings(_env_file=None).public_base_url == "https://stand.example"  # type: ignore[call-arg]
    assert telegram_secret_token("a+b/c=").isalnum()
