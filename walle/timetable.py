"""School timetable from a picture.

The owner posts a picture of the school's timetables (every grade and class, the whole week) in a channel. July reads it
with Gemini's vision, finds the owner's grade and class (set with /timetable set) and keeps that class's week. Each day
he posts that day's lessons in another channel.

Accuracy matters more than speed here, so reading a class takes several steps:
  1. inventory: list every grade/class block in the picture (also used to check what /timetable set accepts);
  2. locate: find the box around the chosen class, with its day and period headers;
  3. crop that box and enlarge it, so small print is big;
  4. read the cropped box twice at the same time, walking the table in two different orders, and check that the class label
     printed on the row really is the chosen class (if not: look again with a wider crop, and warn if it still doesn't match);
  5. merge: where the two readings disagree, a third look at only those cells decides; what it can't settle gets a question mark.
Reading happens in the background (see start_rescan), so a rescan never keeps July from answering.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import re
import time
import unicodedata
from datetime import date, datetime

import discord
from google.genai import types
from pymongo.errors import DuplicateKeyError

from . import timetable_image as ti
from .config import OWNER_TZ
from .gemini import VisionError

log = logging.getLogger("walle.timetable")

MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_IMAGES_PER_MESSAGE = 3
SCAN_HISTORY = 25
POST_WINDOW_HOURS = 3        # the daily post is skipped if the bot only wakes up this long after the post time
EMOJI = "📚"
UNSURE = "❓"
UNVERIFIED = "⚠️ i couldn't confirm this is the right class row, please compare with the picture"

DAYS_EN = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
_DAY_WORDS = {
    **{d.lower(): i for i, d in enumerate(DAYS_EN)}, **{d[:3].lower(): i for i, d in enumerate(DAYS_EN)},
    "tues": 1, "weds": 2, "thur": 3, "thurs": 3,
    "月": 0, "火": 1, "水": 2, "木": 3, "金": 4, "土": 5, "日": 6,
    "월": 0, "화": 1, "수": 2, "목": 3, "금": 4, "토": 5, "일": 6,
}

_S, _I, _B, _A, _O = types.Type.STRING, types.Type.INTEGER, types.Type.BOOLEAN, types.Type.ARRAY, types.Type.OBJECT


def _obj(**props):
    return types.Schema(type=_O, properties={k: v for k, v in props.items()}, required=list(props))


INVENTORY_SCHEMA = _obj(
    title=types.Schema(type=_S),
    classes=types.Schema(type=_A, items=_obj(grade=types.Schema(type=_S), klass=types.Schema(type=_S), label=types.Schema(type=_S))),
    days=types.Schema(type=_A, items=types.Schema(type=_S)),
    layout=types.Schema(type=_S),
)
_BOX = types.Schema(type=_A, items=types.Schema(type=_I))
LOCATE_SCHEMA = _obj(found=types.Schema(type=_B), data_box=_BOX, header_box=_BOX, layout=types.Schema(type=_S), label_seen=types.Schema(type=_S))
_LESSON = _obj(period=types.Schema(type=_I), start=types.Schema(type=_S), end=types.Schema(type=_S), subject=types.Schema(type=_S),
               subject_full=types.Schema(type=_S), teacher=types.Schema(type=_S), room=types.Schema(type=_S), note=types.Schema(type=_S), unsure=types.Schema(type=_B))
READ_SCHEMA = _obj(
    grade=types.Schema(type=_S), klass=types.Schema(type=_S), label=types.Schema(type=_S), row_label=types.Schema(type=_S),
    week_label=types.Schema(type=_S),
    days=types.Schema(type=_A, items=_obj(weekday=types.Schema(type=_I), day_label=types.Schema(type=_S), date_label=types.Schema(type=_S),
                                          day_note=types.Schema(type=_S), lessons=types.Schema(type=_A, items=_LESSON))),
    notes=types.Schema(type=_S),
)

ARBITER_SCHEMA = _obj(cells=types.Schema(type=_A, items=_obj(weekday=types.Schema(type=_I), period=types.Schema(type=_I), subject=types.Schema(type=_S),
                                                             subject_full=types.Schema(type=_S), confident=types.Schema(type=_B))))

SYSTEM = ("You read school timetable pictures with great care. Copy text exactly as it is printed, in its original language and spelling: "
          "never translate, correct, shorten or guess. If something is unreadable, mark it unsure instead of inventing it. "
          "Never mix up neighbouring rows, columns or classes.")


def _norm(text) -> str:
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", str(text or "")).lower(), flags=re.UNICODE)


_KANJI_DIGITS = str.maketrans("一二三四五六七八九", "123456789")


def _part(text) -> str:
    """A grade or class name without its unit word: '1年' and 'Grade 1' and '一' all become '1'; '3組' and 'Class 3' become '3'."""
    s = _norm(text).translate(_KANJI_DIGITS)
    s = re.sub(r"(?:年生|年|組|班|クラス|grade|class|year|form)", "", s)
    return s


def _weekday(label: str, given) -> int | None:
    key = re.sub(r"[^\w]", "", str(label or "").lower(), flags=re.UNICODE)
    for word, number in _DAY_WORDS.items():
        if key == word or (len(word) > 1 and key.startswith(word)):
            return number
    if isinstance(given, int) and 0 <= given <= 6:
        return given
    for word, number in _DAY_WORDS.items():
        if len(word) == 1 and word in str(label or ""):
            return number
    return None


def class_key(grade: str, klass: str) -> str:
    return f"{_part(grade)}|{_part(klass)}"


def _tokens(text) -> list[str]:
    """'2年3組', '2-3', 'Grade 2 Class 3' and '二年三組' all become ['2', '3']."""
    s = unicodedata.normalize("NFKC", str(text or "")).lower().translate(_KANJI_DIGITS)
    s = re.sub(r"年生|年|組|班|クラス|grade|class|year|form|[-‐/・]", " ", s)
    return re.findall(r"\d+|[^\W\d_]+", s)


def label_matches(seen, entry: dict) -> bool:
    """Is the class name printed on the row (`seen`) the chosen class? Nothing printed or nothing to compare counts as a match (can't tell)."""
    got = _tokens(seen)
    grade, klass = _tokens(entry.get("grade", "")), _tokens(entry.get("klass", ""))
    if not got or not (grade or klass):
        return True
    it = iter(got)
    if all(token in it for token in grade + klass):
        return True
    return got == klass or got == grade      # some tables print the grade and the class in separate cells


def expand_box(box, factor: float = 1.3) -> list[int]:
    """The box widened to take in the rows (or columns) just above and below it, so a row picked one off is still inside."""
    ymin, xmin, ymax, xmax = box
    if xmax - xmin >= ymax - ymin:        # a row: grow upwards and downwards
        pad = (ymax - ymin) * factor
        ymin, ymax = ymin - pad, ymax + pad
    else:                                  # a column: grow left and right
        pad = (xmax - xmin) * factor
        xmin, xmax = xmin - pad, xmax + pad
    return [int(max(0, ymin)), int(max(0, xmin)), int(min(1000, ymax)), int(min(1000, xmax))]


def _hash(key: str) -> str:
    return hashlib.md5(key.encode()).hexdigest()[:12]


def is_image(attachment: discord.Attachment) -> bool:
    kind = (attachment.content_type or "").lower()
    return kind.startswith("image/") or attachment.filename.lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".gif"))


