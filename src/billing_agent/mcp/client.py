"""Client for the YooKassa hackathon MCP server (Streamable HTTP).

- One session per ``async with`` block; the bearer token goes only into the HTTP header.
- Read tools (``get_*``) are retried on transport errors; write tools (``create_*``) never are,
  because ``create_payment`` is not idempotent. After a failed write the caller must look up the
  operation by its tag before it decides to try again.
- Every call is written to an in-memory journal without personal data or secrets.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from types import TracebackType
from typing import Any, Literal, Self

import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import CallToolResult, TextContent, Tool

log = logging.getLogger(__name__)

READ_PREFIX = "get_"
REDACTED = "***"
_SECRET_KEYS = re.compile(r"(token|authorization|secret|password|api[_-]?key)", re.I)
_PII_KEYS = {"email", "phone", "full_name", "first_name", "last_name", "inn", "name"}
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_PHONE = re.compile(r"(?<!\d)\+?7\d{10}(?!\d)")


def is_read_tool(name: str) -> bool:
    return name.startswith(READ_PREFIX)


def redact(value: Any) -> Any:
    """Return a copy of ``value`` with secrets and contact data masked (for logs and fixtures)."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if _SECRET_KEYS.search(str(k)) or str(k).lower() in _PII_KEYS:
                out[k] = REDACTED if v not in (None, "") else v
            else:
                out[k] = redact(v)
        return out
    if isinstance(value, list):
        return [redact(v) for v in value]
    if isinstance(value, str):
        return _PHONE.sub(REDACTED, _EMAIL.sub(REDACTED, value))
    return value


class McpError(RuntimeError):
    """The MCP server or transport failed. ``retryable`` is False for every write tool."""

    def __init__(self, tool: str, message: str, *, retryable: bool) -> None:
        super().__init__(f"{tool}: {message}")
        self.tool = tool
        self.retryable = retryable


@dataclass(frozen=True)
class ToolCallResult:
    tool: str
    is_error: bool
    data: Any
    """Parsed payload: ``structuredContent`` if present, else JSON parsed from the text blocks,
    else the raw text."""
    text: str
    duration_ms: int


@dataclass(frozen=True)
class CallLogEntry:
    at: datetime
    tool: str
    arguments: dict[str, Any]
    status: Literal["ok", "tool_error", "transport_error"]
    duration_ms: int
    attempt: int
    error: str | None = None
    count: int = 1
    """How many identical successful reads this entry stands for (polling is collapsed)."""
    first_at: datetime | None = None
    """Time of the first collapsed call; None when ``count`` is 1."""


@dataclass
class CallJournal:
    entries: list[CallLogEntry] = field(default_factory=list)
    listeners: list[Callable[[CallLogEntry], None]] = field(default_factory=list)

    max_entries: int = 500
    collapse_window: int = 20
    """A successful ``get_*`` call that repeats one of the last ``collapse_window`` entries
    (same tool and arguments, also successful) updates that entry instead of adding a line,
    so payment polling does not push writes out of the journal."""

    def _repeat_index(self, entry: CallLogEntry) -> int | None:
        if entry.status != "ok" or not entry.tool.startswith("get_"):
            return None
        start = max(0, len(self.entries) - self.collapse_window)
        for i in range(len(self.entries) - 1, start - 1, -1):
            old = self.entries[i]
            if old.status == "ok" and old.tool == entry.tool and old.arguments == entry.arguments:
                return i
        return None

    def add(self, entry: CallLogEntry) -> None:
        i = self._repeat_index(entry)
        if i is None:
            self.entries.append(entry)
        else:
            old = self.entries.pop(i)
            self.entries.append(
                replace(entry, count=old.count + 1, first_at=old.first_at or old.at)
            )
        if len(self.entries) > self.max_entries:
            del self.entries[: len(self.entries) - self.max_entries]
        log.info(
            "mcp call tool=%s status=%s ms=%d attempt=%d",
            entry.tool,
            entry.status,
            entry.duration_ms,
            entry.attempt,
        )
        for listener in self.listeners:
            listener(entry)


def parse_result(tool: str, result: CallToolResult, duration_ms: int) -> ToolCallResult:
    texts = [block.text for block in result.content if isinstance(block, TextContent)]
    text = "\n".join(texts)
    data: Any = result.structured_content
    if data is None and text:
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            data = text
    return ToolCallResult(
        tool=tool, is_error=bool(result.is_error), data=data, text=text, duration_ms=duration_ms
    )


