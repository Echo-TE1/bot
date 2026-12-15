"""Pictures of the school timetable: one day as a card, or the whole week as a colour-coded grid.

Drawn with Pillow and the bundled Noto Sans JP font (fonts/), because the server has no Japanese fonts of its own.
Every function returns PNG bytes, or None when the font is missing (the callers then just send the text embed).
"""

import functools
import io
import os
import re
import unicodedata

from PIL import Image, ImageDraw, ImageFont

FONT_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "fonts")
REGULAR, BOLD = os.path.join(FONT_DIR, "NotoSansJP-Regular.otf"), os.path.join(FONT_DIR, "NotoSansJP-Bold.otf")

INK, MUTED, PAPER, LINE = "#26324A", "#6B7488", "#F6F7FB", "#DDE1EC"
ACCENT, AMBER, AMBER_BG = "#F2B33D", "#E08A00", "#FFF1D1"
HEAD, HEAD_TODAY = "#3A4666", "#E8963A"
PALETTE = [("#FDE3E3", "#E05A5A"), ("#FFEBD3", "#E39A2D"), ("#FFF7CC", "#C9A215"), ("#E2F5D8", "#5BAA3A"), ("#D9F3EE", "#2BA394"),
           ("#DCEAFB", "#3B82D6"), ("#E6E1FA", "#7A5BD6"), ("#F9DFF0", "#CF4FA6"), ("#F3E5D3", "#A9743C"), ("#E4F2C8", "#8DAA2B"),
           ("#D6F0FA", "#2B9CC9"), ("#FADADD", "#C9506B")]
# The usual Japanese school subjects get fixed colours, so a subject always looks the same from day to day.
FIXED = {"国": 0, "英": 1, "社": 2, "理": 3, "保": 4, "数": 5, "音": 6, "美": 7, "技": 8, "家": 9, "総": 10, "道": 11, "学": 10}
DAYS_SHORT = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def available() -> bool:
    return os.path.exists(REGULAR) and os.path.exists(BOLD)


@functools.lru_cache(maxsize=64)
def font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(BOLD if bold else REGULAR, size)


def _w(draw: ImageDraw.ImageDraw, text: str, f) -> int:
    return int(draw.textlength(text, font=f))


def fit(draw, text: str, width: int, size: int, minimum: int = 18, bold: bool = True):
    """The biggest font (down to `minimum`) in which `text` fits `width`."""
    while size > minimum and _w(draw, text, font(size, bold)) > width:
        size -= 2
    return font(size, bold)


def clip(draw, text: str, width: int, f) -> str:
    """`text` shortened with an ellipsis so it fits `width`."""
    if _w(draw, text, f) <= width:
        return text
    while text and _w(draw, text + "…", f) > width:
        text = text[:-1]
    return text + "…"


def wrap(draw, text: str, width: int, f, lines: int) -> list[str]:
    """Break text into at most `lines` lines by pixel width (works for Japanese, which has no spaces)."""
    out, line = [], ""
    for ch in text:
        if _w(draw, line + ch, f) > width and line:
            out.append(line)
            line = ch.lstrip()
            if len(out) == lines:
                break
        else:
            line += ch
    if len(out) < lines and line:
        out.append(line)
    if len(out) == lines and "".join(out) != text.replace("\n", ""):
        out[-1] = clip(draw, out[-1] + "…", width, f) if _w(draw, out[-1] + "…", f) > width else out[-1] + "…"
    return out


def colours(lesson: dict) -> tuple[str, str]:
    key = unicodedata.normalize("NFKC", (lesson.get("subject") or lesson.get("subject_full") or "?"))[:1]
    return PALETTE[FIXED.get(key, sum(ord(c) for c in key) % len(PALETTE))]


def _title(result: dict) -> str:
    return result.get("label") or " ".join(x for x in (result.get("grade"), result.get("klass")) if x) or "Timetable"


def _shown(day: dict) -> list[dict]:
    lessons = list(day.get("lessons") or [])
    while lessons and not lessons[-1].get("subject"):
        lessons.pop()
    return lessons


def _png(image: Image.Image) -> bytes:
    out = io.BytesIO()
    image.save(out, "PNG", optimize=True)
    return out.getvalue()


def _question(draw, cx: int, cy: int, r: int = 17):
    draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=AMBER)
    f = font(int(r * 1.5), True)
    draw.text((cx, cy), "?", font=f, fill="white", anchor="mm")


