"""SQLite store: quotes, operations, approvals. Our own DB is the first source of truth.

Invariant enforced by the schema: one operation per quote (``operations.quote_id`` is unique),
so one quote never produces two YooKassa operations.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from billing_agent.models import Quote

ApprovalStatus = Literal["pending", "approved", "rejected", "executed", "failed"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS quotes (
    id TEXT PRIMARY KEY,
    tag TEXT NOT NULL UNIQUE,
    tenant_id TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS operations (
    quote_id TEXT PRIMARY KEY REFERENCES quotes(id),
    tool TEXT NOT NULL,
    operation_id TEXT NOT NULL,
    status TEXT,
    url TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS approvals (
    id TEXT PRIMARY KEY,
    quote_id TEXT NOT NULL REFERENCES quotes(id),
    tool TEXT NOT NULL,
    extra TEXT NOT NULL,
    status TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    resolved_by TEXT
);
"""


class DuplicateOperationError(RuntimeError):
    pass


@dataclass(frozen=True)
class Operation:
    quote_id: str
    tool: str
    operation_id: str
    status: str | None
    url: str | None


@dataclass(frozen=True)
class Approval:
    id: str
    quote_id: str
    tool: str
    extra: dict[str, Any]
    status: ApprovalStatus
    reason: str


def _now() -> str:
    return datetime.now(UTC).isoformat()


class Store:
    def __init__(self, path: str | Path = ":memory:") -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys = ON")
        self._db.executescript(SCHEMA)

    def close(self) -> None:
        self._db.close()

    # quotes
    def save_quote(self, quote: Quote) -> None:
        self._db.execute(
            "INSERT INTO quotes (id, tag, tenant_id, body, created_at) VALUES (?, ?, ?, ?, ?)",
            (quote.id, quote.tag, quote.tenant_id, quote.model_dump_json(), _now()),
        )

    def get_quote(self, quote_id: str) -> Quote | None:
        row = self._db.execute("SELECT body FROM quotes WHERE id = ?", (quote_id,)).fetchone()
        return Quote.model_validate_json(row["body"]) if row else None

    # operations
    def record_operation(
        self, quote_id: str, tool: str, operation_id: str, status: str | None, url: str | None
    ) -> Operation:
        try:
            self._db.execute(
                "INSERT INTO operations (quote_id, tool, operation_id, status, url, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (quote_id, tool, operation_id, status, url, _now()),
            )
        except sqlite3.IntegrityError as exc:
            raise DuplicateOperationError(f"quote {quote_id} already has an operation") from exc
        return Operation(quote_id, tool, operation_id, status, url)

    def operation_for(self, quote_id: str) -> Operation | None:
        row = self._db.execute(
            "SELECT quote_id, tool, operation_id, status, url FROM operations WHERE quote_id = ?",
            (quote_id,),
        ).fetchone()
        return Operation(*row) if row else None

    def update_operation_status(self, quote_id: str, status: str) -> None:
        self._db.execute("UPDATE operations SET status = ? WHERE quote_id = ?", (status, quote_id))

    # approvals
    def add_approval(
        self, quote_id: str, tool: str, extra: dict[str, Any], reason: str
    ) -> Approval:
        existing = self._db.execute(
            "SELECT id FROM approvals WHERE quote_id = ? AND status = 'pending'", (quote_id,)
        ).fetchone()
        if existing:
            found = self.get_approval(existing["id"])
            assert found is not None
            return found
        approval_id = f"apr_{secrets.token_hex(5)}"
        self._db.execute(
            "INSERT INTO approvals (id, quote_id, tool, extra, status, reason, created_at)"
            " VALUES (?, ?, ?, ?, 'pending', ?, ?)",
            (approval_id, quote_id, tool, json.dumps(extra), reason, _now()),
        )
        return Approval(approval_id, quote_id, tool, extra, "pending", reason)

    def get_approval(self, approval_id: str) -> Approval | None:
        row = self._db.execute(
            "SELECT id, quote_id, tool, extra, status, reason FROM approvals WHERE id = ?",
            (approval_id,),
        ).fetchone()
        if not row:
            return None
        return Approval(
            row["id"],
            row["quote_id"],
            row["tool"],
            json.loads(row["extra"]),
            row["status"],
            row["reason"],
        )

    def claim_approval(self, approval_id: str, status: ApprovalStatus, by: str) -> bool:
        """Move a pending approval to ``status``. False if someone already resolved it
        (a double click on the button must not run the operation twice)."""
        cur = self._db.execute(
            "UPDATE approvals SET status = ?, resolved_at = ?, resolved_by = ?"
            " WHERE id = ? AND status = 'pending'",
            (status, _now(), by, approval_id),
        )
        return cur.rowcount == 1

    def set_approval_status(self, approval_id: str, status: ApprovalStatus) -> None:
        self._db.execute("UPDATE approvals SET status = ? WHERE id = ?", (status, approval_id))
