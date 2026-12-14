"""July slash commands: /ask, /mood, /status, /time."""

import re
import time
import typing
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

import discord
from discord import app_commands

from . import lines
from .companion import human_duration
from .config import OWNER_TZ

WALLE_YELLOW = 0xF2B33D
FOOTER = "July"
STARTED = time.time()

ABBREVIATIONS = {
    "jst": "Asia/Tokyo", "kst": "Asia/Seoul", "cst": "America/Chicago", "est": "America/New_York",
    "edt": "America/New_York", "pst": "America/Los_Angeles", "pdt": "America/Los_Angeles",
    "mst": "America/Denver", "gmt": "Etc/GMT", "bst": "Europe/London", "cet": "Europe/Paris",
    "ist": "Asia/Kolkata", "aest": "Australia/Sydney", "sgt": "Asia/Singapore", "pht": "Asia/Manila",
    "wib": "Asia/Jakarta", "hkt": "Asia/Hong_Kong",
}
OFFSET = re.compile(r"^(?:utc|gmt)?\s*([+-])\s*(\d{1,2})(?::?(\d{2}))?$", re.I)


@lru_cache(maxsize=1)
def zone_names() -> tuple[str, ...]:
    return tuple(sorted(z for z in available_timezones() if "/" in z and not z.startswith(("Etc/", "SystemV/"))))


def resolve_timezone(text: str):
    """Accept 'Asia/Tokyo', 'tokyo', 'JST' or 'UTC+9'. Returns (tzinfo, label)."""
    raw = text.strip()
    if not raw:
        raise ValueError("Enter a timezone, like `Asia/Tokyo`, `tokyo`, `JST` or `UTC+9`.")
    key = raw.lower()
    if key in ("utc", "z"):
        return timezone.utc, "UTC"
    if key in ABBREVIATIONS:
        name = ABBREVIATIONS[key]
        return ZoneInfo(name), name
    match = OFFSET.match(key)
    if match:
        sign, hours, minutes = match.group(1), int(match.group(2)), int(match.group(3) or 0)
        if minutes >= 60 or hours > (12 if sign == "-" else 14):
            raise ValueError("Offsets go from UTC-12 to UTC+14.")
        delta = timedelta(hours=hours, minutes=minutes) * (-1 if sign == "-" else 1)
        label = f"UTC{sign}{hours}" + (f":{minutes:02d}" if minutes else "")
        return timezone(delta), label
    try:
        return ZoneInfo(raw), raw
    except (ZoneInfoNotFoundError, ValueError):
        pass
    wanted = key.replace(" ", "_")
    for name in zone_names():
        if name.lower() == wanted or name.lower().rsplit("/", 1)[-1] == wanted:
            return ZoneInfo(name), name
    for name in zone_names():
        if wanted in name.lower():
            return ZoneInfo(name), name
    raise ValueError(f"I couldn't find a timezone called `{raw[:50]}`. Try a city like `tokyo` or `UTC+9`.")


def card(title: str, description: str = "") -> discord.Embed:
    e = discord.Embed(title=title, description=description, color=WALLE_YELLOW)
    e.set_footer(text=FOOTER)
    return e


class _InteractionChannel:
    """Sends like a channel, but through the command's follow-up, which works in every DM and server."""

    def __init__(self, interaction: discord.Interaction, private: bool):
        self.id = interaction.channel_id or 0
        self._i, self._private = interaction, private

    async def send(self, content=None, **kwargs):
        kwargs.pop("reference", None)
        kwargs.pop("mention_author", None)
        kwargs = {k: v for k, v in kwargs.items() if v is not None}
        kwargs.setdefault("allowed_mentions", discord.AllowedMentions.none())
        return await self._i.followup.send(content if content is not None else discord.utils.MISSING,
                                           ephemeral=self._private, wait=True, **kwargs)


class InteractionMessage:
    """Lets a slash command run the AI's tools, which expect a chat message: same fields, replies via the follow-up."""

    def __init__(self, interaction: discord.Interaction, private: bool, attachments: list):
        self.id = interaction.id
        self.author = interaction.user
        self.guild = interaction.guild
        self.attachments = attachments
        self.content = ""
        self.reference = None
        self.mentions: list = []
        self.channel = _InteractionChannel(interaction, private)


