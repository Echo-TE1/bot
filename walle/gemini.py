"""Thin wrapper around the official Gemini SDK with local rate limiting."""

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

from google import genai
from google.genai import errors, types

log = logging.getLogger("walle.gemini")


DEFAULT_TTS_MODEL = "gemini-2.5-flash-preview-tts"  # only a placeholder: unless WALLE_TTS_MODEL is set, a model the account has is chosen


@dataclass
class ToolTurn:
    """The model asked to run tools instead of answering. `content` must be sent back unchanged with the results."""
    calls: list[tuple[str, dict]] = field(default_factory=list)
    content: object = None



class GeminiVoice:
    """Generates July lines with a 3-tier model fallback.

    Tiers are tried in order. A tier that fails (rate limit, outage, bad model name, timeout
    or empty answer) is put on a cooldown and the next tier answers instead. Every tier gets
    the same July system instruction, so the persona never changes with the model.
    Returns None instead of raising when no tier can answer.
    """

    def __init__(self, api_key: str, models: list[str], system_instruction: str,
                 min_interval: float, daily_limit: int, max_chars: int = 400):
        self._api_key = api_key
        self._closed = False
        self.client = genai.Client(api_key=api_key)
        self.models = [m for i, m in enumerate(models) if m and m not in models[:i]][:3]
        self.system_instruction = system_instruction
        self.min_interval = min_interval
        self.daily_limit = daily_limit
        self.max_chars = max_chars
        self.last_model: str | None = None
        self._lock = asyncio.Lock()
        self._last_call = 0.0
        self._blocked_until: dict[str, float] = {}
        self._day = ""
        self._calls_today = 0
        self._tts_model: str | None = None  # the text-to-speech model that last worked
        self._tts_picked = False  # the account's text-to-speech models have been looked up once
        self._tts_client = None  # text to speech needs the v1beta API; the SDK's default (v1) rejects speechConfig

    @property
    def model(self) -> str:
        return self.models[0]

    def tier_available(self, model: str) -> bool:
        return time.monotonic() >= self._blocked_until.get(model, 0.0)

    def available(self) -> bool:
        """Cheap pre-check so callers can skip work when every tier is cooling down."""
        self._roll_day()
        return self._calls_today < self.daily_limit and any(self.tier_available(m) for m in self.models)

    @property
    def calls_today(self) -> int:
        self._roll_day()
        return self._calls_today

    def tier_summary(self) -> str:
        lines = []
        for n, m in enumerate(self.models, 1):
            state = "ready" if self.tier_available(m) else "cooling down"
            mark = " ← last used" if m == self.last_model else ""
            lines.append(f"{n}. `{m}` ({state}){mark}")
        return "\n".join(lines)

    def _roll_day(self):
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if today != self._day:
            self._day, self._calls_today = today, 0

    def _block(self, model: str, seconds: float):
        self._blocked_until[model] = time.monotonic() + seconds

    def _ensure_client(self):
        """The client is closed whenever the Discord client restarts; build a fresh one on next use."""
        if self._closed:
            self.client = genai.Client(api_key=self._api_key)
            self._tts_client = None
            self._closed = False

    def _speech_client(self):
        self._ensure_client()
        if self._tts_client is None:
            self._tts_client = genai.Client(api_key=self._api_key, http_options=types.HttpOptions(api_version="v1beta"))
        return self._tts_client

    async def _ask(self, model: str, contents, max_tokens: int, temperature: float, tools=None):
        self._ensure_client()
        response = await asyncio.wait_for(
            self.client.aio.models.generate_content(
                model=model,
                contents=contents,
                config=types.GenerateContentConfig(
                    system_instruction=(
                        f"{self.system_instruction}\n\nHARD LIMIT: every reply must be under {self.max_chars} characters."
                    ),
                    max_output_tokens=max_tokens,
                    temperature=temperature,
                    tools=tools or None,
                    # The bot runs the tools itself (they need Discord and Roblox), never the SDK.
                    automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True) if tools else None,
                ),
            ),
            timeout=30 if tools else 20,
        )
        if tools:
            calls = response.function_calls or []
            if calls:
                return ToolTurn([(c.name, dict(c.args or {})) for c in calls], response.candidates[0].content)
        return clean(response.text, self.max_chars)

    async def generate(self, contents, *, max_tokens: int = 120, temperature: float = 1.0, tools=None):
        """A line of text, or a ToolTurn when `tools` were given and the model wants to call one. None if no tier answered."""
        # Thinking models spend output tokens on reasoning; too small a cap leaves an empty answer.
        max_tokens = max(max_tokens, 256)
        async with self._lock:
            if not self.available():
                log.info("Gemini skipped: every tier is cooling down or the daily limit is reached")
                return None
            wait = self.min_interval - (time.monotonic() - self._last_call)
            if wait > 0:
                await asyncio.sleep(wait)
            for tier, model in enumerate(self.models, 1):
                if not self.tier_available(model):
                    continue
                if self._calls_today >= self.daily_limit:
                    break
                self._last_call = time.monotonic()
                self._calls_today += 1
                try:
                    line = await self._ask(model, contents, max_tokens, temperature, tools)
                except errors.APIError as exc:
                    code = exc.code or 0
                    # 429 quota/rate limit and 5xx outages are temporary; 400/404 mean a bad model name.
                    backoff = 300 if code == 429 else 60 if code >= 500 else 3600 if code in (400, 403, 404) else 30
                    self._block(model, backoff)
                    log.warning("Gemini tier %s (%s) failed with HTTP %s; cooling down %ss", tier, model, code, backoff)
                    continue
                except Exception as exc:
                    self._block(model, 30)
                    log.warning("Gemini tier %s (%s) failed (%s)", tier, model, type(exc).__name__)
                    continue
                if not line:
                    log.warning("Gemini tier %s (%s) returned nothing; trying the next tier", tier, model)
                    continue
                if tier > 1 or self.last_model not in (None, model):
                    log.info("Gemini answered from tier %s (%s)", tier, model)
                self.last_model = model
                return line
            log.warning("All Gemini tiers failed")
            return None

    @staticmethod
    def _speech_config(voice: str):
        return types.GenerateContentConfig(
            response_modalities=["AUDIO"],
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice))
            ),
        )

    def _model_blocked(self, model: str) -> bool:
        return time.monotonic() < self._blocked_until.get(f"tts:{model}", 0.0)

    def _block_model(self, model: str, exc: errors.APIError):
        """A 429 from one speech model blocks only that model, for as long as Gemini says (or an hour for a daily quota)."""
        message = str(getattr(exc, "message", "") or exc)
        match = re.search(r"retry in ([\d.]+)\s*s", message, re.I) or re.search(r"retryDelay\W+(\d+)", message)
        delay = float(match.group(1)) + 2 if match else (3600 if re.search(r"per ?day", message, re.I) else 120)
        self._blocked_until[f"tts:{model}"] = time.monotonic() + min(max(delay, 30), 3600)

    async def _pick_tts(self, configured: str):
        """Unless the owner named a model, use the newest fast speech model the account has instead of a guessed default."""
        if self._tts_picked or self._tts_model or configured != DEFAULT_TTS_MODEL:
            return
        self._tts_picked = True
        found = await self._discover_tts(set())
        if found:
            self._tts_model = found[0]
            log.info("Using Gemini text-to-speech model %s (chosen from the account's models: %s)", found[0], ", ".join(found))

    async def speak_stream(self, text: str, model: str, voice: str):
        """Yield (PCM chunk, sample rate) as Gemini produces the audio, so playback can start before it is all ready.

        Raises on failure (the caller falls back to speak()). Gives up if a chunk takes over 20 seconds.
        """
        if time.monotonic() < self._blocked_until.get("tts", 0.0):
            return
        self._roll_day()
        if self._calls_today >= self.daily_limit:
            return
        self._calls_today += 1
        await self._pick_tts(model)
        use = self._tts_model or model
        if self._model_blocked(use):
            return
        try:
            stream = await asyncio.wait_for(
                self._speech_client().aio.models.generate_content_stream(
                    model=use, contents=text, config=self._speech_config(voice)),
                timeout=30,
            )
        except errors.APIError as exc:
            if (exc.code or 0) == 429:
                self._block_model(use, exc)
            raise
        iterator = stream.__aiter__()
        while True:
            try:
                chunk = await asyncio.wait_for(iterator.__anext__(), timeout=20)
            except StopAsyncIteration:
                return
            except errors.APIError as exc:
                if (exc.code or 0) == 429:
                    self._block_model(use, exc)
                raise
            content = chunk.candidates[0].content if chunk.candidates else None
            for part in (content.parts if content else None) or []:
                blob = part.inline_data
                if blob and blob.data:
                    match = re.search(r"rate=(\d+)", blob.mime_type or "")
                    yield bytes(blob.data), int(match.group(1)) if match else 24000

    async def _speak_with(self, model: str, text: str, voice: str) -> tuple[bytes, int] | None:
        response = await asyncio.wait_for(
            self._speech_client().aio.models.generate_content(model=model, contents=text, config=self._speech_config(voice)),
            timeout=30,
        )
        for part in response.candidates[0].content.parts:
            blob = part.inline_data
            if blob and blob.data:
                match = re.search(r"rate=(\d+)", blob.mime_type or "")
                return bytes(blob.data), int(match.group(1)) if match else 24000
        log.warning("Gemini text-to-speech (%s) returned no audio", model)
        return None

    async def _discover_tts(self, tried: set[str]) -> list[str]:
        """Ask Gemini which models can do text to speech (names containing "tts"), newest first."""
        try:
            found = []
            async for model in await self._speech_client().aio.models.list():
                name = (model.name or "").removeprefix("models/")
                if "tts" in name.lower() and name not in tried:
                    found.append(name)
            return sorted(found, key=lambda n: ("flash" in n.lower(), "pro" not in n.lower(), n), reverse=True)[:3]
        except Exception as exc:
            log.warning("Could not list Gemini models to find a text-to-speech one (%s)", type(exc).__name__)
            return []

    async def speak(self, text: str, model: str, voice: str) -> tuple[bytes, int] | None:
        """Text to speech. Returns (16-bit mono PCM, sample rate), or None. Never raises.

        Uses the configured model; if Gemini rejects it (400/404), looks for a text-to-speech model the account has.
        """
        if time.monotonic() < self._blocked_until.get("tts", 0.0):
            return None
        self._roll_day()
        if self._calls_today >= self.daily_limit:
            return None
        self._calls_today += 1
        await self._pick_tts(model)
        tried: set[str] = set()
        candidates = [self._tts_model or model]
        discovered = False
        while candidates:
            current = candidates.pop(0)
            tried.add(current)
            if self._model_blocked(current):
                if not discovered:
                    discovered = True
                    candidates += await self._discover_tts(tried)
                continue
            try:
                result = await self._speak_with(current, text, voice)
                if result is not None:
                    if current != self._tts_model:
                        self._tts_model = current
                        log.info("Using Gemini text-to-speech model %s", current)
                    return result
            except errors.APIError as exc:
                code = exc.code or 0
                log.warning("Gemini text-to-speech (%s) failed with HTTP %s: %s", current, code, str(exc.message or exc)[:300])
                if code == 429:
                    self._block_model(current, exc)
                if code in (400, 404, 429):
                    if not discovered:  # this model or voice isn't usable / out of quota; see what else the account offers
                        discovered = True
                        candidates += await self._discover_tts(tried)
                    continue
                self._blocked_until["tts"] = time.monotonic() + 120
                return None
            except asyncio.TimeoutError:
                log.warning("Gemini text-to-speech (%s) did not answer within 30 seconds", current)
                if not discovered:  # a stuck or retired model: try the other speech models the account has
                    discovered = True
                    candidates += await self._discover_tts(tried)
                continue
            except Exception as exc:
                self._blocked_until["tts"] = time.monotonic() + 60
                log.warning("Gemini text-to-speech (%s) failed (%s)", current, type(exc).__name__)
                return None
        self._blocked_until["tts"] = time.monotonic() + 60  # nothing worked; don't hammer the API
        return None

    async def aclose(self):
        self._closed = True
        for client in (self.client, self._tts_client):
            try:
                if client is not None:
                    await client.aio.aclose()
            except Exception:
                pass
        self._tts_client = None


