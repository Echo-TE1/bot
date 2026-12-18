"""Server administration the AI can do for the owner: kick, ban, unban, mute, create and delete channels.

Nothing here is reachable except through the owner's own messages (main.walle_tool checks ALLOWED first). Harmless or
every action runs at once, the moment the owner asks for it. Members on the protected list (the owners, the bot, the server owner) are never touched.
"""

import logging
import re
from datetime import timedelta

import discord

log = logging.getLogger("walle.server")

MAX_TIMEOUT_MINUTES = 28 * 24 * 60  # Discord's limit
CONFIRM_SECONDS = 60
_ID = re.compile(r"\d{15,20}")


class Refusal(Exception):
    """Something the AI should simply report back (not found, ambiguous, not allowed, missing permission)."""


def _reason(message: discord.Message) -> str:
    return f"Requested by {message.author} through July"[:500]


def guild_for(bot: discord.Client, message: discord.Message, home_channel_id: int) -> discord.Guild:
    """The server an action applies to: where the owner is talking, else the home channel's server, else the only one."""
    if message.guild is not None:
        return message.guild
    if getattr(message, "guild_id", None):
        # It was said in a server, but one I can't see (the command was used as a user app where I'm not a member): never fall back to the home server.
        raise Refusal("I can't reach this server, so I can't manage it from here. Add me to the server first, then ask again.")
    home = bot.get_channel(home_channel_id) if home_channel_id else None
    if home is not None and getattr(home, "guild", None) is not None:
        return home.guild
    if len(bot.guilds) == 1:
        return bot.guilds[0]
    raise Refusal("I'm in several servers and don't know which one you mean. Ask me in the server itself.")


async def find_member(guild: discord.Guild, text: str) -> discord.Member:
    text = (text or "").strip()
    if not text:
        raise Refusal("Who? I need a member's name, @mention or ID.")
    found = _ID.search(text)
    if found:
        member_id = int(found.group())
        member = guild.get_member(member_id)
        if member is None:
            try:
                member = await guild.fetch_member(member_id)
            except discord.NotFound:
                raise Refusal(f"No member with ID {member_id} in this server.")
        return member
    needle = text.lstrip("@").strip().lower()

    def exact(member):
        return needle in {member.name.lower(), member.display_name.lower(), (member.global_name or "").lower()}

    candidates = [m for m in guild.members if needle in m.name.lower() or needle in m.display_name.lower()]
    if not candidates:
        try:
            candidates = await guild.query_members(query=needle[:100], limit=10, cache=True)
        except Exception:
            candidates = []
    exact_matches = [m for m in candidates if exact(m)]
    if len(exact_matches) == 1:
        return exact_matches[0]
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        raise Refusal(f"I couldn't find a member called \"{text}\".")
    names = ", ".join(f"{m.display_name} ({m.id})" for m in (exact_matches or candidates)[:5])
    raise Refusal(f"Several members match \"{text}\": {names}. Ask the owner which one (name or ID).")


def check_target(member: discord.abc.Snowflake, guild: discord.Guild, bot: discord.Client, protected: frozenset):
    target = getattr(member, "id", member)
    if bot.user and target == bot.user.id:
        raise Refusal("I won't do that to myself.")
    if target in protected:
        raise Refusal("That's one of my operators; I never act against them.")
    if target == guild.owner_id:
        raise Refusal("That's the server owner; Discord doesn't allow it.")


def _need(guild: discord.Guild, *perms: str, channel=None, doing: str = "do that"):
    """Refuse early, naming the missing permission, instead of letting Discord answer with a bare 403."""
    me = guild.me
    if me is None:
        return
    have = channel.permissions_for(me) if channel is not None else me.guild_permissions
    missing = [p.replace("_", " ").title() for p in perms if not getattr(have, p, False)]
    if missing:
        where = f"in #{channel.name}" if channel is not None else "in this server"
        raise Refusal(f"I can't {doing}: I'm missing the {' and '.join(missing)} permission {where}. "
                      "Give it to my role in Server Settings > Roles (and check the category's permissions if it's set there).")


def _forbidden(action: str) -> Refusal:
    return Refusal(f"I couldn't {action}: I lack the permission or my role is below theirs. Check my role in Server Settings.")


