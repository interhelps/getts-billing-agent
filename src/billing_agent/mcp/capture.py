"""Record real MCP responses into tests/fixtures/ (secrets and contact data masked).

Run: ``uv run python -m billing_agent.mcp.capture [--limit N]``
"""

from __future__ import annotations

import argparse
import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from billing_agent.config import REPO_ROOT, get_settings
from billing_agent.mcp.client import ToolCallResult, client_from_tenant, redact
from billing_agent.tenants import load_tenant

FIXTURES = REPO_ROOT / "tests" / "fixtures"
NOTES = REPO_ROOT / "docs" / "mcp-notes.md"
SCHEMA_TOOLS = ("create_invoice", "create_refund", "create_payment")
START, END = "<!-- schemas:start -->", "<!-- schemas:end -->"


def render_schemas(tools: list[dict[str, Any]], captured_at: str) -> str:
    """Markdown block with the exact input schemas from tools/list."""
    by_name = {t["name"]: t for t in tools}
    lines = [
        START,
        "",
        f"Источник: `tools/list` хакатонного сервера, снято {captured_at}. "
        "Блок пишет `python -m billing_agent.mcp.capture`; руками не править.",
        "",
    ]
    for name in SCHEMA_TOOLS:
        lines.append(f"### `{name}`")
        lines.append("")
        tool = by_name.get(name)
        if tool is None:
            lines += ["Нет в `tools/list`.", ""]
            continue
        if tool.get("description"):
            lines += [tool["description"].strip(), ""]
        schema = json.dumps(tool.get("inputSchema", {}), ensure_ascii=False, indent=2)
        lines += ["```json", schema, "```", ""]
    lines.append(END)
    return "\n".join(lines)


def write_schemas_to_notes(block: str, path: Path = NOTES) -> None:
    text = path.read_text("utf-8")
    if START in text and END in text:
        head, rest = text.split(START, 1)
        _, tail = rest.split(END, 1)
        text = head + block + tail
    else:
        text = text.rstrip() + "\n\n## Точные схемы инструментов\n\n" + block + "\n"
    path.write_text(text, "utf-8")
    print(f"updated {path.name}")


def _dump(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n", "utf-8")
    print(f"wrote {path.relative_to(REPO_ROOT)}")


def _result_payload(result: ToolCallResult, arguments: dict[str, Any]) -> dict[str, Any]:
    return {
        "tool": result.tool,
        "arguments": arguments,
        "is_error": result.is_error,
        "data": redact(result.data),
    }


async def capture(limit: int, write_notes: bool = True) -> None:
    settings = get_settings()
    tenant = load_tenant(settings=settings)
    captured_at = datetime.now(UTC).isoformat(timespec="seconds")
    async with client_from_tenant(tenant, settings) as mcp:
        tools = await mcp.list_tools()
        tool_dicts = [t.model_dump(mode="json", by_alias=True, exclude_none=True) for t in tools]
        _dump(
            FIXTURES / "tools_list.json",
            {
                "captured_at": captured_at,
                "server": mcp.server_name,
                "protocol_version": mcp.protocol_version,
                "tools": tool_dicts,
            },
        )
        calls: list[tuple[str, str, dict[str, Any]]] = [
            ("get_payments", "get_payments.json", {"limit": limit}),
            ("get_refunds", "get_refunds.json", {"limit": limit}),
            ("get_receipts", "get_receipts.json", {"limit": limit}),
        ]
        names = {t.name for t in tools}
        for tool, filename, args in calls:
            if tool not in names:
                print(f"skip {tool}: not in tools/list")
                continue
            result = await mcp.call_tool(tool, args)
            _dump(
                FIXTURES / filename, {"captured_at": captured_at, **_result_payload(result, args)}
            )
        if write_notes:
            write_schemas_to_notes(render_schemas(tool_dicts, captured_at))
        _dump(
            FIXTURES / "call_journal.json",
            [{**e.__dict__, "at": e.at.isoformat(timespec="seconds")} for e in mcp.journal.entries],
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--no-notes", action="store_true", help="do not update docs/mcp-notes.md")
    args = parser.parse_args()
    asyncio.run(capture(args.limit, write_notes=not args.no_notes))


if __name__ == "__main__":
    main()
