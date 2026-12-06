"""User-facing bot texts (Russian). Kept apart from handlers so they are easy to review."""

from __future__ import annotations

ROLE_TEACHER = "Преподаватель"
ROLE_PARENT = "Родитель"
ROLE_OWNER = "Владелец"
ROLES = (ROLE_TEACHER, ROLE_PARENT, ROLE_OWNER)

BTN_TRY_AS_JURY = "Попробовать как жюри"
BTN_HOW_IT_WORKS = "Как это работает"
BTN_SCAN = "Рассчитать неделю"


def start_text(school_name: str, role: str | None) -> str:
    who = f"\nВаша роль: <b>{role}</b>." if role else ""
    return (
        f"Здравствуйте. Я платёжный агент школы «{school_name}».\n"
        "Выставляю счета за занятия с чеком, слежу за оплатой, оформляю возвраты "
        "через ЮKassa и отвечаю владельцу на вопросы о деньгах."
        f"{who}\n\n"
        "Чтобы посмотреть всё самому, нажмите «Попробовать как жюри»."
    )


HOW_IT_WORKS = (
    "<b>Как это работает</b>\n"
    "• Модель решает, кому и когда выставить счёт и что ответить родителю.\n"
    "• Код считает суммы и собирает чек по 54-ФЗ — модель сумм не придумывает.\n"
    "• Типовой счёт до порога уходит сам; возврат и нетиповой счёт ждут "
    "подтверждения преподавателя.\n"
    "• Все операции идут через MCP ЮKassa: счёт, платёж, чек, возврат."
)

JURY_SOON = (
    "Песочница для жюри готовится: в ней будут 3 ученика, неделя занятий без оплаты, "
    "пакет на исходе и просьба о возврате. Оплата — на настоящей странице ЮKassa "
    "тестового магазина. Загляните чуть позже."
)

HELP = (
    "/start — начало\n/scan — рассчитать неделю (преподаватель)\n"
    "/role — сменить роль (демо)\n/help — эта справка"
)

CHOOSE_ROLE = "Выберите роль для демо:"

FREE_TEXT = (
    "Пока я понимаю только команды и кнопки. Свободные сообщения агент начнёт разбирать "
    "на следующем шаге.\n\n" + HELP
)


def role_set(role: str) -> str:
    return f"Роль: <b>{role}</b>."


SCAN_STARTED = "Считаю неделю: смотрю занятия, оплаты и переписку. Это займёт до минуты."
SCAN_TEACHER_ONLY = "Расчёт недели запускает преподаватель. Смените роль: /role."
PARENT_RECEIVED = "Сообщение получено, агент школы отвечает…"
FOLLOWUPS_STARTED = "Выполняю все отложенные напоминания агента сейчас, не дожидаясь их времени."
FOLLOWUPS_NONE = "Отложенных напоминаний нет."
SCAN_BUSY = "Агент уже работает над прошлым запросом. Подождите минуту."
NO_AGENT = "Агент ещё не подключён на этом стенде."
APPROVE_TEACHER_ONLY = "Подтверждать операции может только преподаватель."


def scan_done(summary: str, tool_calls: int, stop: str) -> str:
    tail = "" if stop == "end_turn" else f"\n\n(Прогон остановлен: {stop})"
    return (
        f"<b>Итог расчёта</b>\n{summary or 'Готово.'}\n\nШагов с инструментами: {tool_calls}.{tail}"
    )


def followups_done(runs: list[tuple[str, str, str]]) -> str:
    """``runs``: (student_id, summary, stop) for each follow-up run."""
    parts = [
        f"<b>{student}</b>: {summary or 'Готово.'}" + ("" if stop == "end_turn" else f" ({stop})")
        for student, summary, stop in runs
    ]
    return "<b>Напоминания выполнены</b>\n\n" + "\n\n".join(parts)


def approval_result(status: str, reason: str | None) -> str:
    return {
        "ok": "✅ Подтверждено и выполнено.",
        "duplicate": "✅ Уже было выполнено раньше, повтор не создан.",
        "rejected": f"Отклонено: {reason or 'без причины'}.",
        "pending_approval": "Ожидает подтверждения.",
    }.get(status, f"Не получилось: {reason or status}.")
