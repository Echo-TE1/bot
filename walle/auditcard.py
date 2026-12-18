"""A proof picture for server actions: after July changes something, it reads the real entry from the server's audit log and draws it.

It is not a screenshot of Discord's own screen (a bot can't take one); it is a picture drawn from the audit log entry Discord itself recorded,
so it only shows up when the change really happened. Needs the View Audit Log permission.
"""
from __future__ import annotations

import asyncio
import io
import logging
from datetime import datetime, timedelta, timezone

import discord
from PIL import Image, ImageDraw

from .config import OWNER_TZ
from .timetable_image import font

log = logging.getLogger("walle.auditcard")

_CHANNEL = ("channel_create", "channel_update", "channel_delete", "thread_create", "thread_update", "thread_delete", "overwrite_create", "overwrite_update", "overwrite_delete")
TOOL_ACTIONS: dict[str, tuple[str, ...]] = {
    "kick_member": ("kick",), "ban_member": ("ban",), "unban_member": ("unban",),
    "mute_member": ("member_update",), "unmute_member": ("member_update",), "set_nickname": ("member_update",),
    "add_role": ("member_role_update",), "remove_role": ("member_role_update",),
    "create_role": ("role_create",), "delete_role": ("role_delete",),
    "lock_channel": ("overwrite_create", "overwrite_update", "channel_update"),
    "create_invite": ("invite_create",), "move_member": ("member_move", "member_disconnect"),
    "purge_messages": ("message_bulk_delete", "message_delete"),
    "create_channel": ("channel_create", "thread_create"), "move_channel": ("channel_update", "thread_update"),
    "edit_channel": ("channel_update", "thread_update"), "delete_channel": ("channel_delete", "thread_delete"),
    "manage_channels": _CHANNEL,
}
_VERB = {"kick": "Kicked a member", "ban": "Banned a member", "unban": "Unbanned a member", "member_update": "Updated a member", "member_role_update": "Changed a member's roles",
         "role_create": "Created a role", "role_delete": "Deleted a role", "role_update": "Updated a role", "invite_create": "Created an invite",
         "member_move": "Moved members in voice", "member_disconnect": "Disconnected members from voice", "message_bulk_delete": "Deleted messages in bulk",
         "message_delete": "Deleted a message", "channel_create": "Created a channel", "channel_update": "Updated a channel", "channel_delete": "Deleted a channel",
         "thread_create": "Created a thread", "thread_update": "Updated a thread", "thread_delete": "Deleted a thread",
         "overwrite_create": "Created channel permissions", "overwrite_update": "Updated channel permissions", "overwrite_delete": "Deleted channel permissions"}
_GOOD, _BAD, _EDIT = (0x3B, 0xA5, 0x5D), (0xED, 0x42, 0x45), (0xFA, 0xA6, 0x1A)       # green, red, amber as RGB
_BAD_ACTIONS = {"kick", "ban", "role_delete", "channel_delete", "thread_delete", "message_delete", "message_bulk_delete", "member_disconnect", "overwrite_delete"}
_GOOD_ACTIONS = {"channel_create", "thread_create", "role_create", "invite_create", "unban", "overwrite_create"}


class NoAccess(Exception):
    """The bot may not read the audit log in this server."""


def wanted(tool: str) -> tuple[discord.AuditLogAction, ...]:
    return tuple(a for a in (getattr(discord.AuditLogAction, n, None) for n in TOOL_ACTIONS.get(tool, ())) if a is not None)


async def collect(guild: discord.Guild, bot_user, tool: str, since: datetime, delays=(0.8, 1.5, 3.0)) -> list:
    """The audit log entries July itself just made for this kind of action (they appear a moment after the change). Oldest first."""
    actions = wanted(tool)
    if not actions:
        return []
    for delay in delays:
        await asyncio.sleep(delay)
        found = []
        try:
            async for entry in guild.audit_logs(limit=20):
                if entry.created_at < since:
                    break
                if entry.user is not None and bot_user is not None and entry.user.id == bot_user.id and entry.action in actions:
                    found.append(entry)
        except discord.Forbidden:
            raise NoAccess()
        except discord.HTTPException as exc:
            log.warning("Audit log read failed (HTTP %s)", exc.status)
            return []
        if found:
            return list(reversed(found))[-5:]
    return []


def _fmt(value) -> str:
    if value is None or value is discord.utils.MISSING:
        return "none"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, discord.Permissions):
        return "permissions"
    name = getattr(value, "name", None)
    if isinstance(name, str):           # channel types and other Discord enums (these are tuples too, so they must be checked before lists), roles, channels
        return name
    if isinstance(value, (list, tuple, set)):
        return f"{len(value)} item{'' if len(value) == 1 else 's'}"
    if isinstance(value, discord.Colour):
        return str(value)
    text = " ".join(str(value).split()) or "empty"
    return text if len(text) <= 60 else text[:57] + "…"