class Confirm(discord.ui.View):
    """Confirm / Cancel buttons that only the allowed users can press. `action` is a coroutine function returning text."""

    def __init__(self, allowed: frozenset, action, label: str = "Confirm", style: discord.ButtonStyle = discord.ButtonStyle.danger):
        super().__init__(timeout=CONFIRM_SECONDS)
        self.allowed, self.action, self.message = allowed, action, None
        self.confirm.label, self.confirm.style = label, style

    async def _guard(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id in self.allowed:
            return True
        await interaction.response.send_message("This isn't yours to press.", ephemeral=True)
        return False

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._guard(interaction):
            return
        self.stop()
        await interaction.response.edit_message(content="Working on it…", view=None)
        try:
            result = await self.action()
        except Refusal as exc:
            result = f"❌ {exc}"
        except Exception:
            log.warning("Confirmed server action failed", exc_info=True)
            result = "❌ Something went wrong."
        await interaction.edit_original_response(content=result)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._guard(interaction):
            return
        self.stop()
        await interaction.response.edit_message(content="Cancelled. Nothing was changed.", view=None)

    async def on_timeout(self):
        if self.message is not None:
            try:
                await self.message.edit(content="Timed out. Nothing was changed.", view=None)
            except discord.HTTPException:
                pass


async def ask(message: discord.Message, allowed: frozenset, question: str, action, *, embed: discord.Embed | None = None,
              label: str = "Confirm", style: discord.ButtonStyle = discord.ButtonStyle.danger, icon: str = "⚠️") -> dict:
    """Post `question` with a button; `action` (a coroutine function returning text) runs only when an allowed user presses it."""
    view = Confirm(allowed, action, label, style)
    view.message = await message.channel.send(
        f"{icon} {question}", embed=embed, view=view, reference=message, mention_author=False,
        allowed_mentions=discord.AllowedMentions.none(),
    )
    return {"ok": True, "summary": f"Nothing has happened yet: I posted a {label} button and the owner has to press it. Tell them to press it."}


async def _ask(message, allowed, question, action, **_ignored) -> dict:
    """Discord server actions run at once: the owner already asked for them in plain words.

    (Roblox uploads and archives still use ask() above and keep their button.)
    """
    text = await action()
    return {"ok": True, "summary": re.sub(r"^[^\w*]+", "", str(text or "Done.")).strip() or "Done."}


def _display(member) -> str:
    name = getattr(member, "display_name", None) or getattr(member, "name", None) or "that user"
    return f"{name} ({member.id})"


CHANNEL_KINDS = ("text", "voice", "category", "announcement", "forum", "stage", "thread")
MAX_SLOWMODE = 21600


def _norm(text) -> str:
    """Compare names the way Discord stores them: case-insensitive, with spaces, dashes, underscores, emoji and decoration ignored."""
    return re.sub(r"[\W_]+", "-", str(text or "").lower().replace("＃", "#"), flags=re.UNICODE).strip("-")


_KIND_ALIASES = {
    "text": "text", "text channel": "text", "chat": "text", "channel": "text", "txt": "text",
    "voice": "voice", "voice channel": "voice", "vc": "voice", "voice chat": "voice", "call": "voice",
    "announcement": "announcement", "announcements": "announcement", "announcement channel": "announcement", "news": "announcement", "news channel": "announcement",
    "forum": "forum", "forum channel": "forum", "stage": "stage", "stage channel": "stage",
    "category": "category", "categories": "category", "category channel": "category", "folder": "category",
    "thread": "thread", "threads": "thread",
}


def _kind(value, default: str | None = "text") -> str | None:
    """'vc', 'Voice Channel', 'news' ... -> one of CHANNEL_KINDS (or `default` when empty)."""
    raw = re.sub(r"\s+", " ", str(value or "").strip().lower())
    if not raw:
        return default
    return _KIND_ALIASES.get(raw) or _KIND_ALIASES.get(raw.rstrip("s"))


def _is_kind(channel, kind: str | None) -> bool:
    if not kind:
        return True
    t = channel.type
    return {"text": t == discord.ChannelType.text, "voice": t == discord.ChannelType.voice, "category": t == discord.ChannelType.category,
            "announcement": t == discord.ChannelType.news, "forum": t == discord.ChannelType.forum, "stage": t == discord.ChannelType.stage_voice,
            "thread": isinstance(channel, discord.Thread)}.get(kind, True)


def _find_category(guild: discord.Guild, text) -> discord.CategoryChannel:
    wanted = _norm(str(text).lstrip("#"))
    cats = list(guild.categories)
    found = (next((c for c in cats if _norm(c.name) == wanted), None) or next((c for c in cats if wanted and _norm(c.name).startswith(wanted)), None)
             or next((c for c in cats if wanted and wanted in _norm(c.name)), None))
    if found is None:
        have = ", ".join(c.name for c in cats[:12]) or "none yet"
        raise Refusal(f"There's no category called \"{text}\". Existing categories: {have}.")
    return found


def _find_channel(guild: discord.Guild, text, kind: str | None = None) -> discord.abc.GuildChannel | discord.Thread:
    """A channel (or thread) by #mention, ID or name. Matching ignores case, spaces versus dashes and emoji decoration;
    `kind` (text, voice, category ...) picks between same-named channels."""
    wanted = str(text or "").strip()
    found = _ID.search(wanted)
    if found:
        channel = guild.get_channel_or_thread(int(found.group()))
    else:
        needle = _norm(wanted.lstrip("#"))
        pool = [c for c in list(guild.channels) + list(guild.threads) if _is_kind(c, kind)]
        matches = []
        for test in (lambda n: n == needle, lambda n: bool(needle) and n.startswith(needle), lambda n: bool(needle) and needle in n):
            matches = [c for c in pool if test(_norm(c.name))]
            if matches:
                break
        if len(matches) > 1:
            same = [c for c in matches if _norm(c.name) == needle]
            if len(same) == 1:
                matches = same
        if len(matches) > 1:
            listing = ", ".join(f"{c.name} [{_kind_of(c)}, id {c.id}]" for c in matches[:6])
            raise Refusal(f"Several channels match \"{wanted}\": {listing}. Pick the one they most likely mean and retry with its ID; "
                          "only ask them if you truly can't tell.")
        channel = matches[0] if matches else None
    if channel is None:
        names = ", ".join(c.name for c in list(guild.channels)[:15] if not isinstance(c, discord.CategoryChannel))
        raise Refusal(f"I couldn't find a channel called \"{wanted}\". Channels I can see: {names or 'none'}. Retry with the right name or ID.")
    return channel


def _kind_of(channel) -> str:
    return {discord.ChannelType.text: "text channel", discord.ChannelType.voice: "voice channel", discord.ChannelType.category: "category",
            discord.ChannelType.news: "announcement channel", discord.ChannelType.forum: "forum", discord.ChannelType.stage_voice: "stage channel",
            discord.ChannelType.public_thread: "thread", discord.ChannelType.private_thread: "private thread",
            discord.ChannelType.news_thread: "thread"}.get(channel.type, "channel")


def _count(args: dict, key: str, low: int, high: int) -> int | None:
    if args.get(key) in (None, ""):
        return None
    try:
        return max(low, min(int(args[key]), high))
    except (TypeError, ValueError):
        raise Refusal(f"{key} should be a number.")



def _overview(guild: discord.Guild, bot: discord.Client) -> str:
    """A compact picture of the server for the AI: structure, roles and what July may do here."""
    owner = guild.owner
    out = [f"Server: {guild.name} (ID {guild.id}). Owner: {getattr(owner, 'name', None) or guild.owner_id}. "
           f"Members: {guild.member_count}. Created {guild.created_at:%Y-%m-%d}. Boost level {guild.premium_tier} ({guild.premium_subscription_count} boosts). "
           f"Emojis: {len(guild.emojis)}, stickers: {len(guild.stickers)}."]
    if guild.description:
        out.append(f"Description: {guild.description[:200]}")
    if guild.features:
        out.append("Features: " + ", ".join(sorted(f.lower() for f in guild.features)[:12]))
    me = guild.me
    if me is not None:
        perms = me.guild_permissions
        have = [n for n in ("administrator", "manage_guild", "manage_channels", "manage_roles", "kick_members", "ban_members",
                            "moderate_members", "manage_messages", "manage_threads", "mute_members") if getattr(perms, n)]
        out.append("July's permissions here: " + (", ".join(have) or "none of the moderation ones") + ".")
    out.append("Channels:")
    loose = [c for c in guild.channels if not isinstance(c, discord.CategoryChannel) and c.category is None]

    def line(c) -> str:
        topic = getattr(c, "topic", None)
        return f"  - {c.name} ({_kind_of(c)}, ID {c.id})" + (f": {topic[:70]}" if topic else "")

    for c in sorted(loose, key=lambda c: c.position):
        out.append(line(c))
    for cat in sorted(guild.categories, key=lambda c: c.position):
        out.append(f"- Category {cat.name} (ID {cat.id})")
        out.extend(line(c) for c in sorted(cat.channels, key=lambda c: c.position))
    roles = [r for r in sorted(guild.roles, key=lambda r: -r.position) if not r.is_default()]
    out.append(f"Roles ({len(roles)}), highest first: " + ", ".join(
        f"{r.name}{' (bot)' if r.managed else ''}" + (f" [{len(r.members)}]" if r.members else "") for r in roles[:40]))
    text = "\n".join(out)
    return text[:6000] + ("\n(cut: the server is big)" if len(text) > 6000 else "")


async def _members(guild: discord.Guild, args: dict) -> str:
    limit = _count(args, "limit", 1, 25) or 15
    query = str(args.get("query") or "").strip()
    role_name = str(args.get("role") or "").strip().lower().lstrip("@")
    pool = list(guild.members)
    if role_name:
        role = next((r for r in guild.roles if r.name.lower() == role_name), None) or \
            next((r for r in guild.roles if role_name in r.name.lower() and not r.is_default()), None)
        if role is None:
            raise Refusal(f"There's no role called \"{args.get('role')}\".")
        pool = list(role.members)
    if query:
        found = _ID.search(query)
        needle = query.lstrip("@").lower()
        pool = [m for m in pool if (found and m.id == int(found.group())) or needle in m.name.lower() or needle in m.display_name.lower()]
        if not pool and not role_name:
            try:
                pool = await guild.query_members(query=needle[:100], limit=limit, cache=True)
            except Exception:
                pool = []
    if not pool:
        return "No matching members that I can see." + ("" if guild.chunked else " (I can only see a part of the member list.)")
    rows = [f"- {m.display_name} (@{m.name}, ID {m.id}){' [bot]' if m.bot else ''}, top role {m.top_role.name}, joined "
            f"{m.joined_at:%Y-%m-%d}" if m.joined_at else f"- {m.display_name} (@{m.name}, ID {m.id})" for m in pool[:limit]]
    note = "" if guild.chunked else " I can only see part of the member list, so the real number may be bigger."
    return f"{len(pool)} matching member(s) (server has {guild.member_count}).{note}\n" + "\n".join(rows)


async def _read_channel(guild: discord.Guild, bot: discord.Client, args: dict) -> str:
    channel = _find_channel(guild, args.get("channel"))
    if not hasattr(channel, "history"):
        raise Refusal(f"{channel.name} isn't a channel with messages I can read.")
    limit = _count(args, "limit", 1, 15) or 10
    lines = []
    try:
        async for m in channel.history(limit=limit):
            who = "me (July)" if m.author.id == bot.user.id else m.author.display_name
            text = (m.content or "").replace("\n", " ").strip()
            if m.attachments:
                text += f" [{len(m.attachments)} attachment(s)]"
            if m.embeds and not text:
                text = "[embed]"
            lines.append(f"- {m.created_at:%m-%d %H:%M} {who}: {text[:200]}")
    except discord.Forbidden:
        raise _forbidden(f"read #{channel.name}")
    if not lines:
        return f"#{channel.name} has no messages I can see."
    return f"Latest messages in #{channel.name}, newest first:\n" + "\n".join(lines)



async def _channel_for(bot: discord.Client, message, guild, wanted) -> discord.abc.Messageable:
    """The channel an action is about: the one they named, else the one the conversation is in (a server channel or a DM)."""
    if wanted and guild is None:
        raise Refusal("I can only pick channels by name inside a server.")
    if wanted:
        return _find_channel(guild, wanted)
    cid = getattr(message.channel, "id", 0)
    channel = bot.get_channel(cid)
    if channel is None and cid:
        try:
            channel = await bot.fetch_channel(cid)
        except discord.HTTPException:
            channel = None
    if channel is None and hasattr(message.channel, "history"):
        channel = message.channel   # a DM the bot hasn't cached
    if channel is None:
        raise Refusal("I can't tell which channel you mean. Tell me its name.")
    return channel


def _find_role(guild: discord.Guild, text) -> discord.Role:
    wanted = str(text or "").strip().lstrip("@")
    found = _ID.search(wanted)
    role = guild.get_role(int(found.group())) if found else None
    if role is None:
        needle = wanted.lower()
        matches = [r for r in guild.roles if r.name.lower() == needle] or [r for r in guild.roles if needle and needle in r.name.lower()]
        if len(matches) > 1:
            raise Refusal("Several roles match: " + ", ".join(r.name for r in matches[:5]) + ". Which one?")
        role = matches[0] if matches else None
    if role is None:
        raise Refusal(f"I couldn't find a role called \"{wanted}\".")
    return role


def _check_role(guild: discord.Guild, role: discord.Role):
    if role.is_default():
        raise Refusal("That's @everyone, I can't change it.")
    if role.managed:
        raise Refusal(f"**{role.name}** is managed by an integration or bot, so Discord won't let me hand it out or remove it.")
    me = guild.me
    if me is not None and role >= me.top_role:
        raise Refusal(f"**{role.name}** is above or equal to my highest role, so I can't touch it. Move my role higher in Server Settings > Roles.")


def _colour(text) -> discord.Colour:
    t = str(text or "").strip().lstrip("#").lower()
    names = {"red": 0xE74C3C, "green": 0x2ECC71, "blue": 0x3498DB, "yellow": 0xF1C40F, "orange": 0xE67E22, "purple": 0x9B59B6,
             "pink": 0xFF69B4, "white": 0xFFFFFF, "black": 0x010101, "gold": 0xF5C518, "teal": 0x1ABC9C, "grey": 0x95A5A6, "gray": 0x95A5A6}
    if t in names:
        return discord.Colour(names[t])
    if re.fullmatch(r"[0-9a-f]{6}", t):
        return discord.Colour(int(t, 16))
    raise Refusal("I need a colour name (like red) or a hex code (like ff8800).")


async def run(name: str, args: dict, message: discord.Message, bot: discord.Client, allowed: frozenset,
              home_channel_id: int, keep_channels: frozenset) -> dict:
    """Execute one tool. Always returns {"ok", "summary"}; refusals come back as ok=False with the reason."""
    try:
        try:
            guild = guild_for(bot, message, home_channel_id)
        except Refusal:
            if name not in ("delete_my_messages", "send_message"):
                raise
            guild = None  # these two also work in a DM
        reason = _reason(message)
        protected = allowed

        if name == "delete_my_messages":
            count = _count(args, "count", 1, 50) or 5
            channel = await _channel_for(bot, message, guild, args.get("channel"))
            mine = []
            try:
                async for m in channel.history(limit=300):
                    if bot.user and m.author.id == bot.user.id:
                        mine.append(m)
                        if len(mine) >= count:
                            break
            except discord.Forbidden:
                raise _forbidden("read that channel's history")
            if not mine:
                return {"ok": True, "summary": "I have no messages of mine in the recent history there."}
            done = 0
            for m in mine:
                try:
                    await m.delete()
                    done += 1
                except discord.NotFound:
                    done += 1
                except discord.Forbidden:
                    break
            return {"ok": True, "summary": f"Deleted {done} of my recent message(s) in {getattr(channel, 'name', 'this chat') if guild else 'this chat'}."}

        if name == "purge_messages":
            count = _count(args, "count", 1, 100) or 10
            channel = await _channel_for(bot, message, guild, args.get("channel"))
            if not hasattr(channel, "purge") or getattr(channel, "guild", None) is None:
                raise Refusal("I can only clear messages in a server channel (in DMs I can only delete my own).")
            _need(guild, "manage_messages", "read_message_history", channel=channel, doing="delete messages")
            who = None
            if args.get("from_user"):
                who = await find_member(guild, str(args["from_user"]))
            word = str(args.get("contains") or "").strip().lower()[:100]
            after = discord.utils.utcnow() - timedelta(days=13)  # Discord only bulk-deletes messages under 14 days old

            taken = {"n": 0}

            def check(m: discord.Message) -> bool:
                if m.pinned or (who is not None and m.author.id != who.id) or (word and word not in (m.content or "").lower()):
                    return False
                if taken["n"] >= count:  # never delete more than the number asked for
                    return False
                taken["n"] += 1
                return True

            async def do():
                try:
                    deleted = await channel.purge(limit=count if (who is None and not word) else 300, check=check, after=after, bulk=True, reason=reason)
                except discord.Forbidden:
                    raise _forbidden("delete those messages")
                return f"✅ Deleted {len(deleted)} message(s) in {channel.mention}."

            what = f"the last {count} message(s)" + (f" from **{_display(who)}**" if who else "") + (f" containing \"{word}\"" if word else "")
            return await _ask(message, allowed, f"Delete {what} in {channel.mention}? Pinned messages stay, and it can't be undone.", do)

        if name == "send_message":
            text = str(args.get("text") or "").strip()
            if not text:
                raise Refusal("What should I say?")
            channel = await _channel_for(bot, message, guild, args.get("channel"))
            if hasattr(channel, "guild") and channel.guild is not None:
                _need(guild, "send_messages", "view_channel", channel=channel, doing="send a message there")
            try:
                await channel.send(text[:1900], allowed_mentions=discord.AllowedMentions.none())
            except discord.Forbidden:
                raise _forbidden("post there")
            return {"ok": True, "summary": f"Posted the message in {getattr(channel, 'mention', 'this chat')}."}

        if name in ("add_role", "remove_role"):
            _need(guild, "manage_roles", doing="change roles")
            member = await find_member(guild, str(args.get("user", "")))
            role = _find_role(guild, args.get("role"))
            _check_role(guild, role)
            adding = name == "add_role"
            if adding == (role in member.roles):
                return {"ok": True, "summary": f"{_display(member)} " + ("already has" if adding else "does not have") + f" the {role.name} role."}
            try:
                await (member.add_roles if adding else member.remove_roles)(role, reason=reason)
            except discord.Forbidden:
                raise _forbidden("change that member's roles")
            return {"ok": True, "summary": f"{'Gave' if adding else 'Removed'} the {role.name} role {'to' if adding else 'from'} {_display(member)}."}

        if name == "create_role":
            _need(guild, "manage_roles", doing="create roles")
            rname = re.sub(r"\s+", " ", str(args.get("name") or "")).strip()[:100]
            if not rname:
                raise Refusal("What should the role be called?")
            kwargs = {"name": rname, "hoist": bool(args.get("hoist")), "mentionable": bool(args.get("mentionable")), "reason": reason}
            if args.get("color"):
                kwargs["colour"] = _colour(args["color"])
            try:
                role = await guild.create_role(**kwargs)  # never any permissions: I won't hand out powers
            except discord.Forbidden:
                raise _forbidden("create roles")
            return {"ok": True, "summary": f"Created the role **{role.name}** (no special permissions) in {guild.name}."}

        if name == "delete_role":
            _need(guild, "manage_roles", doing="delete roles")
            role = _find_role(guild, args.get("role"))
            _check_role(guild, role)

            async def do():
                try:
                    await role.delete(reason=reason)
                except discord.Forbidden:
                    raise _forbidden("delete that role")
                return f"✅ Deleted the role **{role.name}**."

            return await _ask(message, allowed, f"Delete the role **{role.name}** from **{guild.name}**? Everyone loses it, and it can't be undone.", do)

        if name == "set_nickname":
            _need(guild, "manage_nicknames", doing="change nicknames")
            member = await find_member(guild, str(args.get("user", "")))
            if member.id == guild.owner_id:
                raise Refusal("Discord doesn't let me change the server owner's nickname.")
            nick = re.sub(r"\s+", " ", str(args.get("nickname") or "")).strip()[:32] or None
            try:
                await member.edit(nick=nick, reason=reason)
            except discord.Forbidden:
                raise _forbidden("change that nickname")
            return {"ok": True, "summary": (f"Set the nickname of {_display(member)} to {nick}." if nick else f"Reset the nickname of {_display(member)}.")}

        if name == "lock_channel":
            channel = await _channel_for(bot, message, guild, args.get("channel"))
            if not isinstance(channel, (discord.TextChannel, discord.ForumChannel)):
                raise Refusal("I can lock text, announcement and forum channels.")
            _need(guild, "manage_roles", "manage_channels", channel=channel, doing="lock channels")
            locking = str(args.get("action") or "lock").lower() != "unlock"
            overwrite = channel.overwrites_for(guild.default_role)
            if isinstance(channel, discord.ForumChannel):
                overwrite.create_public_threads = False if locking else None
                overwrite.send_messages_in_threads = False if locking else None
            else:
                overwrite.send_messages = False if locking else None
            try:
                await channel.set_permissions(guild.default_role, overwrite=overwrite, reason=reason)
            except discord.Forbidden:
                raise _forbidden("lock that channel")
            return {"ok": True, "summary": f"{'Locked' if locking else 'Unlocked'} {channel.mention}: everyone {'can no longer talk' if locking else 'can talk again'} there (roles with their own permission still can)."}

        if name == "create_invite":
            channel = await _channel_for(bot, message, guild, args.get("channel")) if args.get("channel") else \
                next((c for c in guild.text_channels if c.permissions_for(guild.me).create_instant_invite), None)
            if channel is None or not hasattr(channel, "create_invite"):
                raise Refusal("I need a channel to make the invite for, and the Create Invite permission there.")
            _need(guild, "create_instant_invite", channel=channel, doing="create invites")
            hours = _count(args, "hours", 1, 168) or 24
            uses = _count(args, "max_uses", 0, 100) or 0
            try:
                invite = await channel.create_invite(max_age=hours * 3600, max_uses=uses, unique=True, reason=reason)
            except discord.Forbidden:
                raise _forbidden("create an invite")
            return {"ok": True, "summary": f"Invite for {channel.mention}: {invite.url} (valid {hours}h, {'unlimited uses' if not uses else f'{uses} use(s)'})."}

        if name == "move_member":
            _need(guild, "move_members", doing="move members in voice")
            member = await find_member(guild, str(args.get("user", "")))
            if member.voice is None or member.voice.channel is None:
                raise Refusal(f"{_display(member)} isn't in a voice channel right now.")
            target = None
            if args.get("channel"):
                target = _find_channel(guild, args["channel"])
                if not isinstance(target, (discord.VoiceChannel, discord.StageChannel)):
                    raise Refusal("That isn't a voice or stage channel.")
            try:
                await member.move_to(target, reason=reason)
            except discord.Forbidden:
                raise _forbidden("move them")
            return {"ok": True, "summary": f"{'Moved ' + _display(member) + ' to ' + target.name if target else 'Disconnected ' + _display(member) + ' from voice'}."}

        if name == "server_overview":
            return {"ok": True, "summary": _overview(guild, bot)}

        if name == "list_members":
            return {"ok": True, "summary": await _members(guild, args)}

        if name == "read_channel":
            return {"ok": True, "summary": await _read_channel(guild, bot, args)}

        if name in ("kick_member", "ban_member"):
            ban = name == "ban_member"
            who = str(args.get("user", ""))
            member = None
            try:
                member = await find_member(guild, who)
            except Refusal:
                if not (ban and _ID.search(who)):
                    raise  # a ban may target someone who already left, by ID
            target_id = member.id if member else int(_ID.search(who).group())
            check_target(member or discord.Object(id=target_id), guild, bot, protected)
            label = _display(member) if member else f"user ID {target_id}"
            why = str(args.get("reason") or "").strip()[:200]

            async def do():
                try:
                    if ban:
                        await guild.ban(discord.Object(id=target_id), reason=(f"{why} | " if why else "") + reason, delete_message_seconds=0)
                    else:
                        await member.kick(reason=(f"{why} | " if why else "") + reason)
                except discord.Forbidden:
                    raise _forbidden("ban them" if ban else "kick them")
                return f"✅ {'Banned' if ban else 'Kicked'} {label}."

            return await _ask(message, allowed, f"{'Ban' if ban else 'Kick'} **{label}** from **{guild.name}**? "
                              + (f"Reason: {why}" if why else ""), do)

        if name == "unban_member":
            who = str(args.get("user", "")).strip()
            if not who:
                raise Refusal("Who should I unban? I need a name or ID.")
            needle = who.lstrip("@").lower()
            found = _ID.search(who)
            match = None
            try:
                async for entry in guild.bans(limit=1000):
                    user = entry.user
                    if (found and user.id == int(found.group())) or (not found and needle in {user.name.lower(), (user.global_name or "").lower()}):
                        match = user
                        break
            except discord.Forbidden:
                raise _forbidden("read the ban list")
            if match is None:
                raise Refusal(f"\"{who}\" isn't in this server's ban list.")
            try:
                await guild.unban(match, reason=reason)
            except discord.Forbidden:
                raise _forbidden("unban them")
            return {"ok": True, "summary": f"Unbanned {_display(match)}. They can rejoin with a new invite."}

        if name in ("mute_member", "unmute_member"):
            muting = name == "mute_member"
            member = await find_member(guild, str(args.get("user", "")))
            check_target(member, guild, bot, protected)
            voice_only = bool(args.get("voice_only"))
            try:
                if voice_only:
                    if member.voice is None:
                        raise Refusal(f"{member.display_name} isn't in a voice channel, so I can't voice-mute them. Use a normal mute (timeout) instead.")
                    await member.edit(mute=muting, reason=reason)
                    return {"ok": True, "summary": f"{'Voice-muted' if muting else 'Voice-unmuted'} {_display(member)}."}
                if muting:
                    try:
                        minutes = int(args.get("minutes") or 10)
                    except (TypeError, ValueError):
                        minutes = 10
                    minutes = max(1, min(minutes, MAX_TIMEOUT_MINUTES))
                    await member.timeout(timedelta(minutes=minutes), reason=reason)
                    return {"ok": True, "summary": f"Muted {_display(member)} (timeout: can't chat or speak) for {minutes} minute(s)."}
                await member.timeout(None, reason=reason)
                return {"ok": True, "summary": f"Unmuted {_display(member)} (timeout removed)."}
            except discord.Forbidden:
                raise _forbidden("mute them" if muting else "unmute them")

        if name == "create_channel":
            raw = re.sub(r"\s+", " ", str(args.get("name") or "")).strip()[:100]
            if not raw:
                raise Refusal("What should the channel be called?")
            kind = _kind(args.get("kind"), "text")
            if kind not in CHANNEL_KINDS:
                raise Refusal("I can make text, voice, announcement, forum, stage and category channels, and threads.")
            if kind != "thread":
                _need(guild, "manage_channels", doing=f"create a {kind} channel")
            category = None
            made_category = False
            if args.get("category") and kind not in ("category", "thread"):
                try:
                    category = _find_category(guild, args["category"])
                except Refusal:
                    # "put it under Games" when Games doesn't exist yet: make it, so one request is enough
                    try:
                        category = await guild.create_category(re.sub(r"\s+", " ", str(args["category"])).strip()[:100], reason=reason)
                        made_category = True
                    except discord.Forbidden:
                        raise _forbidden("create the category")
            topic = str(args.get("topic") or "")[:1024] or None
            slowmode = _count(args, "slowmode_seconds", 0, MAX_SLOWMODE)
            limit = _count(args, "user_limit", 0, 99)
            nsfw = bool(args.get("nsfw"))
            try:
                if kind == "thread":
                    parent = _find_channel(guild, args.get("parent") or "")
                    _need(guild, "create_private_threads" if args.get("private") else "create_public_threads", "send_messages_in_threads",
                          channel=parent, doing="create a thread")
                    if isinstance(parent, discord.ForumChannel):
                        created = await parent.create_thread(name=raw, content=topic or "Thread started by July", reason=reason)
                        channel = created.thread
                    elif isinstance(parent, discord.TextChannel):
                        private = bool(args.get("private"))
                        channel = await parent.create_thread(
                            name=raw, type=discord.ChannelType.private_thread if private else discord.ChannelType.public_thread,
                            reason=reason, invitable=False if private else discord.utils.MISSING)
                    else:
                        raise Refusal("Threads go inside a text, announcement or forum channel. Which one?")
                elif kind == "voice":
                    channel = await guild.create_voice_channel(raw, category=category, user_limit=limit or 0, reason=reason)
                elif kind == "stage":
                    channel = await guild.create_stage_channel(raw, category=category, reason=reason)  # Discord sets a stage's topic when it goes live
                elif kind == "forum":
                    channel = await guild.create_forum(raw, category=category, topic=topic, nsfw=nsfw, slowmode_delay=slowmode or 0, reason=reason)
                elif kind == "category":
                    channel = await guild.create_category(raw, reason=reason)
                else:
                    channel = await guild.create_text_channel(raw, category=category, topic=topic, nsfw=nsfw, slowmode_delay=slowmode or 0,
                                                              news=(kind == "announcement"), reason=reason)
            except discord.Forbidden:
                raise _forbidden("create channels" if kind != "thread" else "create threads")
            except discord.HTTPException as exc:
                if kind in ("announcement", "forum", "stage") and exc.status == 400:
                    raise Refusal(f"Discord won't make {kind} channels here: the server needs Community turned on for that.")
                raise
            where = (f" under **{category.name}**" + (" (I made that category too)" if made_category else "")) if category else ""
            return {"ok": True, "summary": f"Created the {_kind_of(channel)} {channel.mention if hasattr(channel, 'mention') else channel.name}{where} in {guild.name}."}

        if name == "move_channel":
            _need(guild, "manage_channels", doing="move channels")
            channel = _find_channel(guild, args.get("channel"), _kind(args.get("kind"), None))
            if isinstance(channel, discord.Thread):
                raise Refusal("Threads can't be moved; they belong to the channel they were made in.")
            is_category = isinstance(channel, discord.CategoryChannel)
            target = None
            category = channel.category
            if args.get("category") and not is_category:
                wanted = str(args["category"]).strip().lower()
                if wanted in ("none", "no category", "nothing", "out"):
                    category = None
                else:
                    category = target = _find_category(guild, args["category"])
            placement = str(args.get("position") or "").strip().lower()
            ref = _find_channel(guild, args["relative_to"]) if args.get("relative_to") else None
            if ref is not None and ref.id == channel.id:
                raise Refusal("A channel can't be placed relative to itself.")
            where = ""
            try:
                if ref is not None and not isinstance(ref, discord.Thread):
                    after = placement in ("below", "after", "under")
                    kwargs = {"after": ref} if after else {"before": ref}
                    if not is_category:
                        kwargs["category"] = ref.category if not isinstance(ref, discord.CategoryChannel) else category
                    await channel.move(reason=reason, **kwargs)
                    where = f"{'below' if after else 'above'} **{ref.name}**"
                elif placement in ("top", "first", "beginning"):
                    await channel.move(beginning=True, reason=reason, **({} if is_category else {"category": category}))
                    where = "to the top"
                elif placement in ("bottom", "last", "end") or target is not None or args.get("category"):
                    await channel.move(end=True, reason=reason, **({} if is_category else {"category": category}))
                    where = "to the bottom"
                elif placement.isdigit():
                    await channel.edit(position=int(placement), reason=reason)
                    where = f"to position {int(placement)}"
                else:
                    raise Refusal("Say where to put it: a category, top or bottom, or above or below another channel.")
            except discord.Forbidden:
                raise _forbidden("move channels")
            into = f" into **{category.name}**" if category and not is_category else (" out of its category" if not category and not is_category else "")
            return {"ok": True, "summary": f"Moved {channel.name}{into} {where}.".replace("  ", " ")}

        if name == "edit_channel":
            channel = _find_channel(guild, args.get("channel"), _kind(args.get("kind"), None))
            _need(guild, "manage_threads" if isinstance(channel, discord.Thread) else "manage_channels", channel=channel if isinstance(channel, discord.Thread) else None,
                  doing="edit that thread" if isinstance(channel, discord.Thread) else "edit channels")
            changes: dict = {}
            thread = isinstance(channel, discord.Thread)
            if args.get("new_name"):
                changes["name"] = re.sub(r"\s+", " ", str(args["new_name"])).strip()[:100]
            if "topic" in args and not thread:
                if isinstance(channel, discord.StageChannel):
                    raise Refusal("A stage channel's topic is set when a stage is started, so I can't change it here.")
                if not isinstance(channel, (discord.TextChannel, discord.ForumChannel)):
                    raise Refusal(f"A {_kind_of(channel)} has no topic.")
                changes["topic"] = str(args.get("topic") or "")[:1024] or None
            slowmode = _count(args, "slowmode_seconds", 0, MAX_SLOWMODE)
            if slowmode is not None:
                if not isinstance(channel, (discord.TextChannel, discord.ForumChannel, discord.Thread)):
                    raise Refusal(f"A {_kind_of(channel)} has no slowmode.")
                changes["slowmode_delay"] = slowmode
            if "nsfw" in args and args["nsfw"] is not None:
                if not isinstance(channel, (discord.TextChannel, discord.ForumChannel, discord.VoiceChannel)):
                    raise Refusal(f"A {_kind_of(channel)} has no age-restriction setting.")
                changes["nsfw"] = bool(args["nsfw"])
            limit = _count(args, "user_limit", 0, 99)
            if limit is not None:
                if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
                    raise Refusal("Only voice and stage channels have a user limit.")
                changes["user_limit"] = limit
            bitrate = _count(args, "bitrate_kbps", 8, 384)
            if bitrate is not None:
                if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
                    raise Refusal("Only voice and stage channels have a bitrate.")
                changes["bitrate"] = bitrate * 1000
            for key in ("archived", "locked"):
                if args.get(key) is not None:
                    if not thread:
                        raise Refusal(f"Only threads can be {key}.")
                    changes[key] = bool(args[key])
            if not changes:
                raise Refusal("What should I change? I can rename it or change its topic, slowmode, age restriction, user limit or bitrate.")
            try:
                await channel.edit(reason=reason, **changes)
            except discord.Forbidden:
                raise _forbidden("edit that channel")
            except discord.HTTPException as exc:
                if exc.status == 400 and "bitrate" in changes:
                    raise Refusal("Discord won't allow that bitrate on this server (higher ones need server boosts).")
                raise
            parts = {"name": "name", "topic": "topic", "slowmode_delay": "slowmode", "nsfw": "age restriction", "user_limit": "user limit",
                     "bitrate": "bitrate", "archived": "archived state", "locked": "locked state"}
            return {"ok": True, "summary": f"Updated {_kind_of(channel)} {channel.name}: " + ", ".join(parts[k] for k in changes) + "."}

        if name == "delete_channel":
            channel = _find_channel(guild, args.get("channel"), _kind(args.get("kind"), None))
            _need(guild, "manage_threads" if isinstance(channel, discord.Thread) else "manage_channels", channel=channel if isinstance(channel, discord.Thread) else None,
                  doing="delete that thread" if isinstance(channel, discord.Thread) else "delete channels")
            protected_channels = keep_channels | {c.id for c in (guild.rules_channel, guild.public_updates_channel, guild.system_channel) if c}
            if channel.id in protected_channels:
                raise Refusal("I won't delete that one: it's my own chat/voice channel or a channel the server needs.")

            async def do():
                gone = 0
                try:
                    if isinstance(channel, discord.CategoryChannel) and args.get("include_channels"):
                        for child in list(channel.channels):
                            if child.id in protected_channels:
                                continue   # my own channels and the ones the server needs stay (they become uncategorized)
                            await child.delete(reason=reason)
                            gone += 1
                    await channel.delete(reason=reason)
                except discord.Forbidden:
                    raise _forbidden("delete that channel")
                inside = f" and the {gone} channel(s) inside it" if gone else ""
                return f"✅ Deleted **{channel.name}**{inside}."

            return await _ask(message, allowed, f"Delete the channel **{channel.name}** from **{guild.name}**? This can't be undone.", do)

        if name == "manage_channels":
            steps = args.get("steps") or []
            if not isinstance(steps, list) or not steps:
                raise Refusal("Give me the steps to do.")
            results = []
            ok_count = 0
            for number, step in enumerate(steps[:25], 1):
                if not isinstance(step, dict):
                    continue
                action = str(step.get("action", "")).strip().lower()
                tool = {"create": "create_channel", "make": "create_channel", "add": "create_channel", "edit": "edit_channel", "rename": "edit_channel",
                        "update": "edit_channel", "move": "move_channel", "delete": "delete_channel", "remove": "delete_channel"}.get(action)
                if tool is None:
                    results.append(f"{number}. ❌ unknown action \"{action}\"")
                    continue
                sub_args = {k: v for k, v in step.items() if k != "action" and v not in (None, "")}
                done = await run(tool, sub_args, message, bot, allowed, home_channel_id, keep_channels)
                ok_count += bool(done["ok"])
                results.append(f"{number}. {'✅' if done['ok'] else '❌'} {done['summary']}")
            more = f" ({len(steps) - 25} extra steps were skipped, the limit is 25)" if len(steps) > 25 else ""
            failed = len(results) - ok_count
            head = f"Did {ok_count} of {len(results)} steps{more}."
            tail = " Retry only the failed steps (fix them from the reason shown)." if failed else ""
            return {"ok": failed == 0, "summary": head + tail + "\n" + "\n".join(results)}

        return {"ok": False, "summary": "Unknown action."}
    except Refusal as exc:
        return {"ok": False, "summary": str(exc)}
    except discord.HTTPException as exc:
        detail = str(getattr(exc, "text", "") or "")[:140]
        log.warning("Server action %s failed (HTTP %s, code %s): %s", name, exc.status, getattr(exc, "code", "?"), detail)
        return {"ok": False, "summary": f"Discord refused (HTTP {exc.status}" + (f": {detail}" if detail else "") + ")."}
    except Exception as exc:
        log.warning("Server action %s crashed", name, exc_info=True)
        return {"ok": False, "summary": f"Something broke while doing that ({type(exc).__name__}: {str(exc)[:120]})."}
