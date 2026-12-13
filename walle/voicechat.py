"""R2-B0 stays in one voice channel and greets the owner out loud when they join.

Needs the PyNaCl and davey packages (Discord voice), and an ffmpeg binary (imageio-ffmpeg ships one, so no system
packages are required). Off unless WALLE_VOICE_CHANNEL_ID is set. Every failure is logged and retried with a growing
delay; none of it can affect the bot's login or the rest of R2-B0.
"""

import asyncio
import audioop
import io
import logging
import queue
import re
import shutil
import time

import discord

log = logging.getLogger("walle.voice")

CHECK_EVERY = 30        # seconds between "am I still in the channel?" checks
MAX_BACKOFF = 600       # longest wait after repeated failed joins
MAX_SPOKEN_SECONDS = 45
OGG_LOW_LATENCY = "-page_duration 20000 -flush_packets 1"  # ffmpeg otherwise holds back ~1 s of audio before the first packet
PREBUFFER_SECONDS = 0.4  # start playing once this much audio has arrived, so it doesn't stutter


_dave_patched = False


def install_dave_diagnostics():
    """discord.py swallows errors while joining the end-to-end encryption group (it just restarts the handshake,
    silently). Log them, so a handshake that never completes shows up with its real reason."""
    global _dave_patched
    if _dave_patched:
        return
    _dave_patched = True
    try:
        from discord.voice_state import VoiceConnectionState
        original = VoiceConnectionState._recover_from_invalid_commit

        async def recover(self, transition_id):
            log.warning("DAVE handshake failed for transition %s; restarting it", transition_id, exc_info=True)
            return await original(self, transition_id)

        VoiceConnectionState._recover_from_invalid_commit = recover
    except Exception:
        log.warning("Could not install the DAVE diagnostics", exc_info=True)


class _OpusSource(discord.FFmpegOpusAudio):
    """FFmpegOpusAudio that doesn't send the Ogg stream's OpusHead/OpusTags header packets as if they were audio."""

    def read(self) -> bytes:
        data = super().read()
        while data[:8] in (b"OpusHead", b"OpusTags"):
            data = super().read()
        return data


class _PCMPipe:
    """File-like object ffmpeg reads from while Gemini is still producing audio. read() blocks until data or the end."""

    def __init__(self):
        self._queue: queue.Queue = queue.Queue()
        self._buffer = b""
        self._done = False

    def feed(self, data: bytes):
        self._queue.put(data)

    def finish(self):
        self._queue.put(None)

    def read(self, size: int = -1) -> bytes:
        while not self._buffer and not self._done:
            try:
                item = self._queue.get(timeout=60)
            except queue.Empty:
                item = None
            if item is None:
                self._done = True
            else:
                self._buffer += item
        if size is None or size < 0:
            out, self._buffer = self._buffer, b""
        else:
            out, self._buffer = self._buffer[:size], self._buffer[size:]
        return out

    def close(self):
        pass


def _ffmpeg() -> str:
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return shutil.which("ffmpeg") or "ffmpeg"


