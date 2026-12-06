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
    created_at TEXT NOT NULL,
    student_id TEXT,
    payment_id TEXT,
    receipt_status TEXT,
    closed_at TEXT,
    alerted TEXT
);
CREATE TABLE IF NOT EXISTS paid_lessons (
    lesson_id TEXT PRIMARY KEY,
    quote_id TEXT NOT NULL REFERENCES quotes(id),
    paid_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recipient_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    sent_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS followups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    student_id TEXT NOT NULL,
    due_at TEXT NOT NULL,
    reason TEXT NOT NULL,
    done INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS reminder_checks (
    student_id TEXT PRIMARY KEY,
    checked_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS payment_methods (
    student_id TEXT PRIMARY KEY,
    payment_method_id TEXT NOT NULL,
    saved_at TEXT NOT NULL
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
    student_id: str | None = None
    payment_id: str | None = None
    receipt_status: str | None = None
    closed_at: str | None = None
    alerted: str | None = None


_OP_COLS = (
    "quote_id, tool, operation_id, status, url, student_id, payment_id, receipt_status,"
    " closed_at, alerted"
)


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
        self,
        quote_id: str,
        tool: str,
        operation_id: str,
        status: str | None,
        url: str | None,
        *,
        student_id: str | None = None,
    ) -> Operation:
        try:
            self._db.execute(
                "INSERT INTO operations"
                " (quote_id, tool, operation_id, status, url, created_at, student_id)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (quote_id, tool, operation_id, status, url, _now(), student_id),
            )
        except sqlite3.IntegrityError as exc:
            raise DuplicateOperationError(f"quote {quote_id} already has an operation") from exc
        return Operation(quote_id, tool, operation_id, status, url, student_id)

    def operation_for(self, quote_id: str) -> Operation | None:
        row = self._db.execute(
            f"SELECT {_OP_COLS} FROM operations WHERE quote_id = ?", (quote_id,)
        ).fetchone()
        return Operation(*row) if row else None

    def operation_by_id(self, operation_id: str) -> Operation | None:
        row = self._db.execute(
            f"SELECT {_OP_COLS} FROM operations WHERE operation_id = ? OR payment_id = ?",
            (operation_id, operation_id),
        ).fetchone()
        return Operation(*row) if row else None

    def open_invoices(self, student_id: str | None = None) -> list[Operation]:
        sql = (
            f"SELECT {_OP_COLS} FROM operations WHERE tool = 'create_invoice' AND closed_at IS NULL"
        )
        args: tuple[str, ...] = ()
        if student_id:
            sql += " AND student_id = ?"
            args = (student_id,)
        return [Operation(*r) for r in self._db.execute(sql + " ORDER BY created_at", args)]

    def operations(
        self, tool: str, *, student_id: str | None = None, open_only: bool = False
    ) -> list[Operation]:
        sql = f"SELECT {_OP_COLS} FROM operations WHERE tool = ?"
        args: list[str] = [tool]
        if student_id:
            sql += " AND student_id = ?"
            args.append(student_id)
        if open_only:
            sql += " AND closed_at IS NULL"
        return [Operation(*r) for r in self._db.execute(sql + " ORDER BY created_at", args)]

    def all_operations(self) -> list[tuple[Operation, str]]:
        """Every operation of ours, oldest first, with its creation time (UTC ISO)."""
        rows = self._db.execute(
            f"SELECT {_OP_COLS}, created_at FROM operations ORDER BY created_at"
        )
        return [(Operation(*tuple(r)[:-1]), str(r["created_at"])) for r in rows]

    def paid_invoices(self, student_id: str) -> list[Operation]:
        """Our invoices and payments for this student that were paid: what a refund goes back to."""
        ops = [
            *self.operations("create_invoice", student_id=student_id),
            *self.operations("create_payment", student_id=student_id),
        ]
        return [op for op in ops if op.status == "succeeded" and op.payment_id]

    # saved cards for autopay (YooKassa payment_method_id, never card data)
    def save_payment_method(self, student_id: str, payment_method_id: str) -> None:
        self._db.execute(
            "INSERT INTO payment_methods (student_id, payment_method_id, saved_at)"
            " VALUES (?, ?, ?) ON CONFLICT(student_id) DO UPDATE SET"
            " payment_method_id = excluded.payment_method_id, saved_at = excluded.saved_at",
            (student_id, payment_method_id, _now()),
        )

    def payment_method_for(self, student_id: str) -> str | None:
        row = self._db.execute(
            "SELECT payment_method_id FROM payment_methods WHERE student_id = ?", (student_id,)
        ).fetchone()
        return str(row["payment_method_id"]) if row else None

    def refunded_lesson_ids(self, student_id: str) -> set[str]:
        out: set[str] = set()
        for op in self.operations("create_refund", student_id=student_id):
            quote = self.get_quote(op.quote_id)
            if quote and op.status != "canceled":
                out.update(quote.lesson_ids)
        return out

    def update_operation(self, quote_id: str, **fields: str | None) -> None:
        allowed = {"status", "payment_id", "receipt_status", "closed_at", "alerted", "url"}
        if not fields or set(fields) - allowed:
            raise ValueError(f"bad operation fields: {sorted(fields)}")
        cols = ", ".join(f"{k} = ?" for k in fields)
        self._db.execute(
            f"UPDATE operations SET {cols} WHERE quote_id = ?", (*fields.values(), quote_id)
        )

    def close_operation(self, quote_id: str) -> None:
        self.update_operation(quote_id, closed_at=_now())

    # lessons paid through us (the seed itself stays read-only)
    def mark_lessons_paid(self, quote_id: str, lesson_ids: tuple[str, ...]) -> None:
        self._db.executemany(
            "INSERT OR IGNORE INTO paid_lessons (lesson_id, quote_id, paid_at) VALUES (?, ?, ?)",
            [(lid, quote_id, _now()) for lid in lesson_ids],
        )

    def paid_lesson_ids(self) -> set[str]:
        return {r[0] for r in self._db.execute("SELECT lesson_id FROM paid_lessons")}

    def invoiced_lesson_ids(self) -> set[str]:
        """Lessons on an open invoice: they must not be charged again."""
        out: set[str] = set()
        for op in self.open_invoices():
            quote = self.get_quote(op.quote_id)
            if quote:
                out.update(quote.lesson_ids)
        return out

    # outgoing messages (rate limits)
    def log_message(
        self, recipient_id: str, kind: str, text: str, *, at: datetime | None = None
    ) -> None:
        sent_at = (at or datetime.now(UTC)).astimezone(UTC).isoformat()
        self._db.execute(
            "INSERT INTO outbox (recipient_id, kind, text, sent_at) VALUES (?, ?, ?, ?)",
            (recipient_id, kind, text, sent_at),
        )

    def messages_since(self, recipient_id: str, kind: str, since: datetime) -> int:
        row = self._db.execute(
            "SELECT COUNT(*) FROM outbox WHERE recipient_id = ? AND kind = ? AND sent_at >= ?",
            (recipient_id, kind, since.astimezone(UTC).isoformat()),
        ).fetchone()
        return int(row[0])

    # reminder sweep: when the agent last looked at a student's unpaid invoice
    def reminder_checked_at(self, student_id: str) -> datetime | None:
        row = self._db.execute(
            "SELECT checked_at FROM reminder_checks WHERE student_id = ?", (student_id,)
        ).fetchone()
        return datetime.fromisoformat(row[0]) if row else None

    def mark_reminder_check(self, student_id: str, at: datetime) -> None:
        self._db.execute(
            "INSERT INTO reminder_checks (student_id, checked_at) VALUES (?, ?)"
            " ON CONFLICT(student_id) DO UPDATE SET checked_at = excluded.checked_at",
            (student_id, at.astimezone(UTC).isoformat()),
        )

    def has_open_followup(self, student_id: str) -> bool:
        row = self._db.execute(
            "SELECT 1 FROM followups WHERE student_id = ? AND done = 0 LIMIT 1", (student_id,)
        ).fetchone()
        return row is not None

    # follow-ups
    def add_followup(self, student_id: str, due_at: datetime, reason: str) -> int:
        cur = self._db.execute(
            "INSERT INTO followups (student_id, due_at, reason) VALUES (?, ?, ?)",
            (student_id, due_at.astimezone(UTC).isoformat(), reason),
        )
        return int(cur.lastrowid or 0)

    def due_followups(self, now: datetime) -> list[tuple[int, str, str, str]]:
        return [
            (int(r[0]), r[1], r[2], r[3])
            for r in self._db.execute(
                "SELECT id, student_id, due_at, reason FROM followups"
                " WHERE done = 0 AND due_at <= ? ORDER BY due_at",
                (now.astimezone(UTC).isoformat(),),
            )
        ]

    def advance_followups(self, now: datetime) -> int:
        """Makes every open follow-up due now (demo: no waiting for the scheduled time)."""
        cur = self._db.execute(
            "UPDATE followups SET due_at = ? WHERE done = 0 AND due_at > ?",
            (now.astimezone(UTC).isoformat(),) * 2,
        )
        return cur.rowcount

    def claim_followups(self, ids: list[int]) -> list[int]:
        """Marks follow-ups done before their run, so a crash never runs one twice.
        Returns the IDs this call claimed (one already claimed elsewhere is skipped)."""
        claimed = []
        for fid in ids:
            cur = self._db.execute(
                "UPDATE followups SET done = 1 WHERE id = ? AND done = 0", (fid,)
            )
            if cur.rowcount:
                claimed.append(fid)
        return claimed

    def reopen_followups(self, ids: list[int]) -> None:
        """Puts claimed follow-ups back, for when no model could run them."""
        for fid in ids:
            self._db.execute("UPDATE followups SET done = 0 WHERE id = ?", (fid,))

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