def _pill(draw, x: int, y: int, text: str, f, fill: str, ink: str, pad: int = 16, height: int = 44) -> int:
    width = _w(draw, text, f) + pad * 2
    draw.rounded_rectangle((x, y, x + width, y + height), radius=height // 2, fill=fill)
    draw.text((x + pad, y + height // 2), text, font=f, fill=ink, anchor="lm")
    return width


def _short_alt(alt) -> bool:
    """Only a real second reading of the subject is worth showing ("or 国"), not the bookkeeping text."""
    alt = str(alt or "").strip()
    return bool(alt) and len(alt) <= 12 and ":" not in alt and "only seen" not in alt.lower()


def render_day(result: dict, day: dict | None, date_text: str) -> bytes | None:
    """One day as a card: a coloured row per lesson with its period number, subject, time and teacher or room."""
    if not available():
        return None
    width, margin, row_h, gap = 980, 34, 108, 14
    lessons = _shown(day) if day else []
    note = (day or {}).get("day_note") or ""
    probe = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    note_h = 64 if note else 0
    body_h = max(1, len(lessons)) * (row_h + gap)
    foot_h = 54
    height = 170 + note_h + body_h + foot_h
    image = Image.new("RGB", (width, height), PAPER)
    d = ImageDraw.Draw(image)

    d.rounded_rectangle((0, 0, width, 150), radius=0, fill=HEAD)
    d.rectangle((0, 140, width, 150), fill=ACCENT)
    d.text((margin, 46), clip(probe, _title(result), width - margin * 2, font(52, True)), font=font(52, True), fill="white", anchor="lm")
    d.text((margin, 105), date_text, font=font(32), fill="#D8DEEF", anchor="lm")

    y = 170
    if note:
        text = clip(probe, note, width - margin * 2 - 140, font(30, True))
        d.rounded_rectangle((margin, y, width - margin, y + 52), radius=16, fill=AMBER_BG, outline=ACCENT, width=2)
        d.text((margin + 18, y + 26), "NOTE", font=font(22, True), fill=AMBER, anchor="lm")
        d.text((margin + 100, y + 26), text, font=font(30, True), fill=INK, anchor="lm")
        y += note_h

    if not lessons:
        d.rounded_rectangle((margin, y, width - margin, y + row_h), radius=24, fill="white", outline=LINE, width=2)
        d.text((width // 2, y + row_h // 2), "No lessons", font=font(44, True), fill=MUTED, anchor="mm")
    anyuncertain = False
    for lesson in lessons:
        soft, strong = colours(lesson)
        blank = not lesson.get("subject")
        d.rounded_rectangle((margin, y, width - margin, y + row_h), radius=24, fill="#F0F1F5" if blank else soft)
        d.rounded_rectangle((margin, y, margin + 14, y + row_h), radius=7, fill=LINE if blank else strong)
        cx, cy = margin + 76, y + row_h // 2
        d.ellipse((cx - 36, cy - 36, cx + 36, cy + 36), fill=LINE if blank else strong)
        d.text((cx, cy), str(lesson.get("period", "")), font=font(40, True), fill="white", anchor="mm")
        times = lesson.get("start") or ""
        if times and lesson.get("end"):
            times += f"–{lesson['end']}"
        right = width - margin - 24
        if lesson.get("unsure"):
            anyuncertain = True
            _question(d, right - 18, y + row_h // 2, 20)
            right -= 56
        if times:
            tf = font(28, True)
            d.text((right, y + row_h // 2), times, font=tf, fill=MUTED, anchor="rm")
            right -= _w(d, times, tf) + 20
        text_x = margin + 140
        name = lesson.get("subject_full") or lesson.get("subject") or "free"
        main = fit(d, name, max(120, right - text_x), 50, 28)
        sub = " · ".join(x for x in ((lesson.get("subject") if lesson.get("subject_full") and lesson.get("subject") != lesson.get("subject_full") else ""),
                                     lesson.get("teacher"), lesson.get("room"), lesson.get("note"),
                                     (f"or {lesson['alt']}" if lesson.get("unsure") and _short_alt(lesson.get("alt")) else "")) if x)
        if blank:
            d.text((text_x, y + row_h // 2), name, font=font(40), fill=MUTED, anchor="lm")
        elif sub:
            d.text((text_x, y + 40), name, font=main, fill=INK, anchor="lm")
            d.text((text_x, y + 82), clip(d, sub, max(120, right - text_x), font(26)), font=font(26), fill=MUTED, anchor="lm")
        else:
            d.text((text_x, y + row_h // 2), name, font=main, fill=INK, anchor="lm")
        y += row_h + gap

    foot = (result.get("week_label") or "")
    if result.get("verified") is False:
        _question(d, margin + 16, height - 28, 14)
        d.text((margin + 42, height - 28), "couldn't confirm this is the right class row, compare with the school picture", font=font(24), fill=AMBER, anchor="lm")
    elif anyuncertain:
        _question(d, margin + 16, height - 28, 14)
        d.text((margin + 42, height - 28), "not sure about this one, check the school picture", font=font(24), fill=MUTED, anchor="lm")
    elif foot:
        d.text((margin, height - 28), clip(d, foot, width - margin * 2, font(24)), font=font(24), fill=MUTED, anchor="lm")
    return _png(image)


def render_week(result: dict, today_weekday: int | None = None) -> bytes | None:
    """The whole week as a grid: a column per weekday (with date and any note), a row per period, every subject colour-coded."""
    if not available():
        return None
    days = [d for d in (result.get("days") or []) if d.get("weekday") is not None]
    if not days:
        return None
    periods = max([len(_shown(d)) for d in days] + [1])
    label_w, cell_w, cell_h, head_h, top_h, gap = 72, 236, 92, 150, 120, 8
    width = label_w + len(days) * (cell_w + gap) + gap + 24
    height = top_h + head_h + periods * (cell_h + gap) + 70
    image = Image.new("RGB", (width, height), PAPER)
    d = ImageDraw.Draw(image)
    d.rectangle((0, 0, width, top_h), fill=HEAD)
    d.rectangle((0, top_h - 8, width, top_h), fill=ACCENT)
    d.text((28, 44), clip(d, _title(result), width - 56, font(48, True)), font=font(48, True), fill="white", anchor="lm")
    if result.get("week_label"):
        d.text((28, 90), clip(d, result["week_label"], width - 56, font(28)), font=font(28), fill="#D8DEEF", anchor="lm")

    anyuncertain = False
    for column, day in enumerate(days):
        x = label_w + gap + column * (cell_w + gap)
        today = today_weekday is not None and day["weekday"] == today_weekday
        d.rounded_rectangle((x, top_h + 14, x + cell_w, top_h + head_h), radius=20, fill=HEAD_TODAY if today else HEAD)
        d.text((x + cell_w // 2, top_h + 46), DAYS_SHORT[day["weekday"]], font=font(40, True), fill="white", anchor="mm")
        d.text((x + cell_w // 2, top_h + 84), day.get("date_label") or "", font=fit(d, day.get("date_label") or " ", cell_w - 20, 28, 18, False), fill="#E6EAF6", anchor="mm")
        if day.get("day_note"):
            for index, line in enumerate(wrap(d, day["day_note"], cell_w - 22, font(22, True), 2)):
                d.text((x + cell_w // 2, top_h + 112 + index * 24), line, font=font(22, True), fill="#FFE3A8", anchor="mm")
        lessons = _shown(day)
        for row in range(periods):
            y = top_h + head_h + gap + row * (cell_h + gap)
            lesson = lessons[row] if row < len(lessons) else None
            if lesson is None or not lesson.get("subject"):
                d.rounded_rectangle((x, y, x + cell_w, y + cell_h), radius=18, fill="#ECEEF4")
                continue
            soft, strong = colours(lesson)
            d.rounded_rectangle((x, y, x + cell_w, y + cell_h), radius=18, fill=soft)
            d.rounded_rectangle((x, y + 14, x + 8, y + cell_h - 14), radius=4, fill=strong)
            short, full = lesson.get("subject") or "", lesson.get("subject_full") or ""
            if full and short and full != short:
                d.text((x + 24, y + 32), clip(d, short, cell_w - 80, font(40, True)), font=font(40, True), fill=INK, anchor="lm")
                d.text((x + 24, y + 70), clip(d, full, cell_w - 44, font(24)), font=font(24), fill=MUTED, anchor="lm")
            else:
                d.text((x + 24, y + cell_h // 2), clip(d, short or full, cell_w - 80, font(40, True)), font=fit(d, short or full, cell_w - 80, 40, 22), fill=INK, anchor="lm")
            if lesson.get("unsure"):
                anyuncertain = True
                _question(d, x + cell_w - 24, y + 24, 14)
    for row in range(periods):
        y = top_h + head_h + gap + row * (cell_h + gap)
        d.ellipse((12, y + cell_h // 2 - 26, 64, y + cell_h // 2 + 26), fill=HEAD)
        d.text((38, y + cell_h // 2), str(row + 1), font=font(30, True), fill="white", anchor="mm")
    if result.get("verified") is False:
        _question(d, 38, height - 34, 14)
        d.text((64, height - 34), "couldn't confirm this is the right class row, compare with the school picture", font=font(24), fill=AMBER, anchor="lm")
    elif anyuncertain:
        _question(d, 38, height - 34, 14)
        d.text((64, height - 34), "= not sure about this one, check the school picture", font=font(24), fill=MUTED, anchor="lm")
    return _png(image)
