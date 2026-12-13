"""July stays in one voice channel (and sits there, silent) so the owner can find him in it.

Needs the PyNaCl and davey packages (Discord voice). Off unless WALLE_VOICE_CHANNEL_ID is set. Every failure is
logged and retried with a growing delay; none of it can affect the bot's login or the rest of July.
"""

import asyncio
import logging
import time

import discord

log = logging.getLogger("walle.voice")

CHECK_EVERY = 30        # seconds between "am I still in the channel?" checks
MAX_BACKOFF = 600       # longest wait after repeated failed joins


class VoicePresence:
    def __init__(self, walle):
        self.walle = walle
        self.bot = walle.bot
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._failures = 0
        self._next_try = 0.0
        self._last_error = ""

    @property
    def channel_id(self) -> int:
        return self.walle.config.voice_channel_id

    @property
    def enabled(self) -> bool:
        return bool(self.channel_id) and self.walle.enabled

    def start(self):
        if self.enabled and (self._task is None or self._task.done()):
            self._task = asyncio.create_task(self._keep())

    async def stop(self):
        if self._task:
            self._task.cancel()
            self._task = None
        for client in list(self.bot.voice_clients):
            try:
                await client.disconnect(force=True)
            except Exception:
                pass

    async def _keep(self):
        while True:
            try:
                if time.monotonic() >= self._next_try:
                    await self.ensure_connected()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("Voice keep-alive failed", exc_info=True)
            await asyncio.sleep(CHECK_EVERY)

    def _failed(self, exc: Exception):
        self._failures += 1
        self._next_try = time.monotonic() + min(MAX_BACKOFF, 15 * 2 ** min(self._failures, 6))
        message = f"{type(exc).__name__}: {exc}"[:200]
        if message != self._last_error or self._failures % 10 == 0:  # don't repeat the same line every retry
            self._last_error = message
            log.warning("Could not join the voice channel (%s); trying again in %ss", message,
                        int(self._next_try - time.monotonic()))

    async def ensure_connected(self) -> discord.VoiceClient | None:
        """Join (or rejoin / move back to) the voice channel. Returns the client, or None if it can't."""
        async with self._lock:
            channel = self.bot.get_channel(self.channel_id)
            if channel is None:
                try:
                    channel = await self.bot.fetch_channel(self.channel_id)
                except discord.HTTPException as exc:
                    self._failed(exc)
                    return None
            if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
                self._failed(ValueError("WALLE_VOICE_CHANNEL_ID is not a voice channel"))
                return None
            client = channel.guild.voice_client
            try:
                if client is not None and client.is_connected():
                    if client.channel.id != channel.id:
                        await client.move_to(channel)
                    self._failures = 0
                    return client
                if client is not None:
                    await client.disconnect(force=True)
                client = await channel.connect(timeout=30, reconnect=True, self_deaf=True)
            except Exception as exc:
                self._failed(exc)
                return None
            if self._failures:
                log.info("Joined the voice channel after %s failed attempt(s)", self._failures)
            else:
                log.info("Joined voice channel %s", channel.name)
            self._failures = 0
            return client

    def is_voice_chat(self, channel_id: int) -> bool:
        """The voice channel's own text chat counts as a private chat with the owner."""
        return self.enabled and channel_id == self.channel_id
