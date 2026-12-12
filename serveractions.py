"""Server administration the AI can do for the owner: kick, ban, unban, mute, create and delete channels.

Nothing here is reachable except through the owner's own messages (main.walle_tool checks ALLOWED first). Harmless or
easily reversed actions run at once; kicking, banning and deleting a channel wait for a Confirm button press, so a
misheard name can't do damage. Members on the protected list (the owners, the bot, the server owner) are never touched.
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
    return f"Requested by {message.author} through R2-B0"[:500]


def guild_for(bot: discord.Client, message: discord.Message, home_channel_id: int) -> discord.Guild:
    """The server an action applies to: where the owner is talking, else the home channel's server, else the only one."""
    if message.guild is not None:
        return message.guild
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


_ask = ask


def _display(member) -> str:
    name = getattr(member, "display_name", None) or getattr(member, "name", None) or "that user"
    return f"{name} ({member.id})"


async def run(name: str, args: dict, message: discord.Message, bot: discord.Client, allowed: frozenset,
              home_channel_id: int, keep_channels: frozenset) -> dict:
    """Execute one tool. Always returns {"ok", "summary"}; refusals come back as ok=False with the reason."""
    try:
        guild = guild_for(bot, message, home_channel_id)
        reason = _reason(message)
        protected = allowed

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
            kind = str(args.get("kind") or "text").lower()
            category = None
            if args.get("category"):
                wanted = str(args["category"]).strip().lower()
                category = next((c for c in guild.categories if c.name.lower() == wanted), None) or \
                    next((c for c in guild.categories if wanted in c.name.lower()), None)
                if category is None:
                    raise Refusal(f"There's no category called \"{args['category']}\".")
            try:
                if kind == "voice":
                    channel = await guild.create_voice_channel(raw, category=category, reason=reason)
                elif kind == "category":
                    channel = await guild.create_category(raw, reason=reason)
                else:
                    channel = await guild.create_text_channel(raw, category=category, reason=reason)
            except discord.Forbidden:
                raise _forbidden("create channels")
            return {"ok": True, "summary": f"Created the {kind} channel {channel.mention if hasattr(channel, 'mention') else channel.name} in {guild.name}."}

        if name == "delete_channel":
            wanted = str(args.get("channel") or "").strip()
            found = _ID.search(wanted)
            if found:
                channel = guild.get_channel(int(found.group()))
            else:
                needle = wanted.lstrip("#").lower()
                matches = [c for c in guild.channels if c.name.lower() == needle] or [c for c in guild.channels if needle and needle in c.name.lower()]
                if len(matches) > 1:
                    raise Refusal("Several channels match: " + ", ".join(f"{c.name} ({c.id})" for c in matches[:5]) + ". Ask which one.")
                channel = matches[0] if matches else None
            if channel is None:
                raise Refusal(f"I couldn't find a channel called \"{wanted}\".")
            protected_channels = keep_channels | {c.id for c in (guild.rules_channel, guild.public_updates_channel, guild.system_channel) if c}
            if channel.id in protected_channels:
                raise Refusal("I won't delete that one: it's my own chat/voice channel or a channel the server needs.")

            async def do():
                try:
                    await channel.delete(reason=reason)
                except discord.Forbidden:
                    raise _forbidden("delete that channel")
                return f"✅ Deleted **{channel.name}**."

            return await _ask(message, allowed, f"Delete the channel **{channel.name}** from **{guild.name}**? This can't be undone.", do)

        return {"ok": False, "summary": "Unknown action."}
    except Refusal as exc:
        return {"ok": False, "summary": str(exc)}
    except discord.HTTPException as exc:
        log.warning("Server action %s failed (HTTP %s)", name, exc.status)
        return {"ok": False, "summary": f"Discord refused (HTTP {exc.status})."}