# ---------------------------------------------------------------- pictures
def prepare(data: bytes, box=None) -> tuple[bytes, str]:
    """JPEG bytes of the picture (or just the `box`, on the 0-1000 scale), enlarged when it's small and shrunk when it's huge."""
    from PIL import Image, ImageOps
    image = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")
    if box:
        ymin, xmin, ymax, xmax = box
        w, h = image.size
        pad_y, pad_x = (ymax - ymin) * 0.03, (xmax - xmin) * 0.03
        left, top = max(0, (xmin - pad_x) / 1000 * w), max(0, (ymin - pad_y) / 1000 * h)
        right, bottom = min(w, (xmax + pad_x) / 1000 * w), min(h, (ymax + pad_y) / 1000 * h)
        if right - left >= 20 and bottom - top >= 20:
            image = image.crop((int(left), int(top), int(right), int(bottom)))
    longest = max(image.size)
    target = 2400 if box else 3072
    if box and longest < 1800:
        scale = 1800 / longest
        image = image.resize((int(image.width * scale), int(image.height * scale)), Image.LANCZOS)
    elif longest > target:
        scale = target / longest
        image = image.resize((int(image.width * scale), int(image.height * scale)), Image.LANCZOS)
    out = io.BytesIO()
    image.save(out, "JPEG", quality=93)
    return out.getvalue(), "image/jpeg"