class YooKassaMCP:
    """Async context manager around one MCP session.

    >>> async with YooKassaMCP(url, token) as mcp:
    ...     tools = await mcp.list_tools()
    ...     page = await mcp.call_tool("get_payments", {"limit": 10})
    """

    def __init__(
        self,
        url: str,
        token: str,
        *,
        timeout_seconds: float = 30.0,
        read_timeout_seconds: float = 120.0,
        read_retries: int = 2,
        retry_backoff_seconds: float = 0.5,
        journal: CallJournal | None = None,
    ) -> None:
        if not token:
            raise ValueError("MCP token is empty; set it in the environment")
        self._url = url
        self._token = token
        self._timeout = timeout_seconds
        self._read_timeout = read_timeout_seconds
        self._read_retries = read_retries
        self._backoff = retry_backoff_seconds
        self.journal = journal or CallJournal()
        self._stack: AsyncExitStack | None = None
        self._session: ClientSession | None = None
        self.server_name: str | None = None
        self.protocol_version: str | None = None

    def __repr__(self) -> str:  # never show the token
        return f"YooKassaMCP(url={self._url!r})"

    async def __aenter__(self) -> Self:
        stack = AsyncExitStack()
        try:
            http = await stack.enter_async_context(
                httpx2.AsyncClient(
                    headers={"Authorization": f"Bearer {self._token}"},
                    timeout=httpx2.Timeout(self._timeout, read=self._read_timeout),
                )
            )
            read, write = await stack.enter_async_context(
                streamable_http_client(self._url, http_client=http)
            )
            session = await stack.enter_async_context(ClientSession(read, write))
            init = await session.initialize()
        except BaseException:
            await stack.aclose()
            raise
        self._stack = stack
        self._session = session
        self.server_name = init.server_info.name if init.server_info else None
        self.protocol_version = str(init.protocol_version)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self._stack is not None:
            await self._stack.aclose()
        self._stack = None
        self._session = None

    @property
    def session(self) -> ClientSession:
        if self._session is None:
            raise RuntimeError("YooKassaMCP is not open; use 'async with'")
        return self._session

    async def list_tools(self) -> list[Tool]:
        tools: list[Tool] = []
        cursor: str | None = None
        while True:
            params = {"cursor": cursor} if cursor else None
            page = await self.session.list_tools(params=params)  # type: ignore[arg-type]
            tools.extend(page.tools)
            cursor = page.next_cursor
            if not cursor:
                return tools

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> ToolCallResult:
        args = arguments or {}
        attempts = 1 + (self._read_retries if is_read_tool(name) else 0)
        last_error: Exception | None = None
        for attempt in range(1, attempts + 1):
            started = time.monotonic()
            try:
                raw = await self.session.call_tool(name, args)
            except Exception as exc:  # transport or protocol failure
                ms = int((time.monotonic() - started) * 1000)
                last_error = exc
                self.journal.add(
                    CallLogEntry(
                        at=datetime.now(UTC),
                        tool=name,
                        arguments=redact(args),
                        status="transport_error",
                        duration_ms=ms,
                        attempt=attempt,
                        error=type(exc).__name__,
                    )
                )
                if attempt < attempts:
                    await asyncio.sleep(self._backoff * attempt)
                    continue
                raise McpError(name, f"{type(exc).__name__}: {exc}", retryable=False) from exc
            ms = int((time.monotonic() - started) * 1000)
            if not isinstance(raw, CallToolResult):
                raise McpError(
                    name, f"unexpected result type {type(raw).__name__}", retryable=False
                )
            result = parse_result(name, raw, ms)
            self.journal.add(
                CallLogEntry(
                    at=datetime.now(UTC),
                    tool=name,
                    arguments=redact(args),
                    status="tool_error" if result.is_error else "ok",
                    duration_ms=ms,
                    attempt=attempt,
                    error=redact(result.text)[:300] if result.is_error else None,
                )
            )
            return result
        raise McpError(name, f"failed: {last_error}", retryable=False)  # pragma: no cover


def client_from_tenant(
    tenant: Any, settings: Any, journal: CallJournal | None = None
) -> YooKassaMCP:
    """Build a client from the school profile and settings. The token comes from the env variable
    named in the profile, or from ``YOOKASSA_MCP_TOKEN`` in settings (.env)."""
    token = tenant.mcp_token()
    if not token and settings.yookassa_mcp_token is not None:
        token = settings.yookassa_mcp_token.get_secret_value()
    if not token:
        raise McpError("connect", f"no token: set {tenant.mcp.token_env}", retryable=False)
    return YooKassaMCP(
        settings.mcp_url_override or tenant.mcp.url,
        token,
        timeout_seconds=settings.mcp_timeout_seconds,
        read_timeout_seconds=settings.mcp_read_timeout_seconds,
        read_retries=settings.mcp_read_retries,
        journal=journal,
    )
