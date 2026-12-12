"""Copies WARNING and ERROR log lines (the ones in Render's log) into a Discord channel.

Lines are collected from the moment the handler is installed (even before login), batched, de-duplicated and sent a
few at a time, so a burst of errors can't flood the channel or the Discord rate limit. Sending never logs back into
the relay, and a failure to send just keeps the lines for the next try.
"""

import asyncio
import collections
import logging
import time
from datetime import datetime, timezone

import discord

log = logging.getLogger("walle.logrelay")

SEND_EVERY = 8          # seconds between messages, at most
MAX_PENDING = 200       # lines kept while Discord is unreachable; the oldest are dropped
MAX_LINE = 700          # characters per log line
MAX_MESSAGE = 1850      # characters per Discord message (limit is 2000)
IGNORED = (             # (logger prefix, text) pairs that are noise or would feed back into the relay
    ("discord.http", "rate limited"),
    ("discord.gateway", "rate limited"),
)


class _Handler(logging.Handler):
    def __init__(self, relay: "LogRelay"):
        super().__init__(level=logging.WARNING)
        self.relay = relay

    def emit(self, record: logging.LogRecord):
        try:
            if record.name.startswith("walle.logrelay") or self.relay.sending:
                return
            text = record.getMessage()
            if any(record.name.startswith(prefix) and needle in text for prefix, needle in IGNORED):
                return
            if record.exc_info:
                text += "\n" + logging.Formatter().formatException(record.exc_info).strip().splitlines()[-1]
            self.relay.add(record.levelname, record.name, text, record.created)
        except Exception:
            pass  # a logging handler must never raise


class LogRelay:
    def __init__(self, bot: discord.Client, channel_id: int, instance: str = ""):
        self.bot = bot
        self.channel_id = channel_id
        self.instance = instance
        self.sending = False
        self._lines: collections.deque = collections.deque(maxlen=MAX_PENDING)
        self._dropped = 0
        self._task: asyncio.Task | None = None
        self._handler = _Handler(self)

    def install(self):
        """Start collecting. Safe to call before the bot is logged in."""
        logging.getLogger().addHandler(self._handler)

    def add(self, level: str, name: str, text: str, created: float):
        if len(self._lines) == self._lines.maxlen:
            self._dropped += 1
        self._lines.append((level, name, text[:MAX_LINE], created))

    def start(self):
        """Begin sending (call from on_ready; calling it again after a reconnect does nothing)."""
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self._run())

    def _take_batch(self, taken: list) -> str:
        """Pull lines off the queue into one message body, merging repeats ("x3"). `taken` collects them for a retry."""
        merged: list[list] = []
        while self._lines:
            level, name, text, created = self._lines[0]
            stamp = datetime.fromtimestamp(created, timezone.utc).strftime("%H:%M:%S")
            if merged and merged[-1][0] == (level, name, text):
                merged[-1][1] += 1
                taken.append(self._lines.popleft())
                continue
            line = f"{stamp} {level} {name}: {text}"
            size = sum(len(m[2]) + 1 for m in merged)
            if merged and size + len(line) > MAX_MESSAGE:
                break
            merged.append([(level, name, text), 1, line])
            taken.append(self._lines.popleft())
        out = "\n".join(line + (f"  (x{count})" if count > 1 else "") for _, count, line in merged)
        if self._dropped:
            out = f"... {self._dropped} older line(s) dropped\n" + out
            self._dropped = 0
        return out[:MAX_MESSAGE]

    async def _run(self):
        delay = SEND_EVERY
        while True:
            await asyncio.sleep(delay)
            if not self._lines or not self.bot.is_ready():
                continue
            taken: list = []
            body = self._take_batch(taken)
            if not body:
                continue
            self.sending = True
            try:
                channel = self.bot.get_channel(self.channel_id) or await self.bot.fetch_channel(self.channel_id)
                suffix = f"\n`instance {self.instance}`" if self.instance else ""
                await channel.send(f"```\n{body}\n```{suffix}", allowed_mentions=discord.AllowedMentions.none())
                delay = SEND_EVERY
            except asyncio.CancelledError:
                raise
            except Exception:
                # Keep the lines for the next attempt (bounded by MAX_PENDING). Not logged: that would feed back.
                self._lines.extendleft(reversed(taken))
                delay = min(delay * 2, 300)
            finally:
                self.sending = False