class VoicePresence:
    def __init__(self, walle):
        install_dave_diagnostics()
        self.walle = walle
        self.bot = walle.bot
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._playing = False
        self._failures = 0
        self._next_try = 0.0
        self._last_greeting: float | None = None  # monotonic time of the last greeting
        self._last_error = ""
        self._last_rejoin = 0.0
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
                provider = self.walle.config.tts_provider
                if provider != "edge":
                    if await self._say_streaming(client, text, "gemini"):
                        return
                    speech = await self.walle.voice.speak(text, self.walle.config.tts_model, self.walle.config.tts_voice)
                    if speech is not None:
                        pcm = speech[0]
                        self._check_audio(len(pcm), speech[1], audioop.max(pcm[: len(pcm) // 2 * 2], 2))
                        await self._play(client, *speech)
                        return
                if provider != "gemini":  # Gemini is out of quota or failing: use the free backup voice
                    await self._say_streaming(client, text, "edge")
        except Exception:
            log.warning("Could not speak", exc_info=True)
        finally:
            self._queued -= 1

    @staticmethod
    def _dave_state(client) -> str:
        conn = getattr(client, "_connection", None)
        session = getattr(conn, "dave_session", None)
        return (f"DAVE v{getattr(conn, 'dave_protocol_version', '?')}, session "
                f"{'ready' if session is not None and getattr(session, 'ready', False) else 'NOT ready'}, "
                f"status {getattr(session, 'status', None)}, can_encrypt={getattr(conn, 'can_encrypt', '?')}")

    @staticmethod
    async def _wait_dave(client, seconds: float = 8.0) -> bool:
        """True once audio can be end-to-end encrypted (or the call isn't): until then Discord clients drop what we send."""
        conn = getattr(client, "_connection", None)
        if conn is None or not getattr(conn, "dave_protocol_version", 0):
            return True
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if getattr(conn, "can_encrypt", False):
                return True
            await asyncio.sleep(0.2)
        return bool(getattr(conn, "can_encrypt", False))

    async def _encrypted(self, client: discord.VoiceClient) -> discord.VoiceClient:
        """Make sure the voice encryption session is ready before speaking; rejoin once if it isn't."""
        if await self._wait_dave(client):
            log.info("Voice ready (%s)", self._dave_state(client))
            return client
        log.warning("Voice encryption is not ready (%s); rejoining the channel", self._dave_state(client))
        if time.monotonic() - self._last_rejoin < 60:
            return client
        self._last_rejoin = time.monotonic()
        try:
            await client.disconnect(force=True)
        except Exception:
            pass
        fresh = await self.ensure_connected()
        if fresh is None:
            return client
        if not await self._wait_dave(fresh):
            log.warning("Voice encryption is still not ready after rejoining (%s); the owner may not hear this",
                        self._dave_state(fresh))
        return fresh

    @staticmethod
    def _check_audio(length: int, rate: int, peak: int):
        seconds = length / (rate * 2)
        if peak < 200:
            log.warning("The speech audio from Gemini is silent (peak %s over %.1fs); check the TTS model and voice", peak, seconds)
        else:
            log.info("Speaking %.1fs of audio (peak %s)", seconds, peak)

    async def _say_streaming(self, client: discord.VoiceClient, text: str, provider: str = "gemini") -> bool:
        """Play the speech while it is still being produced. False if no audio arrived (the caller tries something else)."""
        from . import edge

        pipe = _PCMPipe()
        started = time.monotonic()
        # bytes per second of audio, for sizing the pre-buffer and the length cap (Edge sends 48 kbit/s MP3)
        state = {"rate": 24000, "bytes": 0, "peak": 0, "error": None, "first": None, "bps": 48000}
        ready = asyncio.Event()

        async def chunks():
            if provider == "edge":
                async for data in edge.stream(text, self.walle.config.edge_voice):
                    yield data, 0
            else:
                async for pcm, rate in self.walle.voice.speak_stream(text, self.walle.config.tts_model, self.walle.config.tts_voice):
                    yield pcm, rate

        async def produce():
            try:
                async for data, rate in chunks():
                    if state["bytes"] == 0:
                        state["first"] = time.monotonic() - started
                        if provider == "edge":
                            state["bps"] = 6000
                        else:
                            state["rate"], state["bps"] = rate, rate * 2
                    if state["bytes"] < state["bps"] * MAX_SPOKEN_SECONDS:
                        pipe.feed(data)
                        state["bytes"] += len(data)
                        if provider != "edge":
                            state["peak"] = max(state["peak"], audioop.max(data[: len(data) // 2 * 2], 2))
                    if state["bytes"] >= state["bps"] * PREBUFFER_SECONDS:
                        ready.set()
            except Exception as exc:
                state["error"] = exc
            finally:
                pipe.finish()
                ready.set()

        producer = asyncio.create_task(produce())
        try:
            try:
                await asyncio.wait_for(ready.wait(), timeout=45)
            except asyncio.TimeoutError:
                pass
            if state["bytes"] == 0:
                if state["error"] is not None:
                    log.warning("%s speech failed (%s: %s)", provider.capitalize(), type(state["error"]).__name__,
                                str(state["error"])[:160])
                return False
            client = await self._encrypted(client)
            if not client.is_connected() or client.is_playing():
                return True
            fmt = "-f mp3" if provider == "edge" else f"-f s16le -ar {state['rate']} -ac 1"
            source = _OpusSource(
                pipe, executable=_ffmpeg(), pipe=True, bitrate=64, options=OGG_LOW_LATENCY,
                # no input probing or buffering: ffmpeg otherwise waits for ~1.5 s of audio before it produces anything
                before_options=f"{fmt} -fflags nobuffer -flags low_delay -probesize 32 -analyzeduration 0",
            )
            loop = asyncio.get_running_loop()
            done = asyncio.Event()
            self._playing = True
            try:
                client.play(source, after=lambda error: loop.call_soon_threadsafe(done.set))
                await asyncio.wait_for(done.wait(), timeout=MAX_SPOKEN_SECONDS + 30)
            except asyncio.TimeoutError:
                client.stop()
            finally:
                self._playing = False
            if provider == "edge":
                log.info("Spoke %.1fs of audio with the Edge backup voice (first audio after %.1fs)",
                         state["bytes"] / state["bps"], state["first"] or 0)
            else:
                self._check_audio(state["bytes"], state["rate"], state["peak"])
                log.info("Speech: first audio after %.1fs", state["first"] or 0)
            return True
        finally:
            producer.cancel()
            pipe.finish()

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
        client = await self._encrypted(client)
        if len(pcm) > rate * 2 * MAX_SPOKEN_SECONDS:
            pcm = pcm[: rate * 2 * MAX_SPOKEN_SECONDS]
        loop = asyncio.get_running_loop()
        done = asyncio.Event()
        source = _OpusSource(
            io.BytesIO(pcm), executable=_ffmpeg(), pipe=True, bitrate=64,
            before_options=f"-f s16le -ar {rate} -ac 1", options=OGG_LOW_LATENCY,
        )
        self._playing = True
        try:
            client.play(source, after=lambda error: loop.call_soon_threadsafe(done.set))
            await asyncio.wait_for(done.wait(), timeout=MAX_SPOKEN_SECONDS + 15)
        except asyncio.TimeoutError:
            client.stop()
        finally:
            self._playing = False
