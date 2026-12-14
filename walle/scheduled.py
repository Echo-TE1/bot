"""Messages July posts in a channel at a chosen time ("post this in #announcements at 6pm").

Kept in MongoDB so they survive restarts. A message is removed from the list before it is sent, so a crash
or an overlapping second instance can never post it twice.
"""
import logging
import time
import uuid
from datetime import datetime

log = logging.getLogger("walle.scheduled")

MAX_PENDING = 30
MAX_CHARS = 1900
MAX_DELAY_DAYS = 366


class Scheduled:
    def __init__(self, collection):
        self.db = collection
        self.items: list[dict] = []   # {"_id", "text", "channel_id", "channel_name", "guild_id", "due", "at"}

    async def load(self):
        try:
            self.items = await self.db.find({}).sort("due", 1).to_list(length=MAX_PENDING * 2)
        except Exception as exc:
            log.warning("Could not load scheduled messages (%s)", type(exc).__name__)

    async def add(self, text: str, channel, due: float) -> str:
        text = str(text or "").strip()
        now = time.time()
        if not text:
            return "What should the message say?"
        if len(text) > MAX_CHARS:
            return f"That message is too long ({len(text)} characters, the limit is {MAX_CHARS})."
        if due <= now - 5:
            return "That time has already passed."
        if due > now + MAX_DELAY_DAYS * 86400:
            return "That's more than a year away; pick something closer."
        if len(self.items) >= MAX_PENDING:
            return "Too many scheduled messages; cancel some first."
        item = {"_id": uuid.uuid4().hex[:10], "text": text, "channel_id": channel.id, "channel_name": channel.name,
                "guild_id": getattr(getattr(channel, "guild", None), "id", 0), "due": due, "at": now}
        try:
            await self.db.insert_one(dict(item))
        except Exception as exc:
            log.warning("Could not save a scheduled message (%s)", type(exc).__name__)
            return "I couldn't save that to my database, so I did not schedule it."
        self.items = sorted(self.items + [item], key=lambda r: r["due"])
        return "Scheduled."

    def upcoming(self, tz, limit: int = 20) -> list[str]:
        out = []
        for item in self.items[:limit]:
            when = datetime.fromtimestamp(item["due"], tz).strftime("%a %b %d %H:%M")
            out.append(f"{when} in #{item['channel_name']} (id {item['_id']}): {item['text'][:60]}")
        return out

    async def cancel(self, query: str) -> str:
        query = " ".join(str(query or "").split()).lower()
        if not query:
            return "Say which scheduled message to cancel."
        hits = [r for r in self.items if query in r["text"].lower() or r["_id"] == query or query == r["channel_name"].lower().lstrip("#")]
        if query in ("all", "everything"):
            hits = list(self.items)
        if not hits:
            return "No scheduled message matches that."
        try:
            for item in hits:
                await self.db.delete_one({"_id": item["_id"]})
        except Exception as exc:
            log.warning("Could not cancel a scheduled message (%s)", type(exc).__name__)
            return "I couldn't reach my database, so nothing was cancelled."
        self.items = [r for r in self.items if r not in hits]
        return f"Cancelled {len(hits)}: " + "; ".join(r["text"][:40] for r in hits[:3])

    async def take_due(self, now: float | None = None) -> list[dict]:
        """Messages whose time has come, removed first so each is posted at most once."""
        now = time.time() if now is None else now
        due = [r for r in self.items if r["due"] <= now]
        if not due:
            return []
        self.items = [r for r in self.items if r["due"] > now]
        try:
            for item in due:
                await self.db.delete_one({"_id": item["_id"]})
        except Exception as exc:
            log.warning("Could not clear a posted scheduled message (%s)", type(exc).__name__)
        return due
