"""School data from ``data/seed/*.json``, with dates moved so the seed's day is today.

The seed is written for one fixed day (``generated_for``). ``SeedSchool`` shifts every date by
whole days so "last week" in the seed is last week for whoever opens the demo.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from billing_agent.billing.receipt import Customer
from billing_agent.getts.adapter import (
    Lesson,
    MessageRecord,
    Package,
    PaymentRecord,
    Student,
)

_PLACEHOLDER = {"stu": "{student_name}", "par": "{parent_name}", "tch": "{teacher_name}"}


def _dt(value: str | None, shift: timedelta) -> datetime | None:
    return datetime.fromisoformat(value) + shift if value else None


def _name_patterns(full_name: str) -> list[str]:
    """Full name and the first name with Russian case endings (Полина → Полиной, Полины)."""
    parts = full_name.split()
    out = [re.escape(full_name)]
    for part in parts:
        stem = part[:-1] if len(part) > 4 else part
        out.append(rf"{re.escape(stem)}[а-яё]{{0,3}}")
    return out


class SeedSchool:
    def __init__(
        self,
        path: str | Path,
        *,
        timezone: str = "Europe/Moscow",
        today: date | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        raw: dict[str, Any] = json.loads(Path(path).read_text(encoding="utf-8"))
        self.tz = ZoneInfo(timezone)
        self._clock = clock or (lambda: datetime.now(UTC))
        seed_day = date.fromisoformat(raw["generated_for"])
        target = today or self._clock().astimezone(self.tz).date()
        self.shift = timedelta(days=(target - seed_day).days)
        s = self.shift

        self._names: dict[str, str] = {}
        self._contacts: dict[str, Customer] = {}
        self._consent: dict[str, bool] = {}
        for t in raw["teachers"]:
            self._names[t["id"]] = t["name"]
        for p in raw["parents"]:
            self._names[p["id"]] = p["name"]
            self._contacts[p["id"]] = Customer(email=p.get("email"), phone=p.get("phone"))
            self._consent[p["id"]] = bool((p.get("consent") or {}).get("autopay"))
        self._students: dict[str, Student] = {}
        for st in raw["students"]:
            self._names[st["id"]] = st["name"]
            self._students[st["id"]] = Student(
                id=st["id"],
                parent_id=st["parent_id"],
                teacher_id=st["teacher_id"],
                billing=st["billing"],
                package_code=st.get("package_code"),
                level=st.get("level", ""),
            )
        self._lessons = [
            Lesson(
                id=lesson["id"],
                student_id=lesson["student_id"],
                starts_at=_dt(lesson["starts_at"], s),  # type: ignore[arg-type]
                duration_min=lesson["duration_min"],
                status=lesson["status"],
                cancelled_at=_dt(lesson.get("cancelled_at"), s),
                billing=lesson["billing"],
                package_id=lesson.get("package_id"),
                paid=bool(lesson.get("paid")),
            )
            for lesson in raw["lessons"]
        ]
        self._packages = [
            Package(
                id=p["id"],
                student_id=p["student_id"],
                package_code=p["package_code"],
                lessons_total=p["lessons_total"],
                lessons_used=p["lessons_used"],
                purchased_at=_dt(p["purchased_at"], s),  # type: ignore[arg-type]
                status=p["status"],
            )
            for p in raw["packages"]
        ]
        self._payments = [
            PaymentRecord(
                ref=p["ref"],
                student_id=p["student_id"],
                amount=Decimal(p["amount"]),
                kind=p["kind"],
                lesson_ids=tuple(p.get("lesson_ids") or ()),
                paid_at=_dt(p["paid_at"], s),  # type: ignore[arg-type]
                yookassa_payment_id=p.get("yookassa_payment_id"),
            )
            for p in raw["payments"]
        ]
        self._messages = [
            MessageRecord(
                id=m["id"],
                sender=m["from"],
                recipient=m["to"],
                student_id=m["student_id"],
                at=_dt(m["at"], s),  # type: ignore[arg-type]
                text=m["text"],
            )
            for m in raw["messages"]
        ]
        # Full names first (longest first), then name stems: "Елена Воронцова" must become
        # {parent_name}, not lose its surname to the child's stem "Воронцо…".
        full: list[tuple[re.Pattern[str], str]] = []
        stems: list[tuple[re.Pattern[str], str]] = []
        for pid, name in sorted(self._names.items(), key=lambda kv: -len(kv[1])):
            placeholder = _PLACEHOLDER[pid.split("_")[0]]
            first, *rest = _name_patterns(name)
            full.append((re.compile(rf"\b{first}\b", re.I), placeholder))
            stems.extend((re.compile(rf"\b{pat}\b", re.I), placeholder) for pat in rest)
        self._scrubbers = full + stems

    def now(self) -> datetime:
        return self._clock().astimezone(self.tz)

    def students(self) -> list[Student]:
        return list(self._students.values())

    def student(self, student_id: str) -> Student | None:
        return self._students.get(student_id)

    def lessons(self, student_id: str) -> list[Lesson]:
        return [x for x in self._lessons if x.student_id == student_id]

    def packages(self, student_id: str) -> list[Package]:
        return [x for x in self._packages if x.student_id == student_id]

    def payments(self, student_id: str) -> list[PaymentRecord]:
        return [x for x in self._payments if x.student_id == student_id]

    def messages(self, student_id: str) -> list[MessageRecord]:
        return [x for x in self._messages if x.student_id == student_id]

    def autopay_consent(self, parent_id: str) -> bool:
        return self._consent.get(parent_id, False)

    def customer_for(self, student_id: str) -> Customer:
        student = self._students[student_id]
        return self._contacts[student.parent_id]

    def display_name(self, person_id: str) -> str:
        return self._names.get(person_id, person_id)

    def scrub(self, text: str) -> str:
        for pattern, placeholder in self._scrubbers:
            text = pattern.sub(placeholder, text)
        return text