# Creature noises / sound effects are never wanted: strip *asterisk actions* and onomatopoeia.
_ASTERISKS = re.compile(r"\*[^*\n]{0,60}\*")
_NOISES = re.compile(
    r"\b(?:beep+|boop+|bzz+t?|bzt+|whirr+|whir+|bleep+|blip+|bloop+|zzz+t|zap+|clank+|clunk+|"
    r"vroom+|ding+|buzz+|click-?clack|brrr+|pew+|kzzt+)\b[!.,…]*",
    re.IGNORECASE,
)


def strip_noises(text: str) -> str:
    text = _ASTERISKS.sub(" ", text)
    text = _NOISES.sub(" ", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    return re.sub(r"\s+([,.!?…])", r"\1", text).strip(" ,-—")


def clean(text, max_chars: int = 400) -> str | None:
    if not text:
        return None
    text = strip_noises(text.strip()).strip('"').strip()
    for prefix in ("July:", "july:", "JULY:", "R2-B0:", "R2B0:", "r2-b0:", "UNIT-7:", "Unit-7:", "UNIT7:", "WALL-E:", "Wall-E:", "WALLE:"):
        if text.startswith(prefix):
            text = text[len(prefix):].strip().strip('"').strip()
    if len(text) > max_chars:
        text = text[: max_chars - 1].rsplit(" ", 1)[0].rstrip() + "…"
    return text or None
