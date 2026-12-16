"""Long-term memory and reminders for July, kept in MongoDB so they survive restarts and redeploys.

Notes are short facts the owner wants remembered ("my main project is a tycoon game"). Reminders fire at a time
and are delivered by the companion's background loop. Everything is cached in memory, so building a prompt never
waits on the database.
"""

import logging
import re
import time
import uuid
from datetime import datetime

log = logging.getLogger("walle.memory")

MAX_NOTES = 60
MAX_NOTE_CHARS = 220
MAX_REMINDERS = 40
MAX_REMINDER_CHARS = 200
MAX_DELAY_DAYS = 366


class Memory:
    def __init__(self, notes_collection, reminders_collection):
        self.notes_db = notes_collection
        self.reminders_db = reminders_collection
        self.notes: list[dict] = []        # {"_id", "text", "at"}
        self.reminders: list[dict] = []    # {"_id", "text", "due", "at"}; only pending ones
        self.last_reminder_text = ""        # the newest reminder set or delivered, so "remind me that again" has something to point at

    async def load(self):
        try:
            self.notes = await self.notes_db.find({}).sort("at", 1).to_list(length=MAX_NOTES * 2)
            self.reminders = await self.reminders_db.find({"done": {"$ne": True}}).sort("due", 1).to_list(length=MAX_REMINDERS * 2)
        except Exception as exc:
            log.warning("Could not load memory (%s)", type(exc).__name__)

    # --- notes -------------------------------------------------------------------

    async def remember(self, text: str) -> str:
        text = " ".join(str(text or "").split())[:MAX_NOTE_CHARS]
        if len(text) < 3:
            return "Nothing to remember."
        lowered = text.lower()
        for note in self.notes:
            if note["text"].lower() == lowered:
                return "Already remembered."
        note = {"_id": uuid.uuid4().hex[:10], "text": text, "at": time.time()}
        self.notes.append(note)
        dropped = self.notes[:-MAX_NOTES]
        self.notes = self.notes[-MAX_NOTES:]
        try:
            await self.notes_db.insert_one(dict(note))
            for old in dropped:  # the oldest note makes room for the newest
                await self.notes_db.delete_one({"_id": old["_id"]})
        except Exception as exc:
            log.warning("Could not save a memory note (%s)", type(exc).__name__)
        return "Remembered."

    async def forget(self, query: str) -> str:
        query = " ".join(str(query or "").split()).lower()
        if not query:
            return "Say what to forget."
        hits = [n for n in self.notes if query in n["text"].lower() or n["_id"] == query]
        if not hits:
            return "I don't have a note matching that."
        self.notes = [n for n in self.notes if n not in hits]
        try:
            for note in hits:
                await self.notes_db.delete_one({"_id": note["_id"]})
        except Exception as exc:
            log.warning("Could not delete a memory note (%s)", type(exc).__name__)
        return f"Forgot {len(hits)} note{'s' if len(hits) != 1 else ''}: " + "; ".join(n["text"][:60] for n in hits[:3])

    def notes_block(self) -> str:
        return "\n".join(f"- {n['text']}" for n in self.notes)

    # --- reminders ---------------------------------------------------------------

    VAGUE_REMINDER = re.compile(r"^(?:(?:remind(?:er)?|do|set)\s+)?(?:me\s+)?(?:that|it|this|the same|same|again|that one|the same thing)(?:\s+(?:again|one|too|later))?[.!?]*$", re.I)

    async def add_reminder(self, text: str, due: float) -> str:
        text = " ".join(str(text or "").split())[:MAX_REMINDER_CHARS]
        now = time.time()
        if self.VAGUE_REMINDER.match(text) and self.last_reminder_text:
            text = self.last_reminder_text   # "remind me that again" means the reminder that just went off, not the words "that again"
        if len(text) < 2 or self.VAGUE_REMINDER.match(text):
            return "What should the reminder say?"
        for r in self.reminders:
            if r["text"].lower() == text.lower() and now - r.get("at", 0) < 90:
                return "Reminder set."   # the same request twice in a row (the AI called the tool twice) must not make two
        if due <= now - 5:
            return "That time has already passed."
        if due > now + MAX_DELAY_DAYS * 86400:
            return "That's more than a year away; pick something closer."
        if len(self.reminders) >= MAX_REMINDERS:
            return "Too many reminders pending; cancel some first."
        self.last_reminder_text = text
        item = {"_id": uuid.uuid4().hex[:10], "text": text, "due": due, "at": now}
        self.reminders = sorted(self.reminders + [item], key=lambda r: r["due"])
        try:
            await self.reminders_db.insert_one(dict(item))
        except Exception as exc:
            log.warning("Could not save a reminder (%s)", type(exc).__name__)
        return "Reminder set."

    async def cancel_reminder(self, query: str) -> str:
        query = " ".join(str(query or "").split()).lower()
        if not query:
            return "Say which reminder to cancel."
        hits = [r for r in self.reminders if query in r["text"].lower() or r["_id"] == query]
        if query in ("all", "everything"):
            hits = list(self.reminders)
        if not hits:
            return "No pending reminder matches that."
        self.reminders = [r for r in self.reminders if r not in hits]
        try:
            for item in hits:
                await self.reminders_db.delete_one({"_id": item["_id"]})
        except Exception as exc:
            log.warning("Could not cancel a reminder (%s)", type(exc).__name__)
        return f"Cancelled {len(hits)}: " + "; ".join(r["text"][:50] for r in hits[:3])

    def upcoming(self, tz, limit: int = 8) -> list[str]:
        out = []
        for item in self.reminders[:limit]:
            when = datetime.fromtimestamp(item["due"], tz).strftime("%a %b %d %H:%M")
            out.append(f"{when} — {item['text']}")
        return out

    async def take_due(self, now: float | None = None) -> list[dict]:
        """Reminders whose time has come. They're removed first, so a crash can't make one fire twice."""
        now = time.time() if now is None else now
        due = [r for r in self.reminders if r["due"] <= now]
        if not due:
            return []
        self.reminders = [r for r in self.reminders if r["due"] > now]
        self.last_reminder_text = due[-1]["text"]
        try:
            for item in due:
                await self.reminders_db.delete_one({"_id": item["_id"]})
        except Exception as exc:
            log.warning("Could not clear a delivered reminder (%s)", type(exc).__name__)
        return due
