"""R2-B0 stays in one voice channel and greets the owner out loud when they join.

Needs the PyNaCl and davey packages (Discord voice), and an ffmpeg binary (imageio-ffmpeg ships one, so no system
packages are required). Off unless WALLE_VOICE_CHANNEL_ID is set. Every failure is logged and retried with a growing
delay; none of it can affect the bot's login or the rest of R2-B0.
"""

import asyncio
import io
import logging
import re
import shutil
import time

import discord

log = logging.getLogger("walle.voice")

CHECK_EVERY = 30        # seconds between "am I still in the channel?" checks
MAX_BACKOFF = 600       # longest wait after repeated failed joins
MAX_SPOKEN_SECONDS = 45


def _ffmpeg() -> str:
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return shutil.which("ffmpeg") or "ffmpeg"


class VoicePresence:
    def __init__(self, walle):
        self.walle = walle
        self.bot = walle.bot
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._playing = False
        self._failures = 0
        self._next_try = 0.0
        self._last_greeting: float | None = None  # monotonic time of the last greeting
        self._last_error = ""
        self._speak_lock = asyncio.Lock()  # one thing is said at a time
        self._queued = 0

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

    # --- speaking ----------------------------------------------------------------

    def is_voice_chat(self, channel_id: int) -> bool:
        """The voice channel's own text chat: the owner can type to R2-B0 there and hear the answer."""
        return self.enabled and channel_id == self.channel_id

    def owner_in_channel(self) -> bool:
        channel = self.bot.get_channel(self.channel_id)
        states = getattr(channel, "voice_states", None) or {}
        return self.walle.owner_id in states

    @staticmethod
    def spoken_text(text: str) -> str:
        """Strip what sounds wrong read aloud: links, markdown, emoji, mentions."""
        text = re.sub(r"https?://\S+", " ", text)
        text = re.sub(r"<[@#!&:][^>]*>", " ", text)
        text = re.sub(r"[*_`~|>#]", "", text)
        text = re.sub(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F]", "", text)
        return re.sub(r"\s+", " ", text).strip()[:600]

    async def say(self, text: str):
        """Speak `text` in the voice channel. Never raises; drops the line if two are already waiting."""
        text = self.spoken_text(text)
        if not text or not self.enabled or self.walle.voice is None or self._queued >= 2:
            return
        self._queued += 1
        try:
            async with self._speak_lock:
                client = await self.ensure_connected()
                if client is None:
                    return
                speech = await self.walle.voice.speak(text, self.walle.config.tts_model, self.walle.config.tts_voice)
                if speech is not None:
                    await self._play(client, *speech)
        except Exception:
            log.warning("Could not speak", exc_info=True)
        finally:
            self._queued -= 1

    def say_soon(self, text: str):
        asyncio.create_task(self.say(text))

    # --- greeting ----------------------------------------------------------------

    async def on_state(self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
        if not self.enabled:
            return
        if self.bot.user and member.id == self.bot.user.id:
            if after.channel is None:  # kicked or disconnected: come back on the next check
                self._next_try = 0.0
            return
        if member.id != self.walle.owner_id or after.channel is None or after.channel.id != self.channel_id:
            return
        if before.channel is not None and before.channel.id == self.channel_id:
            return  # mute / deafen / camera changes inside the channel
        now = time.monotonic()
        if self._playing or (self._last_greeting is not None
                             and now - self._last_greeting < self.walle.config.voice_greet_cooldown):
            return
        self._last_greeting = now
        asyncio.create_task(self._greet())

    async def _greet(self):
        try:
            walle = self.walle
            if walle.voice is None or not walle.voice.available():
                return
            line = await walle.voice.generate(walle._wrap(
                "Your owner just joined your voice channel. Greet them out loud in one short, warm, in-character sentence "
                "(under 25 words). It will be spoken aloud: no emojis, markdown, asterisks or sound effects."
            ), max_tokens=120)
            if line:
                await self.say(line)
        except Exception:
            log.warning("Voice greeting failed", exc_info=True)

    async def _play(self, client: discord.VoiceClient, pcm: bytes, rate: int):
        if self._playing or not client.is_connected() or client.is_playing():
            return
        if len(pcm) > rate * 2 * MAX_SPOKEN_SECONDS:
            pcm = pcm[: rate * 2 * MAX_SPOKEN_SECONDS]
        loop = asyncio.get_running_loop()
        done = asyncio.Event()
        source = discord.FFmpegOpusAudio(
            io.BytesIO(pcm), executable=_ffmpeg(), pipe=True, bitrate=64,
            before_options=f"-f s16le -ar {rate} -ac 1",
        )
        self._playing = True
        try:
            client.play(source, after=lambda error: loop.call_soon_threadsafe(done.set))
            await asyncio.wait_for(done.wait(), timeout=MAX_SPOKEN_SECONDS + 15)
        except asyncio.TimeoutError:
            client.stop()
        finally:
            self._playing = False
