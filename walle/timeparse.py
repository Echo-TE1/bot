"""One forgiving parser for the times the AI hands to reminder and schedule tools."""
from __future__ import annotations

import re
import time
import unicodedata
from datetime import datetime, timedelta, tzinfo

_FULL = re.compile(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?:[ T]+(.+))?$")
_CLOCK = re.compile(r"^(\d{1,2})(?::(\d{2}))?(?::\d{2})?\s*(am|pm|a\.m\.|p\.m\.)?$", re.I)


def parse_clock(text: str) -> tuple[int, int] | None:
    """'18:00', '6pm', '6:30 PM', '18:00:00' -> (hour, minute)."""
    found = _CLOCK.match(text.strip())
    if not found:
        return None
    hour, minute, meridiem = int(found.group(1)), int(found.group(2) or 0), (found.group(3) or "").lower().replace(".", "")
    if meridiem == "pm" and hour < 12:
        hour += 12
    elif meridiem == "am" and hour == 12:
        hour = 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour, minute


def when_from_args(args: dict, tz: tzinfo, now: float | None = None) -> float | None:
    """Epoch seconds from {'minutes_from_now': n} or {'at': 'YYYY-MM-DD HH:MM'} (also 'T', seconds, am/pm, or just a clock time). None if unusable."""
    now = time.time() if now is None else now
    minutes = args.get("minutes_from_now")
    if minutes not in (None, ""):
        try:
            return now + max(0.0, float(minutes)) * 60
        except (TypeError, ValueError):
            pass
    at = unicodedata.normalize("NFKC", str(args.get("at") or "")).strip().strip("\"'")
    if not at:
        return None
    full = _FULL.match(at)
    if full:
        year, month, day, rest = int(full.group(1)), int(full.group(2)), int(full.group(3)), (full.group(4) or "").strip()
        clock = parse_clock(rest.rstrip("Zz")) if rest else None
        if clock is None:
            return None
        try:
            return datetime(year, month, day, clock[0], clock[1], tzinfo=tz).timestamp()
        except ValueError:
            return None
    clock = parse_clock(at)
    if clock:   # only a time of day: the next time it happens
        local = datetime.fromtimestamp(now, tz)
        target = local.replace(hour=clock[0], minute=clock[1], second=0, microsecond=0)
        if target.timestamp() <= now:
            target += timedelta(days=1)
        return target.timestamp()
    return None
