"""MCP journal page: every YooKassa call of one school or one jury sandbox.

``/journal/<token>`` shows the time, tool, arguments (contacts and secrets masked by the MCP
client), status and duration, plus the operations the school made: invoices, payments and
refunds with their receipt status. The token is random (``secrets.token_urlsafe``), separate
from the sandbox code. The page refreshes every 15 s.
"""

from __future__ import annotations

import html
import json
from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse

if TYPE_CHECKING:
    from billing_agent.runtime import Runtime

KINDS = {"create_invoice": "Счёт", "create_payment": "Платёж", "create_refund": "Возврат"}
STATUS = {"ok": "ок", "tool_error": "ошибка инструмента", "transport_error": "сбой связи"}

CSS = """
:root { color-scheme: light dark; --fg:#1d232a; --muted:#66707a; --line:#d9dee3;
  --bg:#fbfbfa; --ok:#1f7a4d; --bad:#b42318; --write:#7a4b00; }
@media (prefers-color-scheme: dark) { :root { --fg:#e6e8ea; --muted:#9aa3ab; --line:#30363d;
  --bg:#111418; --ok:#4cc38a; --bad:#ff7b72; --write:#e3b341; } }
body { margin:0; background:var(--bg); color:var(--fg);
  font:14px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif; }
main { max-width:1100px; margin:0 auto; padding:24px 16px 48px; }
h1 { font-size:20px; margin:0 0 4px; } h2 { font-size:15px; margin:28px 0 8px; }
p.sub { color:var(--muted); margin:0 0 8px; }
table { width:100%; border-collapse:collapse; }
th, td { text-align:left; padding:6px 8px; border-bottom:1px solid var(--line);
  vertical-align:top; }
th { color:var(--muted); font-weight:500; font-size:12px; }
td.num { text-align:right; font-variant-numeric:tabular-nums; white-space:nowrap; }
td.time { white-space:nowrap; font-variant-numeric:tabular-nums; color:var(--muted); }
code { font:12px/1.4 ui-monospace, SFMono-Regular, Menlo, monospace; word-break:break-all; }
.ok { color:var(--ok); } .bad { color:var(--bad); } .write { color:var(--write); font-weight:600; }
.empty { color:var(--muted); padding:12px 0; }
.repeat { color:var(--muted); font-size:12px; white-space:nowrap; }
"""


def _esc(value: Any) -> str:
    return html.escape(str(value))


def journal_html(runtime: Runtime, title: str) -> str:
    tz = ZoneInfo(runtime.tenant.school.timezone)
    rows = []
    for e in reversed(runtime.journal.entries):
        args = json.dumps(e.arguments, ensure_ascii=False)
        if len(args) > 400:
            args = args[:400] + "…"
        status = STATUS.get(e.status, e.status)
        cls = "ok" if e.status == "ok" else "bad"
        tool_cls = ' class="write"' if e.tool.startswith("create_") else ""
        error = f"<br><code>{_esc(e.error)}</code>" if e.error else ""
        repeat = ""
        if e.count > 1 and e.first_at is not None:
            since = e.first_at.astimezone(tz).strftime("%H:%M")
            repeat = f'<br><span class="repeat">×{e.count} с {_esc(since)}</span>'
        rows.append(
            f'<tr><td class="time">{_esc(e.at.astimezone(tz).strftime("%H:%M:%S"))}</td>'
            f"<td{tool_cls}>{_esc(e.tool)}{repeat}</td><td><code>{_esc(args)}</code>{error}</td>"
            f'<td class="{cls}">{_esc(status)}</td><td class="num">{e.duration_ms} мс</td></tr>'
        )
    ops = []
    for tool, kind in KINDS.items():
        for op in runtime.store.operations(tool):
            quote = runtime.store.get_quote(op.quote_id)
            ops.append(
                f"<tr><td>{kind}</td><td><code>{_esc(quote.tag if quote else '')}</code></td>"
                f"<td>{_esc(op.student_id or '')}</td>"
                f'<td class="num">{_esc(f"{quote.total:.2f} ₽" if quote else "")}</td>'
                f"<td>{_esc(op.status or '')}</td><td>{_esc(op.receipt_status or '—')}</td>"
                f"<td><code>{_esc(op.operation_id)}</code></td></tr>"
            )
    calls = (
        "<table><tr><th>Время</th><th>Инструмент</th><th>Аргументы</th><th>Статус</th>"
        "<th>Длительность</th></tr>" + "".join(rows) + "</table>"
        if rows
        else '<p class="empty">Вызовов пока нет. Нажмите «Рассчитать неделю» в боте.</p>'
    )
    operations = (
        "<table><tr><th>Операция</th><th>Метка</th><th>Ученик</th><th>Сумма</th>"
        "<th>Статус</th><th>Чек</th><th>ID в ЮKassa</th></tr>" + "".join(ops) + "</table>"
        if ops
        else '<p class="empty">Операций пока нет.</p>'
    )
    return (
        '<!doctype html><html lang="ru"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<meta http-equiv="refresh" content="15"><title>{_esc(title)}</title>'
        f"<style>{CSS}</style></head><body><main>"
        f"<h1>{_esc(title)}</h1>"
        '<p class="sub">Вызовы MCP ЮKassa: новые сверху. Повторные проверки статуса '
        "сведены в одну строку (×N). Контакты и секреты скрыты. "
        "Страница обновляется каждые 15 секунд.</p>"
        f"<h2>Операции</h2>{operations}<h2>Журнал MCP</h2>{calls}"
        "</main></body></html>"
    )


def mount_dashboard(app: FastAPI, resolve: Callable[[str], tuple[Runtime, str] | None]) -> None:
    """``resolve(token)`` returns the runtime and page title, or None for an unknown token."""

    @app.get("/journal/{token}", response_class=HTMLResponse)
    async def journal(token: str) -> HTMLResponse:
        found = resolve(token) if len(token) >= 16 else None
        if found is None:
            raise HTTPException(status_code=404, detail="not found")
        runtime, title = found
        return HTMLResponse(
            journal_html(runtime, title),
            headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex"},
        )
