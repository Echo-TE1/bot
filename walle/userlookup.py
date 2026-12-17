"""Look up a Discord account by its ID, using only Discord's official API (GET /users/{id}, through the bot).

Discord returns the public profile of any account to a bot: it does not matter whether the bot shares a server with the user.
What comes back is the username, the global display name, the avatar and the ID; the creation date is not a field at all, it is
encoded in the ID itself (a "snowflake"), so it is worked out locally.
"""
from __future__ import annotations

import calendar
import logging
import re
from datetime import datetime, timezone

import discord

log = logging.getLogger("walle.userlookup")

DISCORD_EPOCH_MS = 1420070400000
_MENTION = re.compile(r"^<@!?(\d+)>$")


class LookupFailed(Exception):
    """A problem that can be shown to the person who asked, in plain words."""


def parse_user_id(raw) -> int:
    """The numeric ID inside what was typed: a bare ID or a <@mention>. Raises LookupFailed when it can't be an ID."""
    text = str(raw or "").strip()
    found = _MENTION.match(text)
    if found:
        text = found.group(1)
    if not text:
        raise LookupFailed("Give me a user ID, for example `80351110224678912`.")
    if not text.isascii() or not text.isdigit():
        raise LookupFailed("That doesn't look like a user ID. An ID is only digits, 17 to 20 of them. "
                           "In Discord, turn on Developer Mode, then right-click the person and choose Copy User ID.")
    if not 15 <= len(text) <= 20:
        raise LookupFailed("A user ID has between 15 and 20 digits, and that one doesn't. Check that you copied all of it.")
    number = int(text)
    if number >= 1 << 63:
        raise LookupFailed("That number is too big to be a Discord ID.")
    made_ms = (number >> 22) + DISCORD_EPOCH_MS
    if made_ms > datetime.now(timezone.utc).timestamp() * 1000 + 86_400_000:
        raise LookupFailed("That ID would belong to an account created in the future, so it can't be real. Check the digits.")
    return number


async def fetch(bot: discord.Client, raw) -> discord.User:
    """The public profile for an ID, straight from Discord's API. Raises LookupFailed with a readable reason."""
    user_id = parse_user_id(raw)
    try:
        return await bot.fetch_user(user_id)
    except discord.NotFound:
        raise LookupFailed("No Discord account has that ID. It may have been mistyped, or the account was deleted.")
    except discord.Forbidden:
        raise LookupFailed("Discord wouldn't let me look that account up.")
    except discord.HTTPException as exc:
        log.warning("User lookup failed: HTTP %s", exc.status)
        if exc.status == 429:
            raise LookupFailed("Discord is rate limiting me right now. Try again in a minute.")
        if exc.status >= 500:
            raise LookupFailed("Discord's API is having trouble right now. Try again in a moment.")
        raise LookupFailed(f"Discord's API answered with an error (HTTP {exc.status}).")
    except Exception as exc:
        log.warning("User lookup crashed (%s)", type(exc).__name__, exc_info=True)
        raise LookupFailed("Something went wrong while asking Discord. Try again in a moment.")


def _add_months(moment: datetime, months: int) -> datetime:
    year, month = divmod(moment.year * 12 + moment.month - 1 + months, 12)
    month += 1
    return moment.replace(year=year, month=month, day=min(moment.day, calendar.monthrange(year, month)[1]))


def age_text(born: datetime, now: datetime | None = None) -> str:
    """'3 years, 2 months, 5 days' between two moments (calendar based: a month after 31 March is 30 April)."""
    now = now or datetime.now(timezone.utc)
    if now < born:
        return "not born yet"
    total = (now.year - born.year) * 12 + now.month - born.month
    if _add_months(born, total) > now:
        total -= 1
    days = (now - _add_months(born, total)).days
    years, months = divmod(total, 12)
    parts = [f"{n} {word}{'' if n == 1 else 's'}" for n, word in ((years, "year"), (months, "month"), (days, "day")) if n]
    if not parts:
        hours = int((now - born).total_seconds() // 3600)
        return "less than an hour" if hours < 1 else f"{hours} hour{'' if hours == 1 else 's'}"
    return ", ".join(parts)


def avatar_url(user: discord.User) -> str:
    return user.display_avatar.with_size(1024).url


def embed(user: discord.User, color: int = 0x49365B, now: datetime | None = None) -> discord.Embed:
    """A clean card: username, display name, ID, creation date and age, and the avatar as the embedded picture."""
    created = user.created_at
    e = discord.Embed(title="User lookup", color=color)
    e.add_field(name="Username", value=f"`{user.name}`" + ("" if user.discriminator in ("0", "") else f"#{user.discriminator}"), inline=True)
    e.add_field(name="Display name", value=user.global_name or "*not set*", inline=True)
    e.add_field(name="User ID", value=f"`{user.id}`", inline=True)
    e.add_field(name="Account created", value=f"{discord.utils.format_dt(created, 'F')}\n{discord.utils.format_dt(created, 'R')}", inline=True)
    e.add_field(name="Account age", value=age_text(created, now), inline=True)
    kind = "Animated avatar" if user.display_avatar.is_animated() else "Avatar" if user.avatar else "Default avatar"
    e.add_field(name=kind, value=f"[Open full size]({avatar_url(user)})", inline=True)
    if user.bot:
        e.add_field(name="Type", value="Bot", inline=True)
    e.set_image(url=avatar_url(user))
    e.set_footer(text="Public profile, read from Discord's official API")
    return e


def summary(user: discord.User, now: datetime | None = None) -> str:
    """The same facts as plain text, for the AI to talk about."""
    return (f"Username: {user.name}. Display name: {user.global_name or 'not set'}. ID: {user.id}. "
            f"Account created {user.created_at.strftime('%d %B %Y')}, so it is {age_text(user.created_at, now)} old. "
            f"{'It is a bot account.' if user.bot else ''}")