def compose(data: bytes, header_box, data_box) -> tuple[bytes, str]:
    """One enlarged picture holding the headers and ONLY the chosen class's cells, with every other class cut away.

    Tables like "days across the top, one row per class" have the headers far from the class's row, so the two areas are cut
    out separately and stacked (or placed side by side for the other orientation).
    """
    from PIL import Image, ImageOps
    image = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")
    w, h = image.size

    def cut(box):
        ymin, xmin, ymax, xmax = box
        py, px = (ymax - ymin) * 0.04, (xmax - xmin) * 0.01
        return image.crop((int(max(0, (xmin - px) / 1000 * w)), int(max(0, (ymin - py) / 1000 * h)),
                           int(min(w, (xmax + px) / 1000 * w)), int(min(h, (ymax + py) / 1000 * h))))

    def overlap(a0, a1, b0, b1):
        return max(0, min(a1, b1) - max(a0, b0)) / max(1, min(a1 - a0, b1 - b0))

    head, body = (header_box, cut(data_box)) if header_box else (None, cut(data_box))
    if head is None:
        pieces, vertical = [body], True
    else:
        top = cut(head)
        if overlap(head[1], head[3], data_box[1], data_box[3]) >= 0.6 and overlap(head[0], head[2], data_box[0], data_box[2]) < 0.5:
            pieces, vertical = ([top, body] if head[0] <= data_box[0] else [body, top]), True
        elif overlap(head[0], head[2], data_box[0], data_box[2]) >= 0.6 and overlap(head[1], head[3], data_box[1], data_box[3]) < 0.5:
            pieces, vertical = ([top, body] if head[1] <= data_box[1] else [body, top]), False
        else:   # overlapping or oddly placed: one rectangle around both
            union = [min(head[0], data_box[0]), min(head[1], data_box[1]), max(head[2], data_box[2]), max(head[3], data_box[3])]
            pieces, vertical = [cut(union)], True
    gap = 14
    if vertical:
        width = max(p.width for p in pieces)
        canvas = Image.new("RGB", (width, sum(p.height for p in pieces) + gap * (len(pieces) - 1)), "white")
        y = 0
        for p in pieces:
            canvas.paste(p, ((width - p.width) // 2, y))
            y += p.height + gap
    else:
        height = max(p.height for p in pieces)
        canvas = Image.new("RGB", (sum(p.width for p in pieces) + gap * (len(pieces) - 1), height), "white")
        x = 0
        for p in pieces:
            canvas.paste(p, (x, (height - p.height) // 2))
            x += p.width + gap
    longest = max(canvas.size)
    if longest < 1800:
        scale = 1800 / longest
        canvas = canvas.resize((int(canvas.width * scale), int(canvas.height * scale)), Image.LANCZOS)
    elif longest > 2800:
        scale = 2800 / longest
        canvas = canvas.resize((int(canvas.width * scale), int(canvas.height * scale)), Image.LANCZOS)
    out = io.BytesIO()
    canvas.save(out, "JPEG", quality=93)
    return out.getvalue(), "image/jpeg"


def valid_box(box) -> list[int] | None:
    try:
        ymin, xmin, ymax, xmax = (int(v) for v in box)
    except (TypeError, ValueError):
        return None
    ymin, xmin, ymax, xmax = (max(0, min(1000, v)) for v in (ymin, xmin, ymax, xmax))
    if ymax - ymin < 30 or xmax - xmin < 30:
        return None
    return [ymin, xmin, ymax, xmax]


# ---------------------------------------------------------------- merging two readings
def _lessons(reading: dict, meta: dict) -> dict[tuple[int, int], dict]:
    found: dict[tuple[int, int], dict] = {}
    labels: dict[int, str] = {}
    meta.clear()
    for index, day in enumerate(reading.get("days") or []):
        wd = _weekday(day.get("day_label"), day.get("weekday"))
        if wd is None:
            wd = index if index < 7 else None
        if wd is None:
            continue
        labels.setdefault(wd, str(day.get("day_label") or DAYS_EN[wd]).strip())
        meta[wd] = {"date_label": " ".join(str(day.get("date_label") or "").split()), "day_note": " ".join(str(day.get("day_note") or "").split())}
        for lesson in day.get("lessons") or []:
            try:
                period = int(lesson.get("period"))
            except (TypeError, ValueError):
                continue
            found[(wd, period)] = {**lesson, "period": period, "subject": " ".join(str(lesson.get("subject") or "").split()),
                                   "subject_full": " ".join(str(lesson.get("subject_full") or "").split()),
                                   "teacher": " ".join(str(lesson.get("teacher") or "").split()), "room": " ".join(str(lesson.get("room") or "").split()),
                                   "start": str(lesson.get("start") or "").strip(), "end": str(lesson.get("end") or "").strip(),
                                   "note": " ".join(str(lesson.get("note") or "").split()), "unsure": bool(lesson.get("unsure")), "_label": labels[wd]}
    return found


def merge(first: dict, second: dict) -> dict:
    """One week from two readings. Lessons the readings disagree on keep the first reading and are flagged unsure."""
    meta_a, meta_b = {}, {}
    a, b = _lessons(first, meta_a), _lessons(second, meta_b)
    days: dict[int, dict] = {}
    flagged = 0
    for key in sorted(set(a) | set(b)):
        wd, period = key
        one, two = a.get(key), b.get(key)
        lesson = dict(one or two)
        if one and two:
            same = _norm(one["subject"]) == _norm(two["subject"])
            if not same:
                lesson["unsure"] = True
                lesson["alt"] = two["subject"]
            for field in ("teacher", "room", "start", "end"):
                if not lesson.get(field) and two.get(field):
                    lesson[field] = two[field]
                elif lesson.get(field) and two.get(field) and _norm(lesson[field]) != _norm(two[field]) and field in ("teacher", "room"):
                    lesson["unsure"] = True
                    lesson["alt"] = lesson.get("alt") or f"{field}: {two[field]}"
        elif (one or two)["subject"]:
            lesson["unsure"] = True      # only one reading saw a lesson here
            lesson["alt"] = lesson.get("alt") or "only seen in one reading"
        if lesson["unsure"]:
            flagged += 1
        day = days.setdefault(wd, {"weekday": wd, "day_label": lesson["_label"], "lessons": []})
        day["lessons"].append({k: v for k, v in lesson.items() if k != "_label"})
    for wd in set(meta_a) | set(meta_b):      # days that have a date or a note but no lessons still count
        days.setdefault(wd, {"weekday": wd, "day_label": DAYS_EN[wd], "lessons": []})
    for wd, day in days.items():
        one, two = meta_a.get(wd, {}), meta_b.get(wd, {})
        day["date_label"] = one.get("date_label") or two.get("date_label") or ""
        day["day_note"] = one.get("day_note") or two.get("day_note") or ""
        day["lessons"].sort(key=lambda l: l["period"])
    first_read = first if first.get("label") or first.get("grade") else second
    return {"grade": str(first_read.get("grade") or ""), "klass": str(first_read.get("klass") or ""), "label": str(first_read.get("label") or ""),
            "days": [days[k] for k in sorted(days)], "unsure_count": flagged, "notes": str(first.get("notes") or "")[:300],
            "week_label": str(first.get("week_label") or second.get("week_label") or "")[:120], "at": time.time()}


# ---------------------------------------------------------------- showing it
_DATE = re.compile(r"(\d{1,2})\s*[月/.\-]\s*(\d{1,2})")


def parse_md(label: str) -> tuple[int, int] | None:
    found = _DATE.search(unicodedata.normalize("NFKC", str(label or "")))
    return (int(found.group(1)), int(found.group(2))) if found else None


def week_range(result: dict) -> str:
    dates = [parse_md(d.get("date_label", "")) for d in result.get("days") or []]
    dates = [d for d in dates if d]
    return f"{dates[0][0]}/{dates[0][1]}–{dates[-1][0]}/{dates[-1][1]}" if dates else ""


def week_gap(result: dict, when) -> int:
    """How many days `when` is from the week this reading covers (0 = inside it). A reading with no printed dates is 'far away'.

    Only month and day are printed, so the year is worked out: a week that runs over New Year (29 Dec - 2 Jan) is handled too.
    """
    marks = [parse_md(d.get("date_label", "")) for d in result.get("days") or []]
    marks = [m for m in marks if m]
    if not marks:
        return 10 ** 6
    today = when.date() if isinstance(when, datetime) else when
    best = 10 ** 6
    for year in (today.year - 1, today.year, today.year + 1):
        dates, y, previous = [], year, 0
        try:
            for month, day in marks:
                if month < previous:
                    y += 1          # the month went back: the week crossed into the next year
                previous = month
                dates.append(date(y, month, day))
        except ValueError:
            continue
        low, high = min(dates), max(dates)
        gap = 0 if low <= today <= high else min(abs((low - today).days), abs((high - today).days))
        best = min(best, gap)
    return best


def day_for(result: dict, when: datetime) -> tuple[dict | None, bool]:
    """(that day's entry, outdated). When the picture prints dates, the date decides, so last week's picture is never shown as today's."""
    days = result.get("days") or []
    dated = [(parse_md(d.get("date_label", "")), d) for d in days]
    if any(md for md, _ in dated):
        for md, d in dated:
            if md == (when.month, when.day):
                return d, False
        return None, True
    return next((d for d in days if d["weekday"] == when.weekday()), None), False


def _shown(day: dict) -> list[dict]:
    """The day's lessons without the empty periods at the end (a day that stops after period 3 shows three lessons)."""
    lessons = list(day.get("lessons") or [])
    while lessons and not lessons[-1].get("subject"):
        lessons.pop()
    return lessons


def lesson_line(lesson: dict) -> str:
    times = lesson.get("start") or ""
    if times and lesson.get("end"):
        times += f"–{lesson['end']}"
    subject = lesson.get("subject") or ""
    full = lesson.get("subject_full") or ""
    name = (f"**{subject}**" + (f" ({full})" if full and _norm(full) != _norm(subject) else "")) if subject else "—"
    extra = " · ".join(x for x in (lesson.get("teacher"), lesson.get("room"), lesson.get("note")) if x)
    text = f"`{lesson['period']}`" + (f" {times}" if times else "") + f" {name}" + (f" · {extra}" if extra else "")
    if lesson.get("unsure"):
        text += f" {UNSURE}"
    return text


def _day_block(day: dict) -> str:
    lines = [lesson_line(l) for l in _shown(day)]
    if day.get("day_note"):
        lines.insert(0, f"📌 {day['day_note']}")
    return "\n".join(lines) if lines else "No lessons."


def day_text(result: dict, weekday: int) -> str:
    day = next((d for d in result.get("days") or [] if d["weekday"] == weekday), None)
    return _day_block(day) if day else "No lessons."


def week_text(result: dict) -> str:
    out = []
    for day in result.get("days") or []:
        out.append(f"{DAYS_EN[day['weekday']]} {day.get('date_label', '')}:\n" + "\n".join("  " + l.replace("`", "") for l in _day_block(day).split("\n")))
    return "\n".join(out) or "No lessons found."


def _title(result: dict) -> str:
    return result.get("label") or " ".join(x for x in (result.get("grade"), result.get("klass")) if x) or "your class"


def embed_week(result: dict, source: str = "") -> discord.Embed:
    e = discord.Embed(title=f"{EMOJI} Timetable · {_title(result)}", description=result.get("week_label") or None, color=0x49365B)
    for day in result.get("days") or []:
        name = DAYS_EN[day["weekday"]] + (f" · {day['date_label']}" if day.get("date_label") else "")
        e.add_field(name=name[:250], value=_day_block(day)[:1020], inline=False)
    foot = []
    if result.get("verified") is False:
        foot.append(UNVERIFIED)
    if result.get("unsure_count"):
        foot.append(f"{UNSURE} = I wasn't sure about {result['unsure_count']} lesson(s), please check the picture")
    if source:
        foot.append(source)
    e.set_footer(text=" · ".join(foot) or "July")
    return e


def embed_day(result: dict, when: datetime, heading: str = "Today") -> discord.Embed:
    day, outdated = day_for(result, when)
    title = f"{EMOJI} {heading} · {when.strftime('%A %d %B')}"
    if outdated:
        e = discord.Embed(title=title, color=0x49365B, description=(
            f"The timetable picture I have is for {week_range(result)} ({result.get('week_label') or 'another week'}), "
            "so I can't tell today's lessons from it. Post this week's picture in the timetable channel."))
        e.set_footer(text=_title(result))
        return e
    e = discord.Embed(title=title, description=_day_block(day) if day else "No lessons. Enjoy!", color=0x49365B)
    foot = [_title(result)]
    if result.get("verified") is False:
        foot.append(UNVERIFIED)
    if day and any(l.get("unsure") for l in _shown(day)):
        foot.append(f"{UNSURE} = not sure about this one, check the picture")
    e.set_footer(text=" · ".join(foot))
    return e


async def pictured(embed: discord.Embed, result: dict, when: datetime | None = None) -> dict:
    """Keyword arguments for send(): an embed holding only the generated picture (no text), a card for the day `when` or the whole
    week when it is None.

    A day card isn't drawn for a picture of another week or for a day without lessons, and the picture needs the bundled font.
    In those cases the text embed is sent instead, so there is always an answer.
    """
    png, name = None, "timetable.png"
    try:
        if when is None:
            png, name = await asyncio.to_thread(ti.render_week, result, datetime.now(OWNER_TZ).weekday()), "timetable-week.png"
        else:
            day, outdated = day_for(result, when)
            if day is not None and not outdated and _shown(day):
                heading = f"{DAYS_EN[day['weekday']]}" + (f" · {day['date_label']}" if day.get("date_label") else f" · {when.strftime('%d %B')}")
                png, name = await asyncio.to_thread(ti.render_day, result, day, heading), f"timetable-{DAYS_EN[day['weekday']].lower()}.png"
    except Exception:
        log.warning("Could not draw the timetable picture", exc_info=True)
        png = None
    if not png:
        return {"embed": embed}
    only = discord.Embed(color=embed.color)
    only.set_image(url=f"attachment://{name}")
    return {"embed": only, "files": [discord.File(io.BytesIO(png), filename=name)]}


# ---------------------------------------------------------------- the feature
class Timetable:
    def __init__(self, bot: discord.Client, collection, voice_provider, channel_id: int, post_channel_id: int, post_hour: int, allowed,
                 understanding_channel_id: int = 0):
        self.bot, self.db, self._voice_provider = bot, collection, voice_provider
        self.channel_id, self.post_channel_id, self.post_hour = channel_id, post_channel_id, post_hour
        self.understanding_channel_id = understanding_channel_id or channel_id   # where July writes what he understood
        self._allowed = allowed
        self.settings: dict = {}
        self.scans: dict[str, dict] = {}          # "<message id>:<index>" -> scan document, newest first when listed
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self._rescan_task: asyncio.Task | None = None

    @property
    def voice(self):
        voice = self._voice_provider()
        if voice is None:
            raise VisionError("my brain isn't connected (no Gemini key)")
        return voice

    @property
    def enabled(self) -> bool:
        return bool(self.channel_id)

    def mine(self, channel_id: int) -> bool:
        return self.enabled and channel_id == self.channel_id

    @property
    def allowed(self) -> set[int]:
        return set(self._allowed())

    # -- state ------------------------------------------------------------------
    async def load(self):
        try:
            self.settings = await self.db.find_one({"_id": "settings"}) or {}
            docs = await self.db.find({"_id": {"$regex": "^scan:"}}).sort("message_id", -1).to_list(length=SCAN_HISTORY)
            self.scans = {d["_id"][5:]: d for d in docs}
        except Exception as exc:
            log.warning("Could not load the timetable (%s)", type(exc).__name__)

    def _ordered(self) -> list[tuple[str, dict]]:
        return sorted(self.scans.items(), key=lambda kv: (kv[1].get("message_id", 0), kv[0]), reverse=True)

    @property
    def target(self) -> tuple[str, str] | None:
        if self.settings.get("grade") or self.settings.get("klass"):
            return str(self.settings.get("grade", "")), str(self.settings.get("klass", ""))
        return None

    def known_classes(self) -> list[dict]:
        seen, out = set(), []
        for _, scan in self._ordered():
            for entry in scan.get("inventory", {}).get("classes", []):
                k = class_key(entry.get("grade", ""), entry.get("klass", ""))
                if k not in seen:
                    seen.add(k)
                    out.append(entry)
        return out

    @staticmethod
    def _entry_in(scan: dict, grade: str, klass: str) -> dict | None:
        want = class_key(grade, klass)
        wanted_all = _norm(f"{grade}{klass}")
        for entry in scan.get("inventory", {}).get("classes", []):
            if class_key(entry.get("grade", ""), entry.get("klass", "")) == want or (
                    wanted_all and wanted_all in (_norm(entry.get("label")), _norm(f"{entry.get('grade', '')}{entry.get('klass', '')}"))):
                return entry
        return None

    def match(self, grade: str, klass: str) -> list[tuple[str, dict, dict]]:
        """Scans whose inventory lists this grade and class, newest first, as (scan key, scan, entry)."""
        found = []
        for key, scan in self._ordered():
            entry = self._entry_in(scan, grade, klass)
            if entry:
                found.append((key, scan, entry))
        return found

    def class_names(self) -> list[str]:
        return [e.get("label") or f"{e.get('grade', '')} {e.get('klass', '')}".strip() for e in self.known_classes()]

    # -- reading ------------------------------------------------------------------
    async def _download(self, scan: dict) -> bytes:
        channel = self.bot.get_channel(self.channel_id) or await self.bot.fetch_channel(self.channel_id)
        try:
            message = await channel.fetch_message(scan["message_id"])
        except discord.NotFound:
            raise VisionError("the timetable picture was deleted from the channel, so please post it again")
        pictures = [a for a in message.attachments if is_image(a)]
        if scan["index"] >= len(pictures):
            raise VisionError("the picture is no longer attached to its message")
        att = pictures[scan["index"]]
        if att.size > MAX_IMAGE_BYTES:
            raise VisionError("the picture is bigger than 20 MB")
        return await att.read()

    async def _scan_one(self, message: discord.Message, index: int, att: discord.Attachment) -> str:
        """Step 1: list every grade/class in the picture and remember it."""
        if att.size > MAX_IMAGE_BYTES:
            raise VisionError(f"{att.filename} is bigger than 20 MB")
        data = await att.read()
        try:
            jpeg, mime = await asyncio.to_thread(prepare, data)
        except Exception:
            raise VisionError(f"{att.filename} could not be opened as a picture")
        prompt = ("This picture shows school timetables: possibly one for every grade and class, each covering the whole week. "
                  "List EVERY grade/class timetable you can find. For each give grade (as printed, e.g. '1', '2年', 'Year 8'), klass (the class as printed, "
                  "e.g. 'A', '3組', '8B'), and label (its heading text exactly as printed). Also list the weekday labels in order as printed, and say in one "
                  "sentence how the tables are laid out. If there is only one timetable and no grade or class is printed, return one entry with empty grade and klass.")
        data_json = await self.voice.vision_json([types.Part.from_bytes(data=jpeg, mime_type=mime), prompt], INVENTORY_SCHEMA, SYSTEM)
        classes = [{"grade": str(c.get("grade") or "").strip(), "klass": str(c.get("klass") or "").strip(), "label": str(c.get("label") or "").strip()}
                   for c in data_json.get("classes") or []][:200]
        if not classes:
            raise VisionError("I couldn't find any timetable in that picture")
        key = f"{message.id}:{index}"
        doc = {"_id": f"scan:{key}", "message_id": message.id, "index": index, "filename": att.filename, "at": time.time(),
               "inventory": {"classes": classes, "days": [str(d) for d in data_json.get("days") or []][:8], "layout": str(data_json.get("layout") or "")[:300]},
               "results": {}}
        self.scans[key] = doc
        try:
            await self.db.replace_one({"_id": doc["_id"]}, doc, upsert=True)
        except Exception as exc:
            log.warning("Could not save the timetable scan (%s)", type(exc).__name__)
        return key

    async def _locate(self, full: bytes, mime: str, who: str, entry: dict) -> dict:
        """Find the class's boxes. If the label printed on the row it picked isn't the class, ask again once, saying what went wrong."""
        hint = ""
        where: dict = {}
        for _ in range(2):
            where = await self.voice.vision_json(
                [types.Part.from_bytes(data=full, mime_type=mime),
                 f"Find the timetable of {who}. Return found=true and two boxes, each [ymin, xmin, ymax, xmax] on a 0-1000 scale. "
                 "data_box: the smallest rectangle holding ONLY that class's lessons for the whole week, INCLUDING the label cell at the start of that row "
                 "(or the heading cell at the top of that column) where the class name is printed, so the name is inside the box. If the class is a row, just that one row "
                 "across all weekdays; if it is a column, just that column; never any other class. "
                 "label_seen: the class name exactly as printed in that label or heading cell. "
                 "header_box: the smallest rectangle holding the header cells needed to read the lessons "
                 "(weekday names, dates, period numbers, period times, and any note printed under a weekday); leave it empty if the headers are inside data_box. "
                 "Also say in one sentence how the table is laid out." + hint],
                LOCATE_SCHEMA, SYSTEM, max_tokens=2500, timeout=50)
            seen = str(where.get("label_seen") or "")
            if not where.get("found") or label_matches(seen, entry):
                return where
            hint = f" Your previous answer was the row labelled '{seen}', which is a different class. Look again and return the row of {who}."
            log.info("Timetable locate picked '%s' instead of the chosen class; asking again", seen)
        return where

    async def _two_readings(self, pictures: list[bytes], mime: str, rules: str) -> tuple[dict, dict]:
        """Two independent readings of the cut-out, done at the same time (the slow part, so never one after the other)."""
        parts = [types.Part.from_bytes(data=p, mime_type=mime) for p in pictures]
        return tuple(await asyncio.gather(
            self.voice.vision_json(parts + [rules + "Go day by day: finish one weekday completely, then the next."], READ_SCHEMA, SYSTEM, temperature=0.0, max_tokens=10000, timeout=90),
            self.voice.vision_json(parts + [rules + "Go period by period: read period 1 across all weekdays, then period 2, and so on, then sort the result into days."],
                                   READ_SCHEMA, SYSTEM, temperature=0.3, max_tokens=10000, timeout=90)))

    async def _arbitrate(self, result: dict, pictures: list[bytes], mime: str, who: str):
        """A third look at the cells the two readings disagree on, or that a reading itself marked hard to read.
        What it is confident about is settled, the rest keeps its question mark."""
        cells = []
        for day in result["days"]:
            for lesson in day["lessons"]:
                if not lesson.get("unsure"):
                    continue
                alt = str(lesson.get("alt") or "")
                if ":" in alt:
                    continue       # a difference in teacher or room, not in the subject
                other = "" if alt.startswith("only seen") else alt
                cells.append((day, lesson, lesson.get("subject") or "", other, bool(alt)))
        if not cells or len(cells) > 24:
            return
        listing = "\n".join(
            (f"- {DAYS_EN[d['weekday']]} {d.get('date_label') or ''} period {l['period']}: reading A says '{a}', reading B says '{b or '(empty)'}'" if disputed else
             f"- {DAYS_EN[d['weekday']]} {d.get('date_label') or ''} period {l['period']}: both readings say '{a or '(empty)'}' but it was marked hard to read")
            for d, l, a, b, disputed in cells)
        try:
            answer = await self.voice.vision_json(
                [types.Part.from_bytes(data=p, mime_type=mime) for p in pictures] + [
                 f"This is the timetable of {who}. Earlier readings are unsure about the cells below. Look at the picture very carefully, zoom in on each cell, "
                 "and tell me what is really printed there (subject exactly as printed, subject_full when it is an abbreviation, empty if the cell is blank). "
                 "Set confident=false if you still can't tell.\n" + listing],
                ARBITER_SCHEMA, SYSTEM, max_tokens=4000, timeout=60)
        except VisionError as exc:
            log.warning("Timetable arbitration skipped: %s", exc)
            return
        by_cell = {(int(c.get("weekday", -1)), int(c.get("period", -1))): c for c in answer.get("cells") or [] if isinstance(c, dict)}
        settled = 0
        for day, lesson, a, b, disputed in cells:
            verdict = by_cell.get((day["weekday"], lesson["period"]))
            if not verdict or not verdict.get("confident"):
                continue
            said = str(verdict.get("subject") or "").strip()
            if disputed and _norm(said) not in (_norm(a), _norm(b)):
                continue       # between two readings the look may only pick one of them, never invent a third
            lesson["subject"] = said
            if verdict.get("subject_full") and not lesson.get("subject_full"):
                lesson["subject_full"] = str(verdict["subject_full"]).strip()
            lesson["unsure"] = False
            lesson.pop("alt", None)
            settled += 1
        result["unsure_count"] = sum(1 for d in result["days"] for l in d["lessons"] if l.get("unsure"))
        log.info("Timetable arbitration settled %s of %s uncertain lessons", settled, len(cells))

    async def read_class(self, key: str, scan: dict, entry: dict, force: bool = False) -> dict:
        """Steps 2 to 5 for one class: locate, crop, read twice, check the row label, settle disagreements. Cached after the first time."""
        slot = _hash(class_key(entry.get("grade", ""), entry.get("klass", "")))
        if not force and scan.get("results", {}).get(slot):
            return scan["results"][slot]
        data = await self._download(scan)
        full, mime = await asyncio.to_thread(prepare, data)
        label = entry.get("label") or f"grade {entry.get('grade', '')} class {entry.get('klass', '')}".strip()
        who = f"grade '{entry.get('grade', '')}' class '{entry.get('klass', '')}' (heading: '{entry.get('label', '')}')"
        where = await self._locate(full, mime, who, entry)
        data_box = valid_box(where.get("data_box")) if where.get("found") else None
        head_box = valid_box(where.get("header_box"))
        cropped = bool(data_box)
        crop = (await asyncio.to_thread(compose, data, head_box, data_box))[0] if cropped else full
        arrangement = str(where.get("layout") or "")[:200]
        rules = (f"Transcribe the timetable of {who} for the WHOLE week. {('Layout: ' + arrangement + '. ') if arrangement else ''}"
                 + ("The picture is cut out for you: the header cells (weekdays, dates, periods) with ONLY this class's cells under them. " if cropped else "The picture is the whole page. ")
                 + "Read only this class's cells; never take cells from another class. Also give row_label: the class name exactly as printed in the label or heading cell of the row "
                 "(or column) you transcribed. For every weekday column give day_label (as printed), weekday (0 = Monday ... 6 = Sunday), "
                 "date_label (the date printed for that day, e.g. '12月14日'), and day_note: any note printed for that day in the header that applies to this class or to everyone "
                 "(for example a cleaning day or a parent meeting for this grade), but ignore notes that name only other grades. Also week_label: the title or week text printed at the top. "
                 "For every period of every weekday give period (the number), start and end times if printed (else empty), subject exactly as printed, "
                 "subject_full: the full name when the print is an abbreviation (for example 数 means 数学, 国 means 国語, 英 means 英語), otherwise empty, "
                 "teacher and room if printed (else empty), and note for anything else in the cell. A blank cell is a lesson with an empty subject. "
                 "A day with no lessons at all (every cell blank or greyed out) still gets its day entry with its date_label and day_note. "
                 "A lesson that spans several periods is repeated for each period with note 'continues'. Set unsure=true on anything hard to read. ")
        first, second = await self._two_readings([crop], mime, rules)    # the cut-out alone: half the data to read, and nothing else on the page to mix up

        def checked(*readings) -> bool | None:
            """True when a reading printed the right class on its row, False when they all printed another one, None when nothing was printed."""
            seen = [str(r.get("row_label") or "").strip() for r in readings]
            seen = [s for s in seen if s]
            if not seen:
                return None
            return any(label_matches(s, entry) for s in seen)

        verified = checked(first, second)
        if verified is False and data_box:
            log.info("Timetable rows read were '%s' / '%s', not the chosen class: reading again with a wider crop", first.get("row_label"), second.get("row_label"))
            crop = (await asyncio.to_thread(compose, data, head_box, expand_box(data_box)))[0]
            first, second = await self._two_readings(
                [crop], mime, rules + f"The cut-out now also shows the neighbouring classes: transcribe ONLY the row whose label is {who}, never the rows above or below it. ")
            verified = checked(first, second)
        result = merge(first, second)
        if not result["days"] and cropped:      # the cut-out missed the header cells: look again with the whole page next to it
            log.info("Timetable cut-out gave no days: reading again with the whole page as well")
            first, second = await self._two_readings([full, crop], mime, rules + "The first picture is the whole page for context, the second the cut-out. ")
            result = merge(first, second)
        if not result["days"]:
            raise VisionError(f"I found {label} but couldn't read any lessons from it")
        if result["unsure_count"]:
            await self._arbitrate(result, [crop], mime, who)
        result["verified"] = verified
        result["grade"], result["klass"] = result["grade"] or entry.get("grade", ""), result["klass"] or entry.get("klass", "")
        result["label"] = result["label"] or entry.get("label", "")
        scan.setdefault("results", {})[slot] = result
        try:
            await self.db.update_one({"_id": scan["_id"]}, {"$set": {f"results.{slot}": result}})
        except Exception as exc:
            log.warning("Could not save a timetable reading (%s)", type(exc).__name__)
        return result

    async def announce(self, result: dict, source: str):
        """Write what July understood for the chosen class (its whole week) in the understanding channel, so it can be checked."""
        try:
            channel = self.bot.get_channel(self.understanding_channel_id) or await self.bot.fetch_channel(self.understanding_channel_id)
            await channel.send(f"here is what i understood for {_title(result)}", **await pictured(embed_week(result, source), result),
                               allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as exc:
            log.warning("Could not post the timetable in the understanding channel (HTTP %s); I need View Channel and Send Messages there", exc.status)

    async def current(self, force: bool = False, announce: bool = True, when: datetime | None = None, scan_key: str | None = None) -> tuple[dict, str]:
        """The week for the chosen grade and class that covers `when` (today by default), read if needed.

        Every picture posted in the channel is kept, so next week's can be posted in advance: the reading whose printed dates cover the
        day wanted is used, and the others wait for their week. `scan_key` reads one particular picture instead.
        Raises VisionError with a reason that can be shown.
        """
        target = self.target
        if target is None:
            only = self.known_classes()
            if len(only) == 1:
                await self.set_class(only[0].get("grade", ""), only[0].get("klass", ""))
                target = self.target
        if target is None:
            raise VisionError("no class is set yet: use /timetable set with your grade and class")
        when = when or datetime.now(OWNER_TZ)

        def lookup():
            if scan_key is not None:
                scan = self.scans.get(scan_key)
                entry = self._entry_in(scan, *target) if scan else None
                if not entry:
                    raise VisionError(f"I couldn't find {' '.join(target).strip()} in that picture")
                return scan_key, scan, entry, _hash(class_key(entry.get("grade", ""), entry.get("klass", "")))
            hits = self.match(*target)
            if not hits:
                if not self.scans:
                    raise VisionError("I haven't seen a timetable picture yet: post it in the timetable channel")
                raise VisionError(f"I couldn't find {' '.join(target).strip()} in the latest picture. I can see: {', '.join(self.class_names()[:12])}")
            best = None       # (gap, hit): the reading closest to the wanted day, the newest picture winning a tie
            for key, scan, entry in hits:
                slot = _hash(class_key(entry.get("grade", ""), entry.get("klass", "")))
                cached = scan.get("results", {}).get(slot)
                if cached:
                    gap = week_gap(cached, when)
                    if best is None or gap < best[0]:
                        best = (gap, key, scan, entry, slot)
            if best:
                return best[1:]
            key, scan, entry = hits[0]
            return key, scan, entry, _hash(class_key(entry.get("grade", ""), entry.get("klass", "")))

        key, scan, entry, slot = lookup()
        cached = scan.get("results", {}).get(slot)
        if cached and not force:      # an answer we already have never waits for a read that is running (a rescan shouldn't keep July silent)
            return cached, f"from {scan.get('filename', 'the picture')}"
        async with self._lock:
            key, scan, entry, slot = lookup()
            fresh = force or not scan.get("results", {}).get(slot)
            result = await self.read_class(key, scan, entry, force=force)
        source = f"from {scan.get('filename', 'the picture')}"
        if fresh and announce:
            await self.announce(result, source)
        return result, source

    @property
    def rescanning(self) -> bool:
        return self._rescan_task is not None and not self._rescan_task.done()

    def start_rescan(self, on_done) -> bool:
        """Read the picture again from scratch WITHOUT making the caller wait: the old reading stays usable meanwhile.

        `on_done(result, source, error)` is awaited when it finishes (result is None and error is set when it failed).
        Returns False when a rescan is already running.
        """
        if self.rescanning:
            return False
        self._rescan_task = asyncio.create_task(self._rescan(on_done))
        return True

    async def _rescan(self, on_done):
        result = source = None
        error = ""
        try:
            result, source = await self.current(force=True)
        except VisionError as exc:
            error = str(exc)
        except Exception as exc:
            log.warning("Timetable rescan crashed (%s)", type(exc).__name__, exc_info=True)
            error = "something went wrong while reading it"
        try:
            await on_done(result, source, error)
        except Exception:
            log.warning("Could not report the finished timetable rescan", exc_info=True)

    async def set_class(self, grade: str, klass: str) -> str:
        grade, klass = " ".join(str(grade or "").split()), " ".join(str(klass or "").split())
        if not grade and not klass:
            raise ValueError("Tell me the grade and the class.")
        if self.scans:
            hits = self.match(grade, klass)
            if not hits:
                raise ValueError(f"I don't see {grade} {klass} in the timetable picture. I can see: {', '.join(self.class_names()[:15]) or 'nothing'}")
            entry = hits[0][2]
            grade, klass = entry.get("grade", grade), entry.get("klass", klass)
            label = entry.get("label") or f"{grade} {klass}".strip()
        else:
            label = f"{grade} {klass}".strip()
        self.settings = {"_id": "settings", "grade": grade, "klass": klass, "label": label}
        try:
            await self.db.replace_one({"_id": "settings"}, self.settings, upsert=True)
        except Exception as exc:
            log.warning("Could not save the timetable class (%s)", type(exc).__name__)
            raise ValueError("I couldn't save that to my database, so nothing changed.")
        return label

    # -- the channel -------------------------------------------------------------
    async def handle(self, message: discord.Message):
        """A picture posted in the timetable channel: scan it, then show the chosen class's week."""
        if message.author.bot or message.author.id not in self.allowed:
            return
        pictures = [a for a in message.attachments if is_image(a)][:MAX_IMAGES_PER_MESSAGE]
        if not pictures:
            return
        try:
            await message.add_reaction("👀")
        except discord.HTTPException:
            pass
        try:
            keys = []
            async with self._lock:
                for index, att in enumerate(pictures):
                    keys.append(await self._scan_one(message, index, att))
            names = ", ".join(self.class_names()[:15])
            if self.target is None and len(self.known_classes()) == 1:
                await self.set_class(self.known_classes()[0].get("grade", ""), self.known_classes()[0].get("klass", ""))
            if self.target is None:
                await message.channel.send(f"scanned it! i can see: {names}. tell me yours with /timetable set grade class", reference=message,
                                           mention_author=False, allowed_mentions=discord.AllowedMentions.none())
            else:
                results = []
                for key in keys:      # each picture is its own week: read the chosen class in all of them and keep every one
                    if self._entry_in(self.scans[key], *self.target):
                        results.append((await self.current(force=True, scan_key=key))[0])
                if not results:
                    raise VisionError(f"I couldn't find {' '.join(self.target).strip()} in that picture")
                where = "" if self.understanding_channel_id == message.channel.id else f" in <#{self.understanding_channel_id}>"
                weeks = ", ".join(filter(None, (week_range(r) for r in results)))
                await message.channel.send(f"scanned! i wrote the whole week for {_title(results[0])}{where}" + (f" ({weeks}). older weeks stay saved and each one is used on its own dates" if weeks and (len(self.scans) > 1) else ""),
                                           reference=message, mention_author=False, allowed_mentions=discord.AllowedMentions.none())
            try:
                await message.add_reaction("🌱")
            except discord.HTTPException:
                pass
        except (VisionError, ValueError) as exc:
            log.warning("Timetable scan failed: %s", exc)
            await self._say(message, f"scan failed: {exc}.")
        except Exception as exc:
            log.warning("Timetable scan crashed", exc_info=True)
            await self._say(message, f"scan failed ({type(exc).__name__}). send the picture again in a minute.")

    async def _say(self, message: discord.Message, text: str):
        try:
            await message.channel.send(text[:1900], reference=message, mention_author=False, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as exc:
            log.warning("Could not report a timetable problem (HTTP %s)", exc.status)

    def forget_message(self, message_id: int):
        for key in [k for k in self.scans if k.startswith(f"{message_id}:")]:
            self.scans.pop(key, None)
        asyncio.get_running_loop().create_task(self._drop(message_id))

    async def _drop(self, message_id: int):
        try:
            await self.db.delete_many({"message_id": message_id})
        except Exception as exc:
            log.warning("Could not drop a timetable scan (%s)", type(exc).__name__)

    async def startup_scan(self):
        """After a restart: reload what's saved, and scan the newest picture in the channel if it isn't known yet."""
        await self.load()
        channel = self.bot.get_channel(self.channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(self.channel_id)
            except discord.HTTPException as exc:
                log.warning("Could not open the timetable channel (HTTP %s); check the ID and my permissions", exc.status)
                return
        try:
            unknown = []
            async for message in channel.history(limit=SCAN_HISTORY):
                if message.author.bot or message.author.id not in self.allowed or not any(is_image(a) for a in message.attachments):
                    continue
                if not any(k.startswith(f"{message.id}:") for k in self.scans):
                    unknown.append(message)
                if len(unknown) >= 3:
                    break
            for message in reversed(unknown):      # oldest first, so the newest picture is the last one read
                log.info("Scanning a timetable picture posted while I was away")
                await self.handle(message)
        except discord.HTTPException as exc:
            log.warning("Could not read the timetable channel (HTTP %s); I need View Channel and Read Message History", exc.status)

    # -- the daily post ------------------------------------------------------------
    def start(self):
        if self.enabled and (self._task is None or self._task.done()):
            self._task = asyncio.create_task(self._loop())

    async def stop(self):
        if self._task:
            self._task.cancel()

    async def _loop(self):
        await asyncio.sleep(20)
        await self.startup_scan()
        while True:
            try:
                await asyncio.sleep(60)
                now = datetime.now(OWNER_TZ)
                if self.post_channel_id and self.post_hour <= now.hour < self.post_hour + POST_WINDOW_HOURS:
                    await self.post_today(now)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("Timetable loop error", exc_info=True)

    async def post_today(self, now: datetime | None = None, force: bool = False) -> str:
        """Post today's lessons in the timetable channel once per day (force = right now, any time). Returns a status line."""
        now = now or datetime.now(OWNER_TZ)
        if not force:
            if self.target is None or not self.scans:
                return "no timetable yet"
            try:
                await self.db.insert_one({"_id": f"post:{now.date().isoformat()}", "at": time.time()})
            except DuplicateKeyError:
                return "already posted today"
            except Exception as exc:
                log.warning("Could not claim today's timetable post (%s)", type(exc).__name__)
                return "database unavailable"
        channel = self.bot.get_channel(self.post_channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(self.post_channel_id)
            except discord.HTTPException as exc:
                return f"couldn't open the post channel (HTTP {exc.status})"
        try:
            result, _ = await self.current()
        except VisionError as exc:
            if not force:
                try:
                    await channel.send(f"{EMOJI} i couldn't read today's timetable: {exc}.", allowed_mentions=discord.AllowedMentions.none())
                except discord.HTTPException:
                    pass
            return str(exc)
        lessons = [l for d in result["days"] if d["weekday"] == now.weekday() for l in d["lessons"] if l.get("subject")]
        if not lessons and now.weekday() >= 5 and not force:
            return "weekend without lessons"
        try:
            await channel.send(**await pictured(embed_day(result, now), result, now), allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as exc:
            log.warning("Could not post the timetable (HTTP %s)", exc.status)
            return f"couldn't post (HTTP {exc.status})"
        return "posted"
