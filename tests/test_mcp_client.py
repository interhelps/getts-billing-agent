from dataclasses import dataclass, field
from typing import Any

import pytest
from mcp.types import CallToolResult, TextContent

from billing_agent.mcp.client import McpError, YooKassaMCP, is_read_tool, redact


@dataclass
class FakeSession:
    """Stands in for mcp.ClientSession.call_tool: fails `failures` times, then answers."""

    failures: int = 0
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    result: CallToolResult = field(
        default_factory=lambda: CallToolResult(
            content=[TextContent(type="text", text='{"items": [], "type": "list"}')]
        )
    )

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> CallToolResult:
        self.calls.append((name, arguments))
        if len(self.calls) <= self.failures:
            raise ConnectionError("boom")
        return self.result


def make_client(session: FakeSession) -> YooKassaMCP:
    client = YooKassaMCP("https://example.invalid/mcp", "secret-token", retry_backoff_seconds=0)
    client._session = session  # type: ignore[assignment]
    return client


def test_repr_hides_token() -> None:
    assert "secret-token" not in repr(make_client(FakeSession()))


def test_empty_token_rejected() -> None:
    with pytest.raises(ValueError):
        YooKassaMCP("https://example.invalid/mcp", "")


def test_read_tool_detection() -> None:
    assert is_read_tool("get_payments_list")
    assert not is_read_tool("create_payment")


async def test_read_tool_is_retried_and_parsed() -> None:
    session = FakeSession(failures=2)
    client = make_client(session)
    result = await client.call_tool("get_payments_list", {"limit": 5})
    assert len(session.calls) == 3
    assert result.data == {"items": [], "type": "list"}
    statuses = [e.status for e in client.journal.entries]
    assert statuses == ["transport_error", "transport_error", "ok"]


async def test_write_tool_is_never_retried() -> None:
    session = FakeSession(failures=1)
    client = make_client(session)
    with pytest.raises(McpError) as exc:
        await client.call_tool("create_payment", {"amount": {"value": "1.00", "currency": "RUB"}})
    assert len(session.calls) == 1
    assert exc.value.retryable is False


async def test_tool_error_is_returned_not_raised() -> None:
    session = FakeSession(
        result=CallToolResult(content=[TextContent(type="text", text="bad receipt")], is_error=True)
    )
    client = make_client(session)
    result = await client.call_tool("create_invoice", {})
    assert result.is_error
    assert result.data == "bad receipt"
    assert client.journal.entries[-1].status == "tool_error"


async def test_journal_has_no_contact_data() -> None:
    session = FakeSession()
    client = make_client(session)
    await client.call_tool(
        "create_invoice",
        {
            "receipt": {"customer": {"email": "a@b.ru", "phone": "79001234567"}},
            "note": "79001234567",
        },
    )
    logged = str(client.journal.entries[-1].arguments)
    assert "a@b.ru" not in logged
    assert "79001234567" not in logged


def test_redact_masks_secrets_and_pii_but_keeps_money() -> None:
    data = {
        "Authorization": "Bearer x",
        "amount": {"value": "1500.00", "currency": "RUB"},
        "description": "GETTS-A1B2 оплата, контакт parent@example.ru",
        "customer": {"phone": "79000000000"},
    }
    out = redact(data)
    assert out["Authorization"] == "***"
    assert out["amount"] == {"value": "1500.00", "currency": "RUB"}
    assert out["description"] == "GETTS-A1B2 оплата, контакт ***"
    assert out["customer"]["phone"] == "***"


def test_render_schemas_replaces_marked_block(tmp_path) -> None:  # type: ignore[no-untyped-def]
    from billing_agent.mcp.capture import END, START, render_schemas, write_schemas_to_notes

    notes = tmp_path / "notes.md"
    notes.write_text(f"intro\n{START}\nold\n{END}\nouter\n", "utf-8")
    tools = [
        {
            "name": "create_refund",
            "description": "Refund",
            "inputSchema": {"type": "object", "required": ["payment_id"]},
        }
    ]
    write_schemas_to_notes(render_schemas(tools, "2026-12-05T16:00:00+00:00"), notes)
    text = notes.read_text("utf-8")
    assert "old" not in text
    assert text.startswith("intro\n") and text.endswith("outer\n")
    assert '"payment_id"' in text
    assert "### `create_invoice`" in text and "Нет в `tools/list`." in text
