"""School timetable from a picture.

The owner posts a picture of the school's timetables (every grade and class, the whole week) in a channel. July reads it
with Gemini's vision, finds the owner's grade and class (set with /timetable set) and keeps that class's week. Each day
he posts that day's lessons in another channel.

Accuracy matters more than speed here, so reading a class takes several steps:
  1. inventory: list every grade/class block in the picture (also used to check what /timetable set accepts);
  2. locate: find the box around the chosen class, with its day and period headers;
  3. crop that box and enlarge it, so small print is big;
  4. read the cropped box twice, walking the table in two different orders;
  5. merge: where the two readings disagree, July keeps one and marks the lesson with a question mark.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import re
import time
from datetime import datetime

import discord
from google.genai import types
from pymongo.errors import DuplicateKeyError

from .config import OWNER_TZ
from .gemini import VisionError

log = logging.getLogger("walle.timetable")

MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_IMAGES_PER_MESSAGE = 3
SCAN_HISTORY = 25
POST_WINDOW_HOURS = 3        # the daily post is skipped if the bot only wakes up this long after the post time
EMOJI = "📚"
UNSURE = "❓"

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
    classes=types.Schema(type=_A, items=_obj(grade=types.Schema(type=_S), klass=types.Schema(type=_S), label=types.Schema(type=_S))),
    days=types.Schema(type=_A, items=types.Schema(type=_S)),
    layout=types.Schema(type=_S),
)
LOCATE_SCHEMA = _obj(found=types.Schema(type=_B), box_2d=types.Schema(type=_A, items=types.Schema(type=_I)), layout=types.Schema(type=_S))
_LESSON = _obj(period=types.Schema(type=_I), start=types.Schema(type=_S), end=types.Schema(type=_S), subject=types.Schema(type=_S),
               teacher=types.Schema(type=_S), room=types.Schema(type=_S), note=types.Schema(type=_S), unsure=types.Schema(type=_B))
READ_SCHEMA = _obj(
    grade=types.Schema(type=_S), klass=types.Schema(type=_S), label=types.Schema(type=_S),
    days=types.Schema(type=_A, items=_obj(weekday=types.Schema(type=_I), day_label=types.Schema(type=_S), lessons=types.Schema(type=_A, items=_LESSON))),
    notes=types.Schema(type=_S),
)

SYSTEM = ("You read school timetable pictures with great care. Copy text exactly as it is printed, in its original language and spelling: "
          "never translate, correct, shorten or guess. If something is unreadable, mark it unsure instead of inventing it. "
          "Never mix up neighbouring rows, columns or classes.")


def _norm(text) -> str:
    return re.sub(r"[\W_]+", "", str(text or "").lower(), flags=re.UNICODE)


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
    return f"{_norm(grade)}|{_norm(klass)}"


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
def _lessons(reading: dict) -> dict[tuple[int, int], dict]:
    found: dict[tuple[int, int], dict] = {}
    labels: dict[int, str] = {}
    for index, day in enumerate(reading.get("days") or []):
        wd = _weekday(day.get("day_label"), day.get("weekday"))
        if wd is None:
            wd = index if index < 7 else None
        if wd is None:
            continue
        labels.setdefault(wd, str(day.get("day_label") or DAYS_EN[wd]).strip())
        for lesson in day.get("lessons") or []:
            try:
                period = int(lesson.get("period"))
            except (TypeError, ValueError):
                continue
            found[(wd, period)] = {**lesson, "period": period, "subject": " ".join(str(lesson.get("subject") or "").split()),
                                   "teacher": " ".join(str(lesson.get("teacher") or "").split()), "room": " ".join(str(lesson.get("room") or "").split()),
                                   "start": str(lesson.get("start") or "").strip(), "end": str(lesson.get("end") or "").strip(),
                                   "note": " ".join(str(lesson.get("note") or "").split()), "unsure": bool(lesson.get("unsure")), "_label": labels[wd]}
    return found


def merge(first: dict, second: dict) -> dict:
    """One week from two readings. Lessons the readings disagree on keep the first reading and are flagged unsure."""
    a, b = _lessons(first), _lessons(second)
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
    for day in days.values():
        day["lessons"].sort(key=lambda l: l["period"])
    first_read = first if first.get("label") or first.get("grade") else second
    return {"grade": str(first_read.get("grade") or ""), "klass": str(first_read.get("klass") or ""), "label": str(first_read.get("label") or ""),
            "days": [days[k] for k in sorted(days)], "unsure_count": flagged, "notes": str(first.get("notes") or "")[:300], "at": time.time()}


# ---------------------------------------------------------------- showing it
def lesson_line(lesson: dict) -> str:
    times = lesson.get("start") or ""
    if times and lesson.get("end"):
        times += f"–{lesson['end']}"
    subject = lesson.get("subject") or "—"
    bits = [f"`{lesson['period']}`" + (f" {times}" if times else ""), f"**{subject}**" if lesson.get("subject") else "—"]
    extra = " · ".join(x for x in (lesson.get("teacher"), lesson.get("room"), lesson.get("note")) if x)
    text = " ".join(bits) + (f" · {extra}" if extra else "")
    if lesson.get("unsure"):
        text += f" {UNSURE}"
    return text


def day_lines(result: dict, weekday: int) -> list[str]:
    for day in result.get("days") or []:
        if day["weekday"] == weekday:
            return [lesson_line(l) for l in day["lessons"]]
    return []


def day_text(result: dict, weekday: int) -> str:
    lines = day_lines(result, weekday)
    return "\n".join(lines) if lines else "No lessons."


def week_text(result: dict) -> str:
    out = []
    for day in result.get("days") or []:
        out.append(f"{DAYS_EN[day['weekday']]}:\n" + "\n".join("  " + lesson_line(l).replace("`", "") for l in day["lessons"]))
    return "\n".join(out) or "No lessons found."


def _title(result: dict) -> str:
    return result.get("label") or " ".join(x for x in (result.get("grade"), result.get("klass")) if x) or "your class"


def embed_week(result: dict, source: str = "") -> discord.Embed:
    e = discord.Embed(title=f"{EMOJI} Timetable · {_title(result)}", color=0xF2B33D)
    for day in result.get("days") or []:
        value = "\n".join(lesson_line(l) for l in day["lessons"]) or "No lessons."
        e.add_field(name=DAYS_EN[day["weekday"]], value=value[:1020], inline=False)
    foot = []
    if result.get("unsure_count"):
        foot.append(f"{UNSURE} = I wasn't sure about {result['unsure_count']} lesson(s), please check the picture")
    if source:
        foot.append(source)
    e.set_footer(text=" · ".join(foot) or "July")
    return e


def embed_day(result: dict, when: datetime, heading: str = "Today") -> discord.Embed:
    lines = day_lines(result, when.weekday())
    e = discord.Embed(title=f"{EMOJI} {heading} · {when.strftime('%A %d %B')}", description="\n".join(lines) or "No lessons. Enjoy!", color=0xF2B33D)
    foot = [_title(result)]
    if any(l.get("unsure") for d in result.get("days") or [] if d["weekday"] == when.weekday() for l in d["lessons"]):
        foot.append(f"{UNSURE} = not sure about this one, check the picture")
    e.set_footer(text=" · ".join(foot))
    return e


# ---------------------------------------------------------------- the feature
class Timetable:
    def __init__(self, bot: discord.Client, collection, voice_provider, channel_id: int, post_channel_id: int, post_hour: int, allowed):
        self.bot, self.db, self._voice_provider = bot, collection, voice_provider
        self.channel_id, self.post_channel_id, self.post_hour = channel_id, post_channel_id, post_hour
        self._allowed = allowed
        self.settings: dict = {}
        self.scans: dict[str, dict] = {}          # "<message id>:<index>" -> scan document, newest first when listed
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None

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
            docs = await self.db.find({"_id": {"$regex": "^scan:"}}).sort("message_id", -1).to_list(length=8)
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

    def match(self, grade: str, klass: str) -> list[tuple[str, dict, dict]]:
        """Scans whose inventory lists this grade and class, newest first, as (scan key, scan, entry)."""
        want = class_key(grade, klass)
        wanted_all = _norm(f"{grade}{klass}")
        found = []
        for key, scan in self._ordered():
            for entry in scan.get("inventory", {}).get("classes", []):
                if class_key(entry.get("grade", ""), entry.get("klass", "")) == want or (
                        wanted_all and wanted_all in (_norm(entry.get("label")), _norm(f"{entry.get('grade', '')}{entry.get('klass', '')}"))):
                    found.append((key, scan, entry))
                    break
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

    async def read_class(self, key: str, scan: dict, entry: dict, force: bool = False) -> dict:
        """Steps 2 to 5 for one class: locate, crop, read twice, merge. Cached after the first time."""
        slot = _hash(class_key(entry.get("grade", ""), entry.get("klass", "")))
        if not force and scan.get("results", {}).get(slot):
            return scan["results"][slot]
        data = await self._download(scan)
        full, mime = await asyncio.to_thread(prepare, data)
        label = entry.get("label") or f"grade {entry.get('grade', '')} class {entry.get('klass', '')}".strip()
        who = f"grade '{entry.get('grade', '')}' class '{entry.get('klass', '')}' (heading: '{entry.get('label', '')}')"
        where = await self.voice.vision_json(
            [types.Part.from_bytes(data=full, mime_type=mime),
             f"Find the timetable of {who}. Return found=true and box_2d = [ymin, xmin, ymax, xmax] on a 0-1000 scale: the smallest rectangle that "
             "contains ALL of that class's lessons for the whole week AND the header cells needed to read them (weekday labels, period numbers, period times). "
             "If its week is split over several places, one rectangle covering them all. Also say in one sentence how its cells are arranged."],
            LOCATE_SCHEMA, SYSTEM)
        box = valid_box(where.get("box_2d")) if where.get("found") else None
        crop, _ = await asyncio.to_thread(prepare, data, box) if box else (full, mime)
        arrangement = str(where.get("layout") or "")[:200]
        rules = (f"Transcribe the timetable of {who} for the WHOLE week. {('Layout: ' + arrangement + '. ') if arrangement else ''}"
                 "The first picture is the whole page for context; the second is that class's area, enlarged. Read the cells of this class only. "
                 "For every weekday that has lessons give day_label (as printed) and weekday (0 = Monday ... 6 = Sunday). For every period row give period (the number), "
                 "start and end times if printed (else empty), subject exactly as printed, teacher and room if printed (else empty), and note for anything else in the cell. "
                 "An empty cell is a lesson with an empty subject. A lesson that spans several periods is repeated for each period with note 'continues'. "
                 "Set unsure=true on anything hard to read. ")
        parts = [types.Part.from_bytes(data=full, mime_type=mime), types.Part.from_bytes(data=crop, mime_type=mime)]
        first, second = await asyncio.gather(
            self.voice.vision_json(parts + [rules + "Go day by day: finish one weekday completely, then the next."], READ_SCHEMA, SYSTEM, temperature=0.0),
            self.voice.vision_json(parts + [rules + "Go period by period: read period 1 across all weekdays, then period 2, and so on, then sort the result into days."],
                                   READ_SCHEMA, SYSTEM, temperature=0.3),
        )
        result = merge(first, second)
        if not result["days"]:
            raise VisionError(f"I found {label} but couldn't read any lessons from it")
        result["grade"], result["klass"] = result["grade"] or entry.get("grade", ""), result["klass"] or entry.get("klass", "")
        result["label"] = result["label"] or entry.get("label", "")
        scan.setdefault("results", {})[slot] = result
        try:
            await self.db.update_one({"_id": scan["_id"]}, {"$set": {f"results.{slot}": result}})
        except Exception as exc:
            log.warning("Could not save a timetable reading (%s)", type(exc).__name__)
        return result

    async def current(self, force: bool = False) -> tuple[dict, str]:
        """The week for the chosen grade and class, read if needed. Raises VisionError with a reason that can be shown."""
        target = self.target
        if target is None:
            only = self.known_classes()
            if len(only) == 1:
                await self.set_class(only[0].get("grade", ""), only[0].get("klass", ""))
                target = self.target
        if target is None:
            raise VisionError("no class is set yet: use /timetable set with your grade and class")
        async with self._lock:
            hits = self.match(*target)
            if not hits:
                if not self.scans:
                    raise VisionError("I haven't seen a timetable picture yet: post it in the timetable channel")
                raise VisionError(f"I couldn't find {' '.join(target).strip()} in the latest picture. I can see: {', '.join(self.class_names()[:12])}")
            key, scan, entry = hits[0]
            result = await self.read_class(key, scan, entry, force=force)
        return result, f"from {scan.get('filename', 'the picture')}"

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
            async with self._lock:
                for index, att in enumerate(pictures):
                    await self._scan_one(message, index, att)
            names = ", ".join(self.class_names()[:15])
            if self.target is None and len(self.known_classes()) == 1:
                await self.set_class(self.known_classes()[0].get("grade", ""), self.known_classes()[0].get("klass", ""))
            if self.target is None:
                await message.channel.send(f"scanned it! i can see: {names}. tell me yours with /timetable set grade class", reference=message,
                                           mention_author=False, allowed_mentions=discord.AllowedMentions.none())
            else:
                result, source = await self.current(force=True)
                await message.channel.send(f"scanned! here is the week for {_title(result)}", embed=embed_week(result, source), reference=message,
                                           mention_author=False, allowed_mentions=discord.AllowedMentions.none())
            try:
                await message.add_reaction("🐒")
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
        asyncio.get_event_loop().create_task(self._drop(message_id))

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
            async for message in channel.history(limit=SCAN_HISTORY):
                if message.author.bot or message.author.id not in self.allowed or not any(is_image(a) for a in message.attachments):
                    continue
                if not any(k.startswith(f"{message.id}:") for k in self.scans):
                    log.info("Scanning the newest timetable picture")
                    await self.handle(message)
                break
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
        intro = None
        if lessons:
            first = lessons[0]
            prompt = (f"It is the start of your owner's school day. They have {len(lessons)} lesson(s) today and the first is {first['subject']}"
                      f"{' at ' + first['start'] if first.get('start') else ''}. Write ONE short cheerful line to send before the timetable. "
                      "Do not list the lessons or repeat the times.")
            try:
                intro = await self.voice.generate(prompt, max_tokens=80, max_chars=200, urgent=True)
            except Exception:
                intro = None
        try:
            await channel.send(intro or None, embed=embed_day(result, now), allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as exc:
            log.warning("Could not post the timetable (HTTP %s)", exc.status)
            return f"couldn't post (HTTP {exc.status})"
        return "posted"