def setup(tree: app_commands.CommandTree, walle, *, authorized, everywhere, allowed):
    """Register July's commands. `authorized` and `everywhere` come from main.py."""

    @tree.command(name="ask", description="Ask July anything")
    @everywhere
    @app_commands.describe(question="What do you want to ask?", attachment="A picture to look at or upload, or an audio file to upload",
                           private="Only you can see the answer")
    async def ask(i: discord.Interaction, question: app_commands.Range[str, 1, 1500], attachment: discord.Attachment | None = None,
                  private: bool = False):
        if i.user.id not in allowed:
            await i.response.send_message(embed=card("Access denied", "July only takes assignments from its operators."), ephemeral=True)
            return
        if not walle.enabled:
            await i.response.send_message(embed=card("July is offline", "Its brain isn't connected (no Gemini key)."), ephemeral=True)
            return
        await i.response.defer(ephemeral=private, thinking=True)
        # Outside DMs and the home channel the cards, previews and buttons are private to you, so nobody else in that server sees them.
        in_safe_place = i.guild is None or walle.is_home(i.channel_id or 0)
        msg = InteractionMessage(i, private or not in_safe_place, [attachment] if attachment else [])
        guest = walle.is_guest(i.user.id)  # the alt while its owner access is off: assets only, never the owner's chat
        try:
            usable = walle._image_attachments(msg)
            pictures = await walle._read_images(usable)
            assets = True  # /ask is locked to the allowed users, and cards outside DMs/home are private
            if guest:
                line = await walle.guest_reply(msg, question, usable, pictures, assets)
            else:
                line = await walle.converse(question, where="through the /ask command", message=msg, usable_images=usable,
                                            pictures=pictures, assets=assets)
            if line is None:
                await i.followup.send(lines.BUSY, ephemeral=private)
                return
            await i.followup.send(line, ephemeral=private, allowed_mentions=discord.AllowedMentions.none())
            if not guest:
                await walle.record(line)
        finally:
            await walle._flush_after(msg.id)  # cards the AI asked for follow its answer

    @tree.command(name="alt", description="Turn the alt account's owner access on or off")
    @everywhere
    @app_commands.describe(access="on: your alt gets July's full access like you. off: asset help only. status: just show it")
    async def alt(i: discord.Interaction, access: typing.Literal["on", "off", "status"] = "status"):
        if not await authorized(i):
            return
        if i.user.id != walle.owner_id:
            await i.followup.send(embed=card("Only the main account", "Only the owner account can change the alt's access, "
                                             "so the alt can't switch it back on by itself."), ephemeral=True)
            return
        if not walle.guest_ids:
            await i.followup.send(embed=card("No alt set", "There is no second trusted account."), ephemeral=True)
            return
        if access in ("on", "off"):
            try:
                await walle.set_alt_access(access == "on")
            except Exception:
                await i.followup.send(embed=card("Could not save it", "The change did not stick (database error). Try again."), ephemeral=True)
                return
        names = ", ".join(f"<@{u}>" for u in sorted(walle.guest_ids))
        if walle.alt_access:
            body = f"{names} has **owner access**: July talks to them like you, with memory, bananas, server tools and everything."
        else:
            body = f"{names} has **limited access**: only asset help in their own DMs and `/ask`. Nothing of yours is shared with them."
        await i.followup.send(embed=card("🐒 Alt access: " + ("on" if walle.alt_access else "off"), body), ephemeral=True)

    @tree.command(name="mood", description="Show July's current mood")
    @everywhere
    async def mood(i: discord.Interaction):
        if not await authorized(i):
            return
        if not walle.mood:
            await i.followup.send(embed=card("🐒 Mood: unknown", "July's brain isn't connected."), ephemeral=True)
            return
        m = walle.mood.describe()
        e = card(f"{m['emoji']} July is feeling {m['label']}")
        if m["status"]:
            e.add_field(name="Status", value=m["status"], inline=False)
        if m["reason"]:
            e.add_field(name="Why", value=m["reason"].capitalize(), inline=False)
        if m["since"]:
            e.add_field(name="Since", value=f"<t:{int(m['since'])}:R>", inline=False)
        await i.followup.send(embed=e, ephemeral=True)

    @tree.command(name="status", description="Check on July")
    @everywhere
    async def status(i: discord.Interaction):
        if not await authorized(i):
            return
        bot = i.client
        e = card("🐒 July status")
        e.add_field(name="Uptime", value=human_duration(time.time() - STARTED))
        e.add_field(name="Ping", value=f"{round(bot.latency * 1000)} ms" if bot.latency == bot.latency else "—")
        e.add_field(name="Servers", value=str(len(bot.guilds)))
        if walle.enabled:
            s = walle.store.state
            m = walle.mood.describe() if walle.mood else None
            if m:
                e.add_field(name="Mood", value=f"{m['emoji']} {m['label']}")
            v = walle.voice
            e.add_field(name="Brain (3 tiers)", value=f"{v.tier_summary()}\n{v.calls_today}/{v.daily_limit} thoughts today", inline=False)
            if walle.presence_tracked:
                presence = "online" if s.status == "online" else "offline"
                tracking = f"Presence: {presence}"
            else:
                tracking = "Presence: unavailable (using DM activity)"
            e.add_field(name="You", value=f"{tracking}\nSession #{s.session}", inline=False)
            features = [
                f"Typing reactions: {'on' if walle.config.typing_enabled else 'off'}",
                f"Server mentions: {'on' if walle.config.chat_in_servers else 'off'}",
                f"Mood status: {'on' if walle.config.mood_status else 'off'}",
            ]
            e.add_field(name="Features", value="\n".join(features), inline=False)
        else:
            e.add_field(name="Brain", value="Not connected (set GEMINI_API_KEY)", inline=False)
        await i.followup.send(embed=e, ephemeral=True)

    @tree.command(name="time", description="Check the time in any timezone")
    @everywhere
    @app_commands.describe(zone="City, timezone or offset, e.g. tokyo, Europe/London, PST, UTC+9")
    async def time_cmd(i: discord.Interaction, zone: str = ""):
        if not await authorized(i):
            return
        tz, label = resolve_timezone(zone) if zone else (OWNER_TZ, "JST")
        now = datetime.now(tz)
        offset = now.strftime("%z")
        e = card(f"🕰️ {now.strftime('%H:%M')}", f"**{now.strftime('%A, %d %B %Y')}**\n{label} (UTC{offset[:3]}:{offset[3:]})")
        await i.followup.send(embed=e, ephemeral=True)

    @time_cmd.autocomplete("zone")
    async def zone_autocomplete(i: discord.Interaction, current: str):
        needle = current.lower().replace(" ", "_")
        names = [n for n in zone_names() if needle in n.lower()] if needle else ["Asia/Tokyo", "Europe/London", "America/New_York", "America/Los_Angeles", "UTC"]
        return [app_commands.Choice(name=n, value=n) for n in names[:25]]
