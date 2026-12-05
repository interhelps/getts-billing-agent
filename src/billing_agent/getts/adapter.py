"""Interface to the school's data. The seed file implements it now; the GETTS API later.

The model never receives names or contacts from here: ``scrub`` replaces names in free text
with placeholders, and only ``display_name`` / ``customer_for`` (used by code) see real values.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Literal, Protocol

from billing_agent.billing.receipt import Customer

LessonStatus = Literal["done", "scheduled", "cancelled_by_student", "cancelled_by_teacher"]


@dataclass(frozen=True)
class Student:
    id: str
    parent_id: str
    teacher_id: str
    billing: Literal["per_lesson", "package"]
    package_code: str | None
    level: str


@dataclass(frozen=True)
class Lesson:
    id: str
    student_id: str
    starts_at: datetime
    duration_min: int
    status: LessonStatus
    cancelled_at: datetime | None
    billing: Literal["per_lesson", "package"]
    package_id: str | None
    paid: bool


@dataclass(frozen=True)
class Package:
    id: str
    student_id: str
    package_code: str
    lessons_total: int
    lessons_used: int
    purchased_at: datetime
    status: str

    @property
    def lessons_left(self) -> int:
        return self.lessons_total - self.lessons_used


@dataclass(frozen=True)
class PaymentRecord:
    ref: str
    student_id: str
    amount: Decimal
    kind: str
    lesson_ids: tuple[str, ...]
    paid_at: datetime
    yookassa_payment_id: str | None


@dataclass(frozen=True)
class MessageRecord:
    id: str
    sender: str
    recipient: str
    student_id: str
    at: datetime
    text: str


class SchoolData(Protocol):
    def students(self) -> list[Student]: ...
    def student(self, student_id: str) -> Student | None: ...
    def lessons(self, student_id: str) -> list[Lesson]: ...
    def packages(self, student_id: str) -> list[Package]: ...
    def payments(self, student_id: str) -> list[PaymentRecord]: ...
    def messages(self, student_id: str) -> list[MessageRecord]: ...
    def autopay_consent(self, parent_id: str) -> bool: ...
    def customer_for(self, student_id: str) -> Customer: ...
    def display_name(self, person_id: str) -> str: ...
    def scrub(self, text: str) -> str: ...
    def now(self) -> datetime: ...