def target_name(entry) -> str:
    target = entry.target
    name = getattr(target, "name", None) or getattr(getattr(entry, "before", None), "name", None) or getattr(getattr(entry, "after", None), "name", None)
    if name is None and entry.extra is not None:
        name = getattr(entry.extra, "name", None)
    kind = "#" if isinstance(target, (discord.abc.GuildChannel, discord.Thread)) or entry.action.name.startswith(("channel", "thread")) else \
        "@" if isinstance(target, (discord.Member, discord.User)) or entry.action.name in ("kick", "ban", "unban", "member_update", "member_role_update") else ""
    if name:
        return f"{kind}{name}"
    ident = getattr(target, "id", None)
    return f"ID {ident}" if ident else ""


def changes(entry) -> list[str]:
    out = []
    try:
        after_items = list(entry.after)
    except Exception:
        after_items = []
    seen = set()
    for key, new in after_items:
        seen.add(key)
        out.append(f"{key.replace('_', ' ')}: {_fmt(getattr(entry.before, key, None))} → {_fmt(new)}")
    try:
        for key, old in entry.before:
            if key not in seen:
                out.append(f"{key.replace('_', ' ')}: {_fmt(old)} → none")
    except Exception:
        pass
    return out[:6]


def _wrap(draw: ImageDraw.ImageDraw, text: str, fnt, width: int, lines: int = 2) -> list[str]:
    words, rows, current = text.split(), [], ""
    for word in words:
        trial = f"{current} {word}".strip()
        if draw.textlength(trial, font=fnt) <= width or not current:
            current = trial
        else:
            rows.append(current)
            current = word
    rows.append(current)
    if len(rows) > lines:
        rows = rows[:lines]
        while rows[-1] and draw.textlength(rows[-1] + "…", font=fnt) > width:
            rows[-1] = rows[-1][:-1]
        rows[-1] += "…"
    return rows


def render(entries: list, guild_name: str, now: datetime | None = None) -> bytes:
    """The picture: one block per audit log entry, in the dark style of Discord's own audit log."""
    W, PAD = 920, 28
    BG, PANEL, INK, MUTED = (49, 51, 56), (43, 45, 49), (219, 222, 225), (148, 155, 164)
    title, head, body, small = font(30, True), font(25, True), font(22), font(19)
    blocks = []
    probe = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    for entry in entries:
        key = entry.action.name
        colour = _BAD if key in _BAD_ACTIONS else _GOOD if key in _GOOD_ACTIONS else _EDIT
        target = target_name(entry)
        headline = _VERB.get(key, key.replace("_", " ").capitalize()) + (f"  ·  {target}" if target else "")
        who = f"by {getattr(entry.user, 'display_name', None) or getattr(entry.user, 'name', 'July')}  ·  {entry.created_at.astimezone(OWNER_TZ).strftime('%Y-%m-%d %H:%M:%S %Z')}"
        diffs = [row for line in changes(entry) for row in _wrap(probe, line, body, W - PAD * 2 - 60, 1)]
        reason = _wrap(probe, f"Reason: {entry.reason}", small, W - PAD * 2 - 60, 2) if entry.reason else []
        head_rows = _wrap(probe, headline, head, W - PAD * 2 - 60, 2)
        height = 22 + 34 * len(head_rows) + 30 + 32 * len(diffs) + 28 * len(reason) + 22
        blocks.append((colour, head_rows, who, diffs, reason, height))
    total = PAD + 62 + sum(b[5] + 14 for b in blocks) + 42 + PAD // 2
    image = Image.new("RGB", (W, total), BG)
    draw = ImageDraw.Draw(image)
    draw.text((PAD, PAD - 4), "Audit Log", font=title, fill=INK)
    draw.text((W - PAD, PAD + 6), guild_name[:40], font=small, fill=MUTED, anchor="ra")
    y = PAD + 62
    for colour, head_rows, who, diffs, reason, height in blocks:
        draw.rounded_rectangle((PAD, y, W - PAD, y + height), radius=10, fill=PANEL)
        draw.rounded_rectangle((PAD, y, PAD + 7, y + height), radius=3, fill=colour)
        x, cursor = PAD + 28, y + 16
        for row in head_rows:
            draw.text((x, cursor), row, font=head, fill=INK)
            cursor += 34
        draw.text((x, cursor), who, font=small, fill=MUTED)
        cursor += 32
        for row in diffs:
            draw.text((x, cursor), row, font=body, fill=INK)
            cursor += 32
        for row in reason:
            draw.text((x, cursor), row, font=small, fill=MUTED)
            cursor += 28
        y += height + 14
    draw.text((PAD, y + 6), "Read from the server's audit log, so this change really happened", font=small, fill=MUTED)
    out = io.BytesIO()
    image.save(out, "PNG", optimize=True)
    return out.getvalue()
