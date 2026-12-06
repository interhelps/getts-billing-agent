"""Renders docs/media/demo.gif: the jury sandbox scenario as a chat that fills message by message.

Bot texts are taken from a run of the real code against the YooKassa fake (tests/fakes.py).
Run: uv run --with pillow python scripts/render_demo_gif.py [out.gif]
"""

from __future__ import annotations

import sys

from PIL import Image, ImageDraw, ImageFont

OUT = sys.argv[1] if len(sys.argv) > 1 else "docs/media/demo.gif"
W, H = 640, 760
TOP = 64
PAD = 16
BUBBLE_W = 440
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
f_text = ImageFont.truetype(FONT, 15)
f_small = ImageFont.truetype(FONT, 12)
f_head = ImageFont.truetype(BOLD, 13)
f_title = ImageFont.truetype(BOLD, 17)
f_btn = ImageFont.truetype(BOLD, 13)

BG = (14, 22, 33)
BAR = (23, 33, 43)
BOT = (24, 37, 51)
ME = (43, 82, 120)
BTN = (32, 49, 66)
TXT = (235, 240, 245)
MUTED = (125, 145, 165)
ACCENT = (100, 181, 239)
NOTE = (52, 66, 82)

# (side, header, text, buttons) — bot texts come from a run of the real code (FakeMCP).
SCENES: list[tuple[str, str | None, str, list[str]]] = [
    ("me", None, "▶ Рассчитать неделю", []),
    ("bot", None, "Считаю неделю: смотрю занятия, оплаты и переписку.", []),
    (
        "bot",
        "Сообщение родителю: Ирина Соколова",
        "Ирина, здравствуйте. Пакет Марии заканчивается. "
        "Счёт на новый пакет из 8 занятий — 11200.00 ₽.",
        ["Оплатить"],
    ),
    ("note", None, "Родитель платит тестовой картой на странице ЮKassa", []),
    (
        "bot",
        None,
        "Оплачено: Мария Соколова, 11200.00 ₽ (GETTS-M2DG). "
        "Чек зарегистрирован (ФД № 3225890024), занятия отмечены оплаченными.",
        [],
    ),
    (
        "me",
        "Родитель",
        "Верните, пожалуйста, деньги за отменённое занятие: мы предупредили об отмене за два дня.",
        [],
    ),
    (
        "bot",
        "Нужно ваше подтверждение",
        "Возврат: Мария Соколова (родитель: Ирина Соколова)\n"
        "Занятие по английскому, 60 мин × 1 — 1500.00 ₽\n"
        "Итого: 1500.00 ₽\nПочему нужно подтверждение: возврат",
        ["Подтвердить", "Отклонить"],
    ),
    ("me", None, "✓ Подтвердить", []),
    (
        "bot",
        "Сообщение родителю: Ирина Соколова",
        "Возврат 1500.00 ₽ оформлен. Деньги придут на карту, с которой была оплата. "
        "Чек возврата придёт на почту.",
        [],
    ),
    ("me", "Владелец", "Кто не оплатил и на какую сумму?", []),
    (
        "bot",
        "Ответ владельцу",
        "Без счёта 9000.00 ₽ за 6 проведённых занятий:\n"
        "• Тимофей Воронцов — 4500.00 ₽ (3)\n"
        "• Никита Беляев — 3000.00 ₽ (2)\n"
        "• Данил Лебедев — 1500.00 ₽ (1)\n"
        "Оплачено 11200.00 ₽, возвращено 1500.00 ₽.",
        [],
    ),
]
HOLD = [900, 1100, 1900, 1400, 1900, 1900, 2300, 1000, 1900, 1300, 3800]


def wrap(
    draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont, width: int
) -> list[str]:
    lines: list[str] = []
    for para in text.split("\n"):
        line = ""
        for word in para.split(" "):
            test = f"{line} {word}".strip()
            if draw.textlength(test, font=font) <= width:
                line = test
            else:
                lines.append(line)
                line = word
        lines.append(line)
    return lines


def block(scene: tuple[str, str | None, str, list[str]]) -> Image.Image:
    side, header, text, buttons = scene
    probe = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    if side == "note":
        w = int(probe.textlength(text, font=f_small)) + 28
        img = Image.new("RGB", (W, 34), BG)
        d = ImageDraw.Draw(img)
        x = (W - w) // 2
        d.rounded_rectangle((x, 6, x + w, 30), 12, fill=NOTE)
        d.text((x + 14, 11), text, font=f_small, fill=MUTED)
        return img
    inner = BUBBLE_W - 28
    lines = wrap(probe, text, f_text, inner)
    width = max(probe.textlength(s, font=f_text) for s in lines)
    if header:
        width = max(width, probe.textlength(header, font=f_head))
    bw = int(min(BUBBLE_W, width + 28))
    bh = 14 + (20 if header else 0) + 21 * len(lines) + 10
    btn_h = 38 if buttons else 0
    img = Image.new("RGB", (W, bh + btn_h + 10), BG)
    d = ImageDraw.Draw(img)
    x = PAD if side == "bot" else W - PAD - bw
    d.rounded_rectangle((x, 0, x + bw, bh), 14, fill=BOT if side == "bot" else ME)
    y = 10
    if header:
        d.text((x + 14, y), header, font=f_head, fill=ACCENT)
        y += 20
    for s in lines:
        d.text((x + 14, y), s, font=f_text, fill=TXT)
        y += 21
    if buttons:
        n = len(buttons)
        gap = 6
        each = (bw - gap * (n - 1)) // n
        for i, label in enumerate(buttons):
            bx = x + i * (each + gap)
            d.rounded_rectangle((bx, bh + 4, bx + each, bh + 34), 10, fill=BTN)
            tw = d.textlength(label, font=f_btn)
            d.text((bx + (each - tw) / 2, bh + 11), label, font=f_btn, fill=TXT)
    return img


def frame(blocks: list[Image.Image]) -> Image.Image:
    img = Image.new("RGB", (W, H), BG)
    total = sum(b.height for b in blocks)
    y = H - 12 - total
    for b in blocks:
        if y + b.height > TOP and y < H:
            img.paste(b, (0, y))
        y += b.height
    d = ImageDraw.Draw(img)
    d.rectangle((0, 0, W, TOP), fill=BAR)
    d.ellipse((PAD, 12, PAD + 40, 52), fill=ACCENT)
    d.text((PAD + 12, 21), "₽", font=f_title, fill=BG)
    d.text((PAD + 54, 13), "Платёжный агент GETTS", font=f_title, fill=TXT)
    d.text((PAD + 54, 37), "песочница жюри · тестовый магазин ЮKassa", font=f_small, fill=MUTED)
    return img


def main() -> None:
    blocks: list[Image.Image] = []
    frames = [frame([])]
    durations = [700]
    for scene, hold in zip(SCENES, HOLD, strict=True):
        blocks.append(block(scene))
        frames.append(frame(blocks))
        durations.append(hold)
    frames[0].save(
        OUT,
        save_all=True,
        append_images=frames[1:],
        duration=durations,
        loop=0,
        optimize=True,
    )


main()
