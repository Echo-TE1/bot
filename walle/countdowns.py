"""Countdowns the owner sets ("winter break is in 7 days"): July counts the days down and mentions them in the morning briefing."""
from __future__ import annotations

import logging
import re
import time
import uuid
from datetime import date, datetime, timedelta

log = logging.getLogger("walle.countdowns")

MAX_COUNTDOWNS = 12
MAX_NAME = 40


def target_day(args: dict, today: date) -> date | None:
    """The day a countdown ends: `days_from_now`, or `date` as YYYY-MM-DD, MM-DD or M/D (the next time that day comes)."""
    days = args.get("days_from_now")
    if days not in (None, ""):
        try:
            number = int(float(days))
        except (TypeError, ValueError):
            return None
        return today + timedelta(days=number) if 0 <= number <= 3650 else None
    text = str(args.get("date") or "").strip().replace("/", "-").replace(".", "-")
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        pass
    match = re.fullmatch(r"(\d{1,2})-(\d{1,2})", text)
    if match:
        month, day = int(match[1]), int(match[2])
        for year in (today.year, today.year + 1):
            try:
                found = date(year, month, day)
            except ValueError:
                return None
            if found >= today:
                return found
    return None


def days_left(end: date, today: date) -> int:
    return (end - today).days


def phrase(left: int) -> str:
    if left == 0:
        return "today!"
    if left == 1:
        return "tomorrow"
    return f"{left} days left"


class Countdowns:
    def __init__(self, collection):
        self.db = collection
        self.items: list[dict] = []   # {"_id", "name", "date" (YYYY-MM-DD), "at"}

    async def load(self):
        try:
            self.items = await self.db.find({}).sort("date", 1).to_list(length=MAX_COUNTDOWNS * 2)
        except Exception as exc:
            log.warning("Could not load countdowns (%s)", type(exc).__name__)

    def _match(self, name: str) -> dict | None:
        name = " ".join(str(name or "").split()).lower()
        return next((c for c in self.items if c["name"].lower() == name), None)

    async def add(self, name: str, end: date, today: date) -> str:
        name = " ".join(str(name or "").split())[:MAX_NAME]
        if len(name) < 2:
            return "What is the countdown for?"
        if end < today:
            return "That day has already passed."
        existing = self._match(name)
        if existing is None and len(self.items) >= MAX_COUNTDOWNS:
            return "Too many countdowns; remove one first."
        try:
            if existing is not None:
                existing["date"] = end.isoformat()
                await self.db.update_one({"_id": existing["_id"]}, {"$set": {"date": end.isoformat()}})
            else:
                item = {"_id": uuid.uuid4().hex[:10], "name": name, "date": end.isoformat(), "at": time.time()}
                await self.db.insert_one(dict(item))
                self.items.append(item)
        except Exception as exc:
            log.warning("Could not save a countdown (%s)", type(exc).__name__)
            return "I couldn't save that to my database, so I did not set it."
        self.items.sort(key=lambda c: c["date"])
        left = days_left(end, today)
        return f"Countdown set: {name} on {end.isoformat()} ({phrase(left)})."

    async def remove(self, query: str) -> str:
        query = " ".join(str(query or "").split()).lower()
        if not query:
            return "Say which countdown to remove."
        hits = list(self.items) if query == "all" else [c for c in self.items if query in c["name"].lower()]
        if not hits:
            return "No countdown matches that."
        try:
            for c in hits:
                await self.db.delete_one({"_id": c["_id"]})
        except Exception as exc:
            log.warning("Could not remove a countdown (%s)", type(exc).__name__)
            return "I couldn't remove that from my database."
        self.items = [c for c in self.items if c not in hits]
        return "Removed: " + ", ".join(c["name"] for c in hits) + "."

    async def purge(self, today: date):
        """Countdowns end on their day; the next day they are dropped."""
        old = [c for c in self.items if date.fromisoformat(c["date"]) < today]
        if not old:
            return
        self.items = [c for c in self.items if c not in old]
        for c in old:
            try:
                await self.db.delete_one({"_id": c["_id"]})
            except Exception as exc:
                log.warning("Could not clear a finished countdown (%s)", type(exc).__name__)

    def lines(self, today: date) -> list[str]:
        out = []
        for c in sorted(self.items, key=lambda c: c["date"]):
            left = days_left(date.fromisoformat(c["date"]), today)
            if left >= 0:
                out.append(f"{c['name']}: {phrase(left)}")
        return out
