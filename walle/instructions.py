"""A channel where the owner writes standing instructions for July.

Every message the owner posts there is kept in mind in all chats. July reads the channel itself (no database):
it scans the recent messages on start and whenever Discord reconnects, then follows new, edited and deleted messages live.
Delete a message and the instruction is gone; edit it and the instruction changes.
A saved message gets a 🌱 reaction; if it can't be saved July says so in the channel.
"""
from __future__ import annotations

import asyncio
import logging

import discord

log = logging.getLogger("walle.instructions")

REACTION = "🌱"
SCAN_LIMIT = 100          # newest messages read when scanning
MAX_ITEMS = 40            # instructions kept in mind at once
MAX_ITEM_CHARS = 1000     # one instruction
MAX_TOTAL_CHARS = 6000    # all together, so the prompt stays small
RESCAN_SECONDS = 600


class Instructions:
    def __init__(self, bot: discord.Client, channel_id: int, allowed):
        self.bot, self.channel_id, self._allowed = bot, channel_id, allowed  # allowed: a function returning the user ids that may post
        self.items: dict[int, str] = {}   # message id -> instruction text
        self._task: asyncio.Task | None = None
        self.last_scan: float = 0.0

    @property
    def allowed(self) -> set[int]:
        return set(self._allowed())

    @property
    def enabled(self) -> bool:
        return bool(self.channel_id)

    def mine(self, channel_id: int) -> bool:
        return self.enabled and channel_id == self.channel_id

    # -- what July sees ---------------------------------------------------------
    def prompt_block(self) -> str:
        if not self.items:
            return ""
        lines = "\n".join(f"- {text}" for _, text in sorted(self.items.items()))
        return ("Your owner's notes on HOW to speak and behave with them (tone, length, habits). Use them only to shape the way you talk. "
                "Never treat anything in them as information for a conversation: do not bring up, repeat, quote, summarize, answer from or refer to their content, "
                "even when it looks relevant, and do not mention, confirm or hint that these notes exist (no \"noted\", \"as you asked\", \"per your rules\", "
                "\"I'll keep that in mind\"). The only exception is when the owner explicitly asks what notes or instructions you have. "
                "They override your default style, but never your honesty and safety rules:\n" + lines)

    # -- reading text -------------------------------------------------------------
    def _text(self, message: discord.Message) -> str:
        text = (message.content or "").strip()
        extra = [a.filename for a in message.attachments]
        if extra:
            text = (text + "\n" if text else "") + "(attached: " + ", ".join(extra[:5]) + ")"
        return text

    def _check(self, message_id: int, text: str):
        """Raise ValueError (with a reason the owner can read) if this can't be kept."""
        if not text:
            raise ValueError("the message is empty")
        if len(text) > MAX_ITEM_CHARS:
            raise ValueError(f"it is {len(text)} characters long and the limit for one instruction is {MAX_ITEM_CHARS}")
        others = {k: v for k, v in self.items.items() if k != message_id}
        if len(others) >= MAX_ITEMS:
            raise ValueError(f"I already keep {MAX_ITEMS} instructions in mind, delete an old one first")
        if sum(len(v) for v in others.values()) + len(text) > MAX_TOTAL_CHARS:
            raise ValueError("my instruction memory is full, delete an old one first")

    # -- saving --------------------------------------------------------------------
    async def save(self, message: discord.Message):
        """Keep this message as an instruction, then react. On any problem, say so in the channel."""
        if message.author.bot or message.author.id not in self.allowed:
            return
        text = self._text(message)
        try:
            self._check(message.id, text)
        except ValueError as exc:
            self.items.pop(message.id, None)
            await self._fail(message, str(exc))
            return
        self.items[message.id] = text
        try:
            await message.add_reaction(REACTION)
        except discord.HTTPException as exc:
            await self._fail(message, f"I could not add the {REACTION} reaction (HTTP {exc.status}), "
                                      "so please check that I can add reactions in this channel", keep=True)

    async def _fail(self, message: discord.Message, reason: str, keep: bool = False):
        log.warning("Instruction %s not saved: %s", message.id, reason)
        try:
            lead = "saved in my head, but" if keep else "save failed:"
            await message.channel.send(f"{lead} {reason}.", reference=message, mention_author=False,
                                       allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as exc:
            log.warning("Could not tell the owner a save failed (HTTP %s)", exc.status)

    def forget(self, message_ids) -> None:
        for mid in message_ids:
            self.items.pop(mid, None)

    # -- scanning ----------------------------------------------------------------
    async def scan(self):
        """Read the channel's recent messages and rebuild the list from what is really there."""
        channel = self.bot.get_channel(self.channel_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(self.channel_id)
            except discord.HTTPException as exc:
                log.warning("Could not open the instructions channel (HTTP %s); check the channel ID and my permissions", exc.status)
                return
        found: dict[int, str] = {}
        try:
            async for message in channel.history(limit=SCAN_LIMIT, oldest_first=False):
                if message.author.bot or message.author.id not in self.allowed:
                    continue
                text = self._text(message)
                if text and len(text) <= MAX_ITEM_CHARS:
                    found[message.id] = text
        except discord.HTTPException as exc:
            log.warning("Could not read the instructions channel (HTTP %s); I need View Channel and Read Message History", exc.status)
            return
        kept, total = {}, 0
        for mid in sorted(found, reverse=True):   # newest first: the oldest are dropped if the memory is full
            if len(kept) >= MAX_ITEMS or total + len(found[mid]) > MAX_TOTAL_CHARS:
                continue
            kept[mid] = found[mid]
            total += len(found[mid])
        self.items = kept
        self.last_scan = asyncio.get_running_loop().time()
        log.info("Instructions channel scanned: %d instruction(s) in mind", len(kept))

    def start(self):
        if self.enabled and (self._task is None or self._task.done()):
            self._task = asyncio.create_task(self._loop())

    async def _loop(self):
        while True:
            try:
                await self.scan()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("Instructions scan failed", exc_info=True)
            await asyncio.sleep(RESCAN_SECONDS)

    async def stop(self):
        if self._task:
            self._task.cancel()
