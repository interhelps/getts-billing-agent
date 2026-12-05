"""Who is due for an invoice. Plain facts for ``list_students``; the model decides what to do."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from billing_agent.getts.adapter import Lesson, Package, SchoolData
from billing_agent.store import Store

PACKAGE_RENEW_AT = 1  # renew when this many lessons are left (school rule)


@dataclass(frozen=True)
class StudentStatus:
    student_id: str
    billing: str
    unpaid_lessons: tuple[str, ...]
    package: Package | None
    open_invoices: int
    last_parent_message_at: datetime | None

    @property
    def package_due(self) -> bool:
        return (
            self.package is not None
            and self.package.status == "active"
            and self.package.lessons_left <= PACKAGE_RENEW_AT
            and self.open_invoices == 0
        )

    @property
    def due(self) -> bool:
        return bool(self.unpaid_lessons) or self.package_due


def is_paid(lesson: Lesson, paid_by_us: set[str]) -> bool:
    return lesson.paid or lesson.id in paid_by_us


def unpaid_done_lessons(
    school: SchoolData, store: Store, student_id: str, now: datetime
) -> list[Lesson]:
    """Per-lesson billing: done, in the past, not paid and not on an open invoice."""
    paid = store.paid_lesson_ids()
    invoiced = store.invoiced_lesson_ids()
    return sorted(
        (
            x
            for x in school.lessons(student_id)
            if x.billing == "per_lesson"
            and x.status == "done"
            and x.starts_at <= now
            and not is_paid(x, paid)
            and x.id not in invoiced
        ),
        key=lambda x: x.starts_at,
    )


def active_package(school: SchoolData, student_id: str) -> Package | None:
    active = [p for p in school.packages(student_id) if p.status == "active"]
    return max(active, key=lambda p: p.purchased_at) if active else None


def student_status(
    school: SchoolData, store: Store, student_id: str, now: datetime
) -> StudentStatus:
    student = school.student(student_id)
    if student is None:
        raise KeyError(student_id)
    parent_msgs = [m for m in school.messages(student_id) if m.sender == student.parent_id]
    return StudentStatus(
        student_id=student_id,
        billing=student.billing,
        unpaid_lessons=tuple(x.id for x in unpaid_done_lessons(school, store, student_id, now)),
        package=active_package(school, student_id),
        open_invoices=len(store.open_invoices(student_id)),
        last_parent_message_at=max((m.at for m in parent_msgs), default=None),
    )
