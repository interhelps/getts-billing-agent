"""Duplicate protection with tags like ``GETTS-A1B2``.

``create_payment`` in MCP is not idempotent, so every write carries a tag in its description.
Our own store is the first source of truth. YooKassa can be searched by tag only for refunds:
``get_payment`` and ``get_payments`` return no ``description`` (checked on 5 December), so a lost
``create_payment`` response can only be matched by amount and time, as a candidate for a person.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

# No 0/O and 1/I: tags are read aloud and typed by people.
ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
TAG_LEN = 4
PAGE_LIMIT = 100
MAX_PAGES = 20

CallTool = Callable[[str, dict[str, Any]], Awaitable[Any]]


def new_tag(prefix: str, *, choice: Callable[[str], str] = secrets.choice) -> str:
    """``GETTS`` → ``GETTS-K7QM``; a sandbox prefix ``DEMO-J7K2`` → ``DEMO-J7K2-K7QM``."""
    if not prefix or not re.fullmatch(r"[A-Z][A-Z0-9]*(-[A-Z0-9]+)*", prefix):
        raise ValueError(f"bad tag prefix: {prefix!r}")
    return f"{prefix}-{''.join(choice(ALPHABET) for _ in range(TAG_LEN))}"


def tag_regex(prefix: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![A-Z0-9-]){re.escape(prefix)}-[{ALPHABET}]{{{TAG_LEN}}}(?![A-Z0-9])")


def find_tag(text: str | None, prefix: str) -> str | None:
    if not text:
        return None
    m = tag_regex(prefix).search(text)
    return m.group(0) if m else None


def has_tag(text: str | None, tag: str) -> bool:
    """Exact tag match: ``GETTS-AB12`` does not match ``GETTS-AB123`` or ``XGETTS-AB12``."""
    if not text:
        return False
    return re.search(rf"(?<![A-Z0-9-]){re.escape(tag)}(?![A-Z0-9])", text) is not None


def _items(data: Any) -> tuple[list[dict[str, Any]], str | None]:
    if not isinstance(data, dict):
        return [], None
    items = [i for i in data.get("items", []) if isinstance(i, dict)]
    cursor = data.get("next_cursor") or data.get("cursor")
    return items, cursor if isinstance(cursor, str) and cursor else None


async def _scan(call: CallTool, tool: str, base: dict[str, Any], tag: str) -> dict[str, Any] | None:
    cursor: str | None = None
    for _ in range(MAX_PAGES):
        args = dict(base, limit=PAGE_LIMIT)
        if cursor:
            args["cursor"] = cursor
        result = await call(tool, args)
        if getattr(result, "is_error", False):
            raise LookupError(f"{tool} failed during the tag search")
        items, cursor = _items(getattr(result, "data", None))
        for item in items:
            if has_tag(item.get("description"), tag) and item.get("status") != "canceled":
                return item
        if not cursor:
            return None
    return None


async def find_payment_candidates(
    call: CallTool, *, amount: str, since: datetime
) -> list[dict[str, Any]]:
    """Payments (not canceled) for exactly ``amount`` created at or after ``since``.

    Payments carry no description, so this is a guess for a person to confirm, never proof."""
    found: list[dict[str, Any]] = []
    cursor: str | None = None
    base = {"created_at_gte": since.strftime("%Y-%m-%dT%H:%M:%S.000Z")}
    for _ in range(MAX_PAGES):
        args = dict(base, limit=PAGE_LIMIT, **({"cursor": cursor} if cursor else {}))
        result = await call("get_payments", args)
        if getattr(result, "is_error", False):
            raise LookupError("get_payments failed during the candidate search")
        items, cursor = _items(getattr(result, "data", None))
        found.extend(
            i
            for i in items
            if i.get("status") != "canceled" and (i.get("amount") or {}).get("value") == amount
        )
        if not cursor:
            break
    return found


async def find_refund_by_tag(call: CallTool, tag: str, *, payment_id: str) -> dict[str, Any] | None:
    return await _scan(call, "get_refunds", {"payment_id": payment_id}, tag)
