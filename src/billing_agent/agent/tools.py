"""Tools the model can call: school-domain tools plus the 9 MCP tools behind the guard.

Every result is JSON with internal IDs only. Names reach people through ``send_message``, where
code replaces ``{student_name}`` / ``{parent_name}`` / ``{teacher_name}``.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import Any

from mcp.types import Tool

from billing_agent.billing.pricing import ChargeLine, PricingError, quote_charge
from billing_agent.billing.refunds import (
    LessonInfo,
    RefundError,
    quote_lesson_refund,
    quote_package_refund,
)
from billing_agent.billing.scan import active_package, is_paid, student_status
from billing_agent.getts.adapter import SchoolData
from billing_agent.models import Quote
from billing_agent.notify import Notifier
from billing_agent.policy.guard import CODE_OWNED_FIELDS, WRITE_TOOLS, Guard, GuardResult
from billing_agent.store import Operation, Store
from billing_agent.tenants import Tenant

log = logging.getLogger(__name__)

MESSAGE_KINDS = ("invoice", "reminder", "reply", "thanks", "info")


def in_quiet_hours(tenant: Tenant, now: datetime) -> bool:
    """True when the school does not write to parents (``reminders.quiet_hours``, local time)."""
    start_s, end_s = tenant.reminders.quiet_hours
    start, end = time.fromisoformat(start_s), time.fromisoformat(end_s)
    t = now.time()
    return t >= start or t < end if start > end else start <= t < end


def quiet_hours_end(tenant: Tenant, now: datetime) -> datetime:
    """The next moment parents may be written to (``now`` itself outside quiet hours)."""
    if not in_quiet_hours(tenant, now):
        return now
    end = time.fromisoformat(tenant.reminders.quiet_hours[1])
    candidate = now.replace(hour=end.hour, minute=end.minute, second=0, microsecond=0)
    return candidate if candidate > now else candidate + timedelta(days=1)


CONTEXT_DAYS = 35
MAX_MESSAGES = 10


class ToolError(Exception):
    """A tool refused the call; the text goes back to the model as an error result."""


def _obj(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


DOMAIN_TOOLS: list[dict[str, Any]] = [
    {
        "name": "list_students",
        "description": (
            "Ученики школы по внутренним ID с краткой сводкой: тип оплаты, "
            "неоплаченные проведённые занятия, остаток пакета, открытые счета, "
            "дата последнего сообщения родителя. "
            "filter=due — только те, кому, похоже, пора выставить счёт."
        ),
        "input_schema": _obj({"filter": {"type": "string", "enum": ["all", "due"]}}, ["filter"]),
    },
    {
        "name": "get_student_context",
        "description": (
            "Подробный контекст ученика за последние 5 недель: занятия (ID, дата, статус, "
            "оплачено, в открытом счёте), пакет, прошлые оплаты, открытые счета, "
            "последние сообщения "
            "(имена заменены плейсхолдерами), согласие на автоплатёж."
        ),
        "input_schema": _obj({"student_id": {"type": "string"}}, ["student_id"]),
    },
    {
        "name": "quote_charge",
        "description": (
            "Котировка счёта: код считает позиции и сумму по прайсу школы и выдаёт quote_id. "
            "kind=lessons_done — за проведённые занятия (lesson_ids обязательны); "
            "kind=package_prepaid — продление пакета (package_code из прайса). "
            "also_student_ids — продление пакетов братьев/сестёр одним счётом "
            "(это нетиповой счёт). "
            "channel=payment — котировка для create_payment (автоплатёж), а не для create_invoice."
        ),
        "input_schema": _obj(
            {
                "student_id": {"type": "string"},
                "kind": {"type": "string", "enum": ["lessons_done", "package_prepaid"]},
                "lesson_ids": {"type": "array", "items": {"type": "string"}},
                "package_code": {"type": "string"},
                "also_student_ids": {"type": "array", "items": {"type": "string"}},
                "channel": {"type": "string", "enum": ["invoice", "payment"]},
            },
            ["student_id", "kind"],
        ),
    },
    {
        "name": "quote_refund",
        "description": (
            "Котировка возврата по правилам школы: код решает, положен ли возврат, и считает "
            "сумму. operation_id — оплаченный счёт из paid_invoices (деньги вернутся на этот "
            "платёж). kind=lessons — за отменённые занятия (lesson_ids обязательны; "
            "возвращаются отменённые преподавателем или учеником за 24 ч и раньше); "
            "kind=package — неиспользованные занятия пакета. Дальше create_refund с quote_id: "
            "это всегда подтверждение преподавателя."
        ),
        "input_schema": _obj(
            {
                "student_id": {"type": "string"},
                "operation_id": {"type": "string"},
                "kind": {"type": "string", "enum": ["lessons", "package"]},
                "lesson_ids": {"type": "array", "items": {"type": "string"}},
            },
            ["student_id", "operation_id", "kind"],
        ),
    },
    {
        "name": "school_report",
        "description": (
            "Отчёт по деньгам школы для ответа владельцу. Суммы посчитаны кодом: оплачено, "
            "ждёт оплаты (по ученикам), не оплачено (отменено/истекло), возвращено, "
            "долг за проведённые занятия без счёта, кому пора продлить пакет. "
            "Бери суммы только отсюда, сам не складывай."
        ),
        "input_schema": _obj({}, []),
    },
    {
        "name": "send_message",
        "description": (
            "Отправить сообщение родителю (recipient_id=par_…), преподавателю (teacher) или "
            "владельцу (owner). Пиши плейсхолдеры {student_name}, {parent_name}, {teacher_name}: "
            "код подставит имена. student_id обязателен для родителя. "
            "kind=reminder — не чаще раза в сутки одному родителю; родителям "
            "не пишем в тихие часы."
        ),
        "input_schema": _obj(
            {
                "recipient_id": {"type": "string"},
                "student_id": {"type": "string"},
                "kind": {"type": "string", "enum": list(MESSAGE_KINDS)},
                "text": {"type": "string", "maxLength": 1000},
            },
            ["recipient_id", "kind", "text"],
        ),
    },
    {
        "name": "mark_paid",
        "description": (
            "Отметить оплату в GETTS по операции, которую мы создали. Код проверит, что счёт "
            "оплачен и чек зарегистрирован; иначе откажет."
        ),
        "input_schema": _obj(
            {"student_id": {"type": "string"}, "operation_id": {"type": "string"}},
            ["student_id", "operation_id"],
        ),
    },
    {
        "name": "schedule_followup",
        "description": "Запланировать проверку или напоминание по ученику на дату-время ISO 8601.",
        "input_schema": _obj(
            {
                "student_id": {"type": "string"},
                "at": {"type": "string", "description": "ISO 8601 с часовым поясом"},
                "reason": {"type": "string", "maxLength": 300},
            },
            ["student_id", "at", "reason"],
        ),
    },
]


def mcp_tool_definitions(tools: list[Tool]) -> list[dict[str, Any]]:
    """MCP tools as the model sees them: for ``create_*`` the money fields are removed and a
    required ``quote_id`` is added. Sorted by name so the request prefix stays cacheable."""
    out: list[dict[str, Any]] = []
    for tool in sorted(tools, key=lambda t: t.name):
        schema = json.loads(json.dumps(tool.input_schema))
        schema.pop("$schema", None)
        description = tool.description or ""
        if tool.name in WRITE_TOOLS:
            props = {
                k: v for k, v in schema.get("properties", {}).items() if k not in CODE_OWNED_FIELDS
            }
            props["quote_id"] = {"type": "string", "description": "ID котировки от quote_charge"}
            schema["properties"] = props
            schema["required"] = ["quote_id"]
            description = (
                "Только с quote_id из котировки: сумму, описание с меткой и чек подставит система. "
                + description
            )
        out.append({"name": tool.name, "description": description[:1000], "input_schema": schema})
    return out


@dataclass
class Toolbox:
    tenant: Tenant
    school: SchoolData
    store: Store
    guard: Guard
    notifier: Notifier
    mcp_tools: list[dict[str, Any]]
    tag_prefix: str | None = None

    def definitions(self) -> list[dict[str, Any]]:
        return [*DOMAIN_TOOLS, *self.mcp_tools]

    async def execute(self, name: str, arguments: dict[str, Any]) -> tuple[str, bool]:
        """Returns ``(json_text, is_error)``. Never raises for a model mistake."""
        try:
            if name in {t["name"] for t in DOMAIN_TOOLS}:
                result: Any = await getattr(self, f"_t_{name}")(**arguments)
                return json.dumps(result, ensure_ascii=False, default=str), False
            if name in {t["name"] for t in self.mcp_tools}:
                res = await self.guard.call(name, arguments)
                await self._after_guard(res)
                return json.dumps(res.for_agent(), ensure_ascii=False, default=str), res.status in (
                    "error",
                    "rejected",
                    "unknown",
                )
            raise ToolError(f"unknown tool {name!r}")
        except ToolError as exc:
            return json.dumps({"error": str(exc)}, ensure_ascii=False), True
        except TypeError as exc:  # wrong or missing arguments
            return json.dumps({"error": f"bad arguments: {exc}"}, ensure_ascii=False), True

    # helpers
    def _student(self, student_id: str) -> Any:
        student = self.school.student(student_id)
        if student is None:
            raise ToolError(f"unknown student_id {student_id!r}")
        return student

    def _fmt(self, dt: datetime) -> str:
        return dt.astimezone(self.school.now().tzinfo).strftime("%Y-%m-%d %H:%M")

    async def _after_guard(self, res: GuardResult) -> None:
        if res.status != "pending_approval" or not res.approval_id or not res.quote_id:
            return
        quote = self.store.get_quote(res.quote_id)
        if quote is None:
            return
        await self.notifier.send(
            "teacher",
            approval_card_text(quote, res.reason or "", self.school),
            header="Нужно ваше подтверждение",
            buttons=[
                ("Подтвердить", f"apr:y:{res.approval_id}"),
                ("Отклонить", f"apr:n:{res.approval_id}"),
            ],
        )

    # domain tools
    async def _t_list_students(self, filter: str = "all") -> dict[str, Any]:
        now = self.school.now()
        rows = []
        for student in self.school.students():
            st = student_status(self.school, self.store, student.id, now)
            if filter == "due" and not st.due:
                continue
            rows.append(
                {
                    "student_id": student.id,
                    "parent_id": student.parent_id,
                    "billing": st.billing,
                    "unpaid_done_lessons": len(st.unpaid_lessons),
                    "package_lessons_left": st.package.lessons_left if st.package else None,
                    "package_due": st.package_due,
                    "open_invoices": st.open_invoices,
                    "last_parent_message": self._fmt(st.last_parent_message_at)
                    if st.last_parent_message_at
                    else None,
                }
            )
        return {"now": self._fmt(now), "students": rows}

    async def _t_get_student_context(self, student_id: str) -> dict[str, Any]:
        student = self._student(student_id)
        now = self.school.now()
        since = now - timedelta(days=CONTEXT_DAYS)
        paid = self.store.paid_lesson_ids()
        invoiced = self.store.invoiced_lesson_ids()
        lessons = [
            {
                "lesson_id": x.id,
                "starts_at": self._fmt(x.starts_at),
                "status": x.status,
                "cancelled_at": self._fmt(x.cancelled_at) if x.cancelled_at else None,
                "billing": x.billing,
                "paid": is_paid(x, paid),
                "on_open_invoice": x.id in invoiced,
            }
            for x in sorted(self.school.lessons(student_id), key=lambda x: x.starts_at)
            if x.starts_at >= since
        ]
        package = active_package(self.school, student_id)
        messages = sorted(self.school.messages(student_id), key=lambda m: m.at)[-MAX_MESSAGES:]
        open_invoices = []
        for op in self.store.open_invoices(student_id):
            quote = self.store.get_quote(op.quote_id)
            open_invoices.append(
                {
                    "operation_id": op.operation_id,
                    "status": op.status,
                    "total": f"{quote.total:.2f}" if quote else None,
                    "lesson_ids": list(quote.lesson_ids) if quote else [],
                    "url": op.url,
                    "receipt_status": op.receipt_status,
                }
            )
        return {
            "student_id": student.id,
            "parent_id": student.parent_id,
            "billing": student.billing,
            "level": student.level,
            "now": self._fmt(now),
            "lessons": lessons,
            "package": {
                "package_code": package.package_code,
                "lessons_total": package.lessons_total,
                "lessons_used": package.lessons_used,
                "lessons_left": package.lessons_left,
                "purchased_at": self._fmt(package.purchased_at),
            }
            if package
            else None,
            "past_payments": [
                {
                    "ref": p.ref,
                    "amount": f"{p.amount:.2f}",
                    "kind": p.kind,
                    "paid_at": self._fmt(p.paid_at),
                    "yookassa_payment_id": p.yookassa_payment_id,
                }
                for p in self.school.payments(student_id)
            ],
            "open_invoices": open_invoices,
            "paid_invoices": [
                {
                    "operation_id": op.operation_id,
                    "total": f"{q.total:.2f}" if (q := self.store.get_quote(op.quote_id)) else None,
                    "receipt_status": op.receipt_status,
                }
                for op in self.store.paid_invoices(student_id)
            ],
            "refunds": [
                {
                    "refund_id": op.operation_id,
                    "status": op.status,
                    "total": f"{q.total:.2f}" if (q := self.store.get_quote(op.quote_id)) else None,
                    "lesson_ids": list(q.lesson_ids) if q else [],
                    "receipt_status": op.receipt_status,
                }
                for op in self.store.operations("create_refund", student_id=student_id)
            ],
            "messages": [
                {
                    "from": "parent" if m.sender.startswith("par_") else m.sender,
                    "at": self._fmt(m.at),
                    "text": self.school.scrub(m.text),
                }
                for m in messages
            ],
            "autopay_consent": self.school.autopay_consent(student.parent_id),
            "saved_payment_method_id": self.store.payment_method_for(student_id),
            "open_payments": [
                {"payment_id": op.operation_id, "status": op.status, "url": op.url}
                for op in self.store.operations(
                    "create_payment", student_id=student_id, open_only=True
                )
            ],
        }

    async def _t_quote_charge(
        self,
        student_id: str,
        kind: str,
        lesson_ids: list[str] | None = None,
        package_code: str | None = None,
        also_student_ids: list[str] | None = None,
        channel: str = "invoice",
    ) -> dict[str, Any]:
        student = self._student(student_id)
        now = self.school.now()
        if channel not in ("invoice", "payment"):
            raise ToolError(f"unknown channel {channel!r}")
        lines: list[ChargeLine] = []
        if kind == "lessons_done":
            if not lesson_ids:
                raise ToolError("lesson_ids are required for kind=lessons_done")
            status = student_status(self.school, self.store, student_id, now)
            bad = [lid for lid in lesson_ids if lid not in status.unpaid_lessons]
            if bad:
                raise ToolError(
                    f"not chargeable (not done, already paid, on an open invoice or not this "
                    f"student's per-lesson lessons): {bad}"
                )
            single = next((c for c, p in self.tenant.prices.items() if p.lessons is None), None)
            if single is None:
                raise ToolError("the price list has no single-lesson price")
            lines.append(ChargeLine(single, tuple(lesson_ids)))
        elif kind == "package_prepaid":
            for sid in [student_id, *(also_student_ids or [])]:
                sib = self._student(sid)
                if sib.parent_id != student.parent_id:
                    raise ToolError(f"{sid} has another parent; one invoice is for one family")
                if self.store.open_invoices(sid) or self.store.operations(
                    "create_payment", student_id=sid, open_only=True
                ):
                    raise ToolError(f"{sid} already has an open invoice; remind about it instead")
                code = package_code if sid == student_id and package_code else sib.package_code
                if not code:
                    raise ToolError(f"{sid} has no package; pass package_code")
                lines.append(ChargeLine(code))
        else:
            raise ToolError(f"unknown kind {kind!r}")
        try:
            quote = quote_charge(
                self.tenant,
                student_id=student_id,
                lines=lines,
                kind=channel,
                tag_prefix=self.tag_prefix,
                now=self.school.now,
            )
        except PricingError as exc:
            raise ToolError(str(exc)) from exc
        self.store.save_quote(quote)
        level, reason = self.guard.level(quote, {})
        out = quote.for_agent()
        out["needs_approval"] = level == 2
        out["approval_reason"] = reason if level == 2 else None
        return out

    async def _t_quote_refund(
        self,
        student_id: str,
        operation_id: str,
        kind: str,
        lesson_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        student = self._student(student_id)
        op = next(
            (o for o in self.store.paid_invoices(student_id) if o.operation_id == operation_id),
            None,
        )
        if op is None or not op.payment_id:
            raise ToolError(
                "operation_id must be a paid invoice of this student from paid_invoices; "
                "a refund goes back only to a payment made through us"
            )
        single = next((c for c, p in self.tenant.prices.items() if p.lessons is None), None)
        if single is None:
            raise ToolError("the price list has no single-lesson price")
        try:
            if kind == "lessons":
                if not lesson_ids:
                    raise ToolError("lesson_ids are required for kind=lessons")
                known = {x.id: x for x in self.school.lessons(student_id)}
                unknown = [lid for lid in lesson_ids if lid not in known]
                if unknown:
                    raise ToolError(f"not this student's lessons: {unknown}")
                done = self.store.refunded_lesson_ids(student_id) & set(lesson_ids)
                if done:
                    raise ToolError(f"already refunded: {sorted(done)}")
                lessons = [
                    LessonInfo(
                        lid, known[lid].starts_at, known[lid].status, known[lid].cancelled_at
                    )
                    for lid in lesson_ids
                ]
                quote, decisions = quote_lesson_refund(
                    self.tenant,
                    student_id=student_id,
                    payment_id=op.payment_id,
                    lessons=lessons,
                    single_code=single,
                    tag_prefix=self.tag_prefix,
                    now=self.school.now,
                )
                verdicts = [
                    {"lesson_id": d.lesson_id, "refundable": d.refundable, "reason": d.reason}
                    for d in decisions
                ]
            elif kind == "package":
                package = active_package(self.school, student_id)
                code = package.package_code if package else student.package_code
                if not code:
                    raise ToolError("this student has no package")
                quote = quote_package_refund(
                    self.tenant,
                    student_id=student_id,
                    payment_id=op.payment_id,
                    package_code=code,
                    single_code=single,
                    done=package.lessons_used if package else 0,
                    tag_prefix=self.tag_prefix,
                    now=self.school.now,
                )
                verdicts = []
            else:
                raise ToolError(f"unknown kind {kind!r}")
        except (RefundError, PricingError) as exc:
            raise ToolError(str(exc)) from exc
        if quote is None:
            return {
                "refund": None,
                "decisions": verdicts,
                "note": "по правилам школы возврат не положен; объясни правило родителю",
            }
        self.store.save_quote(quote)
        out = quote.for_agent()
        out["decisions"] = verdicts
        out["needs_approval"] = True
        return out

    async def _t_school_report(self) -> dict[str, Any]:
        """Money totals from our own operations and the school data. Code adds, not the model."""
        zero = Decimal("0.00")
        sums = {"paid": zero, "pending": zero, "not_paid": zero, "refunded": zero}
        counts = dict.fromkeys(sums, 0)
        pending: list[dict[str, Any]] = []
        for op, created_at in self.store.all_operations():
            quote = self.store.get_quote(op.quote_id)
            if quote is None:
                continue
            if op.tool == "create_refund":
                bucket = "refunded" if op.status == "succeeded" else None
            elif op.status == "succeeded":
                bucket = "paid"
            elif op.status in ("canceled", "expired"):
                bucket = "not_paid"
            else:
                bucket = "pending"
            if bucket is None:
                continue
            sums[bucket] += quote.total
            counts[bucket] += 1
            if bucket == "pending":
                pending.append(
                    {
                        "student_id": quote.student_id,
                        "amount": str(quote.total),
                        "operation_id": op.operation_id,
                        "created": self._fmt(datetime.fromisoformat(created_at)),
                    }
                )
        single = next((p.price for p in self.tenant.prices.values() if p.lessons is None), None)
        now = self.school.now()
        debt: list[dict[str, Any]] = []
        packages_due: list[str] = []
        for student in self.school.students():
            st = student_status(self.school, self.store, student.id, now)
            if st.unpaid_lessons and single is not None:
                debt.append(
                    {
                        "student_id": student.id,
                        "lessons": len(st.unpaid_lessons),
                        "amount": str(single * len(st.unpaid_lessons)),
                    }
                )
            if st.package_due:
                packages_due.append(student.id)
        debt_total = sum((Decimal(d["amount"]) for d in debt), zero)
        return {
            "now": self._fmt(now),
            "currency": "RUB",
            "paid": {"amount": str(sums["paid"]), "count": counts["paid"]},
            "pending": {
                "amount": str(sums["pending"]),
                "count": counts["pending"],
                "items": pending,
            },
            "not_paid": {"amount": str(sums["not_paid"]), "count": counts["not_paid"]},
            "refunded": {"amount": str(sums["refunded"]), "count": counts["refunded"]},
            "not_invoiced": {"amount": str(debt_total), "items": debt},
            "unpaid_total": str(sums["pending"] + debt_total),
            "packages_due": packages_due,
        }

    def _quiet_now(self) -> bool:
        return in_quiet_hours(self.tenant, self.school.now())

    def render(self, text: str, student_id: str) -> str:
        student = self._student(student_id)
        return (
            text.replace("{student_name}", self.school.display_name(student.id).split()[0])
            .replace("{parent_name}", self.school.display_name(student.parent_id).split()[0])
            .replace("{teacher_name}", self.school.display_name(student.teacher_id).split()[0])
        )

    async def _t_send_message(
        self, recipient_id: str, kind: str, text: str, student_id: str | None = None
    ) -> dict[str, Any]:
        if kind not in MESSAGE_KINDS:
            raise ToolError(f"unknown kind {kind!r}")
        if recipient_id.startswith("par_"):
            if not student_id:
                raise ToolError("student_id is required for a message to a parent")
            student = self._student(student_id)
            if recipient_id != student.parent_id:
                raise ToolError(f"{recipient_id} is not the parent of {student_id}")
            if self._quiet_now() and kind in ("reminder", "invoice"):
                raise ToolError("quiet hours for parents now; use schedule_followup")
            if kind == "reminder":
                day_ago = self.school.now() - timedelta(
                    hours=self.tenant.reminders.min_hours_between
                )
                if self.store.messages_since(recipient_id, "reminder", day_ago):
                    raise ToolError("this parent already got a reminder in the last 24 hours")
                unpaid = awaiting_payment(self.store, student_id)
                if not unpaid:
                    raise ToolError("no unpaid invoice for this student: nothing to remind about")
                first = min(q.created_at for _, q in unpaid)
                limit = self.tenant.reminders.max_per_invoice
                if self.store.messages_since(recipient_id, "reminder", first) >= limit:
                    raise ToolError(
                        f"reminder limit for this invoice is reached ({limit}); "
                        "tell the teacher instead"
                    )
            header = f"Сообщение родителю: {self.school.display_name(recipient_id)}"
        elif recipient_id in ("teacher", "owner"):
            header = None
        else:
            raise ToolError("recipient_id must be par_…, teacher or owner")
        rendered = self.render(text, student_id) if student_id else render_names(text, self.school)
        ok = await self.notifier.send(recipient_id, rendered, header=header)
        if not ok:
            raise ToolError("message not delivered: no chat configured")
        self.store.log_message(recipient_id, kind, text, at=self.school.now())
        return {"sent": True, "recipient_id": recipient_id, "kind": kind}

    async def _t_mark_paid(self, student_id: str, operation_id: str) -> dict[str, Any]:
        op = self.store.operation_by_id(operation_id)
        if op is None or op.student_id != student_id:
            raise ToolError("no operation of ours with this id for this student")
        if op.status != "succeeded":
            raise ToolError(f"not paid yet: invoice status is {op.status}")
        if op.receipt_status != "succeeded":
            raise ToolError(f"receipt is not registered yet: {op.receipt_status}")
        quote = self.store.get_quote(op.quote_id)
        assert quote is not None
        mark_quote_paid(self.store, quote)
        return {"marked_paid": True, "lesson_ids": list(quote.lesson_ids)}

    async def _t_schedule_followup(self, student_id: str, at: str, reason: str) -> dict[str, Any]:
        self._student(student_id)
        try:
            due = datetime.fromisoformat(at)
        except ValueError as exc:
            raise ToolError(f"bad datetime {at!r}") from exc
        if due.tzinfo is None:
            due = due.replace(tzinfo=self.school.now().tzinfo)
        fid = self.store.add_followup(student_id, due, reason)
        return {"followup_id": fid, "at": self._fmt(due)}


FINAL_STATUSES = ("succeeded", "canceled", "expired")


def awaiting_payment(store: Store, student_id: str) -> list[tuple[Operation, Quote]]:
    """Our open invoices for this student that the parent has not paid yet."""
    out = []
    for op in store.open_invoices(student_id):
        quote = store.get_quote(op.quote_id)
        if quote is not None and op.status not in FINAL_STATUSES:
            out.append((op, quote))
    return out


NAME_RE = re.compile(r"\{name:((?:stu|par|tch)_[0-9a-z_]+)\}")


def render_names(text: str, school: SchoolData) -> str:
    """``{name:stu_001}`` → the display name. Only for teacher and owner text, never parents."""

    return NAME_RE.sub(lambda m: school.display_name(m.group(1)), text)


def mark_quote_paid(store: Store, quote: Quote) -> None:
    store.mark_lessons_paid(quote.id, quote.lesson_ids)
    store.close_operation(quote.id)


def approval_card_text(quote: Quote, reason: str, school: SchoolData) -> str:
    why = {
        "refund": "возврат",
        "autopay": "автоплатёж",
        "nonstandard": "нетиповой счёт",
        "over_threshold": "сумма выше порога",
    }.get(reason, reason)
    lines = [f"{i.description} × {i.quantity} — {i.total:.2f} ₽" for i in quote.items]
    student = school.student(quote.student_id)
    who = school.display_name(quote.student_id)
    if student:
        who += f" (родитель: {school.display_name(student.parent_id)})"
    kind = {"invoice": "Счёт", "payment": "Платёж", "refund": "Возврат"}[quote.kind]
    return (
        f"{kind} для {who}\n" + "\n".join(lines) + f"\nИтого: {quote.total:.2f} ₽\n"
        f"Почему нужно подтверждение: {why}\nМетка: {quote.tag}"
    )
