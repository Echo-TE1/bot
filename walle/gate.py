"""Passcode gate: a server can be set so that new members see nothing until they enter a passcode.

How it works. `/gate setup` makes an "Unverified" role that has a "hide this channel" rule on every channel (the one optional landing channel is
shown to it, read only). Everyone who joins afterwards gets that role, so the whole server looks empty to them, and July sends them a direct message with a
button; the button opens a box for the passcode. The right passcode removes the role. Members who were already in the server are never touched
(use `/gate lock` to put one of them behind the gate to try it). Turning the gate off deletes the role, which frees everybody at once.

The passcode is only ever stored as a salted scrypt hash. Five wrong tries lock that person out for 15 minutes.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import re
import time

import discord

log = logging.getLogger("walle.gate")

ROLE_NAME = "Unverified"
COLOR = 0x49365B
MAX_TRIES = 5
LOCKOUT = 15 * 60
MIN_CODE, MAX_CODE = 4, 64
REASON = "Passcode gate"
LANDING_ALLOWS = dict(view_channel=True, read_message_history=True, send_messages=False, add_reactions=False, create_public_threads=False,
                      create_private_threads=False, send_messages_in_threads=False)


def _scrypt(passcode: str, salt: bytes) -> str:
    return hashlib.scrypt(passcode.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32).hex()


def _card(title: str, text: str) -> discord.Embed:
    return discord.Embed(title=title, description=text, color=COLOR)


class GateButton(discord.ui.DynamicItem[discord.ui.Button], template=r"gate:(?P<guild>\d+)"):
    """The 'Enter passcode' button. The server is part of its id, so old messages keep working after a restart."""
    gate: "Gate" = None  # set by Gate.register()

    def __init__(self, guild_id: int):
        super().__init__(discord.ui.Button(label="Enter passcode", emoji="🔑", style=discord.ButtonStyle.primary, custom_id=f"gate:{guild_id}"))
        self.guild_id = guild_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item, match: re.Match[str]):
        return cls(int(match["guild"]))

    async def callback(self, interaction: discord.Interaction):
        await self.gate.press(interaction, self.guild_id)


def gate_view(guild_id: int) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(GateButton(guild_id))
    return view


class PasscodeBox(discord.ui.Modal):
    """The box a member types the passcode into."""

    def __init__(self, gate: "Gate", guild_id: int):
        super().__init__(title="Enter the passcode", timeout=300)
        self.gate, self.guild_id = gate, guild_id
        self.code = discord.ui.TextInput(label="Passcode", max_length=MAX_CODE, required=True)
        self.add_item(self.code)

    async def on_submit(self, interaction: discord.Interaction):
        await self.gate.submit(interaction, self.guild_id, str(self.code.value))


class SetBox(discord.ui.Modal):
    """The operator's box for choosing the passcode: typed twice so a slip can't lock everyone out."""

    def __init__(self, title: str, done):
        super().__init__(title=title, timeout=300)
        self.done = done
        self.first = discord.ui.TextInput(label="New passcode", min_length=MIN_CODE, max_length=MAX_CODE, required=True)
        self.again = discord.ui.TextInput(label="Type it again", min_length=MIN_CODE, max_length=MAX_CODE, required=True)
        self.add_item(self.first)
        self.add_item(self.again)

    async def on_submit(self, interaction: discord.Interaction):
        first, again = str(self.first.value).strip(), str(self.again.value).strip()
        if first != again:
            await interaction.response.send_message(embed=_card("Those don't match", "Nothing was changed. Run the command again."), ephemeral=True)
            return
        if len(first) < MIN_CODE:
            await interaction.response.send_message(embed=_card("Too short", f"Use at least {MIN_CODE} characters."), ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.done(interaction, first)


class Gate:
    def __init__(self, bot: discord.Client, collection):
        self.bot = bot
        self.db = collection
        self.items: dict[int, dict] = {}                    # guild id -> {"role_id", "landing_id", "message_id", "salt", "hash"}
        self._tries: dict[tuple[int, int], list[float]] = {}  # (guild, user) -> [wrong tries, locked until]
        self._registered = False

    async def load(self):
        try:
            self.items = {int(d["_id"]): d for d in await self.db.find({}).to_list(length=200)}
        except Exception as exc:
            log.warning("Could not load the passcode gates (%s)", type(exc).__name__)

    def register(self):
        """Make the passcode button work. July's bot is a plain discord.Client, which has no add_listener, so the member and channel events are
        hooked up by the companion (on_member_join and on_guild_channel_create call join() and channel_created() below)."""
        if self._registered:
            return
        self._registered = True
        GateButton.gate = self
        self.bot.add_dynamic_items(GateButton)

    # --- setting it up ----------------------------------------------------------------

    def has_members_intent(self) -> bool:
        return bool(getattr(self.bot.intents, "members", False))

    async def setup(self, guild: discord.Guild, passcode: str, landing: discord.abc.GuildChannel | None) -> tuple[bool, str]:
        me = guild.me
        perms = me.guild_permissions if me else None
        if perms is None:
            return False, "I can't see my own permissions in that server."
        missing = [n for n, ok in (("Manage Roles", perms.manage_roles), ("Manage Channels", perms.manage_channels)) if not (ok or perms.administrator)]
        if missing:
            return False, f"I'm missing {' and '.join(missing)} in {guild.name}. Give my role that permission and run it again."
        if not self.has_members_intent():
            return False, "The bot doesn't receive 'member joined' events: the Server Members intent is off (it comes on with WALLE_PRESENCE_ENABLED=true and the matching switch in the Developer Portal)."
        if landing is not None and not isinstance(landing, discord.TextChannel):
            return False, "The landing channel has to be a text channel."
        item = self.items.get(guild.id) or {}
        role = guild.get_role(item["role_id"]) if item.get("role_id") else None
        try:
            if role is None:
                role = await guild.create_role(name=ROLE_NAME, permissions=discord.Permissions.none(), reason=REASON)
            salt = os.urandom(16)
            item.update(role_id=role.id, landing_id=landing.id if landing else 0, salt=salt.hex(), hash=await asyncio.to_thread(_scrypt, passcode, salt))
            self.items[guild.id] = item
            covered, failed = await self.repair(guild)
            await self._landing_message(guild, item, landing)
            await self.db.replace_one({"_id": str(guild.id)}, {"_id": str(guild.id), **item}, upsert=True)
        except discord.Forbidden:
            return False, "Discord refused. My role has to sit above the Unverified role, with Manage Roles and Manage Channels."
        except discord.HTTPException as exc:
            log.warning("Gate setup failed in %s", guild.id, exc_info=True)
            return False, f"Discord stopped me ({exc.status}). Try again in a minute."
        text = (f"The gate is on in **{guild.name}**. {covered} channel(s) are covered: all of them are hidden from the **{ROLE_NAME}** role"
                + (f" except {landing.mention}, which stays visible (read only) with the button, as a backup if someone's DMs are closed" if landing else "")
                + (f". {failed} couldn't be changed: check my permissions there" if failed else "")
                + ". Everyone who joins from now on gets that role and a DM with the passcode box."
                + " People already in the server are not affected: use `/gate lock` to try it on one.")
        return True, text

    async def set_passcode(self, guild: discord.Guild, passcode: str) -> tuple[bool, str]:
        item = self.items.get(guild.id)
        if not item:
            return False, "There's no gate in this server yet. Use `/gate setup`."
        salt = os.urandom(16)
        item.update(salt=salt.hex(), hash=await asyncio.to_thread(_scrypt, passcode, salt))
        try:
            await self.db.replace_one({"_id": str(guild.id)}, {"_id": str(guild.id), **item}, upsert=True)
        except Exception:
            log.warning("Could not save the new passcode", exc_info=True)
            return False, "I couldn't save that (database problem). The old passcode still works."
        return True, "The passcode is changed. People who are waiting need the new one."

    async def teardown(self, guild: discord.Guild) -> str:
        item = self.items.pop(guild.id, None)
        if not item:
            return "There's no gate in this server."
        role = guild.get_role(item.get("role_id", 0))
        if role is not None:
            try:
                await role.delete(reason=REASON + " turned off")   # deleting the role frees everyone who still had it
            except discord.HTTPException:
                log.warning("Could not delete the gate role", exc_info=True)
        await self._drop_landing_message(guild, item)
        try:
            await self.db.delete_one({"_id": str(guild.id)})
        except Exception:
            log.warning("Could not remove the gate from the database", exc_info=True)
        return "The gate is off. The Unverified role is deleted, so nobody is locked out any more."

    # --- channels ---------------------------------------------------------------------

    async def _cover(self, channel: discord.abc.GuildChannel, role: discord.Role, landing_id: int) -> bool:
        want = discord.PermissionOverwrite(**LANDING_ALLOWS) if channel.id == landing_id else discord.PermissionOverwrite(view_channel=False)
        try:
            if channel.overwrites_for(role) == want:
                return True
            await channel.set_permissions(role, overwrite=want, reason=REASON)
            return True
        except discord.HTTPException:
            log.warning("Gate: could not set permissions on #%s", getattr(channel, "name", channel.id))
            return False

    async def repair(self, guild: discord.Guild) -> tuple[int, int]:
        """Make sure every channel hides itself from the Unverified role. Returns (covered, failed)."""
        item = self.items.get(guild.id)
        role = guild.get_role(item["role_id"]) if item else None
        if role is None:
            return 0, 0
        ok = failed = 0
        for channel in list(guild.channels):
            if await self._cover(channel, role, item.get("landing_id", 0)):
                ok += 1
            else:
                failed += 1
        return ok, failed

    async def channel_created(self, channel: discord.abc.GuildChannel):
        item = self.items.get(channel.guild.id)
        role = channel.guild.get_role(item["role_id"]) if item else None
        if role is not None:
            await self._cover(channel, role, item.get("landing_id", 0))

    async def on_ready(self):
        """After (re)connecting: cover channels made while the bot was offline."""
        for guild_id in list(self.items):
            guild = self.bot.get_guild(guild_id)
            if guild is not None:
                try:
                    await self.repair(guild)     # channels made while the bot was offline
                except Exception:
                    log.warning("Gate repair failed in %s", guild_id, exc_info=True)

    # --- messages ---------------------------------------------------------------------

    def _invite_embed(self, guild: discord.Guild) -> discord.Embed:
        return _card(f"🔒 {guild.name} is locked", "Press the button and type the passcode to get in. If you don't have it, ask whoever invited you.")

    async def _drop_landing_message(self, guild: discord.Guild, item: dict):
        channel, message_id = guild.get_channel(item.get("landing_id", 0)), item.get("message_id", 0)
        if channel is not None and message_id:
            try:
                await (await channel.fetch_message(message_id)).delete()
            except discord.HTTPException:
                pass

    async def _landing_message(self, guild: discord.Guild, item: dict, landing: discord.TextChannel | None):
        await self._drop_landing_message(guild, item)
        item["message_id"] = 0
        if landing is not None:
            sent = await landing.send(embed=self._invite_embed(guild), view=gate_view(guild.id))
            item["message_id"] = sent.id

    async def _invite(self, member: discord.Member, item: dict):
        try:
            await member.send(embed=self._invite_embed(member.guild), view=gate_view(member.guild.id))
        except discord.HTTPException:
            if not item.get("landing_id"):
                log.warning("Gate: I couldn't DM %s in %s (their DMs are closed) and there's no landing channel, so they have no way to enter the passcode", member, member.guild.name)

    # --- members ----------------------------------------------------------------------

    async def join(self, member: discord.Member):
        item = self.items.get(member.guild.id)
        if not item or member.bot or member.guild_permissions.administrator:
            return
        role = member.guild.get_role(item["role_id"])
        if role is None:
            log.warning("Gate: the Unverified role is gone in %s; run /gate setup again", member.guild.name)
            return
        try:
            await member.add_roles(role, reason=REASON)
        except discord.HTTPException:
            log.warning("Gate: could not give %s the Unverified role in %s (is my role below it?)", member, member.guild.name)
            return
        await self._invite(member, item)

    async def lock(self, guild: discord.Guild, member: discord.Member) -> tuple[bool, str]:
        item = self.items.get(guild.id)
        role = guild.get_role(item["role_id"]) if item else None
        if role is None:
            return False, "There's no gate in this server yet. Use `/gate setup`."
        if member.bot or member.id == guild.owner_id or member.guild_permissions.administrator:
            return False, "Owners, administrators and bots see every channel whatever roles they have, so the gate can't hide anything from them. Use a normal member."
        try:
            await member.add_roles(role, reason=REASON)
        except discord.HTTPException:
            return False, "I couldn't give them the role. My role must be above Unverified."
        await self._invite(member, item)
        return True, f"{member.mention} is behind the gate now. They got a DM with the passcode box."

    async def unlock(self, guild: discord.Guild, member: discord.Member) -> tuple[bool, str]:
        item = self.items.get(guild.id)
        role = guild.get_role(item["role_id"]) if item else None
        if role is None or role not in member.roles:
            return False, f"{member.mention} isn't behind the gate."
        try:
            await member.remove_roles(role, reason=REASON)
        except discord.HTTPException:
            return False, "I couldn't remove the role."
        return True, f"{member.mention} is let in."

    def status(self, guild: discord.Guild) -> str:
        item = self.items.get(guild.id)
        role = guild.get_role(item["role_id"]) if item else None
        if role is None:
            return "The gate is **off** in this server."
        hidden = sum(1 for c in guild.channels if c.overwrites_for(role).view_channel is False)
        landing = guild.get_channel(item.get("landing_id", 0))
        return (f"The gate is **on**. {hidden} of {len(guild.channels)} channels are hidden from {role.mention}.\n"
                f"Landing channel: {landing.mention if landing else 'none (DM only)'}.\n"
                f"Members I know are waiting: {len(role.members)}.")

    # --- entering the passcode -----------------------------------------------------------

    def _locked_for(self, guild_id: int, user_id: int) -> int:
        entry = self._tries.get((guild_id, user_id))
        return max(0, int(entry[1] - time.time())) if entry else 0

    async def _member(self, guild: discord.Guild, user_id: int) -> discord.Member | None:
        member = guild.get_member(user_id)
        if member is None:
            try:
                member = await guild.fetch_member(user_id)
            except discord.HTTPException:
                return None
        return member

    async def press(self, interaction: discord.Interaction, guild_id: int):
        item, guild = self.items.get(guild_id), self.bot.get_guild(guild_id)
        role = guild.get_role(item["role_id"]) if item and guild else None
        if role is None:
            await interaction.response.send_message(embed=_card("This lock isn't active any more", "Nothing to unlock."), ephemeral=True)
            return
        member = await self._member(guild, interaction.user.id)
        if member is None:
            await interaction.response.send_message(embed=_card("You're not in that server", "Join it first."), ephemeral=True)
            return
        if role not in member.roles:
            await interaction.response.send_message(embed=_card("You're already in", f"{guild.name} is open for you."), ephemeral=True)
            return
        wait = self._locked_for(guild_id, member.id)
        if wait:
            await interaction.response.send_message(embed=_card("Too many wrong tries", f"Try again in {wait // 60 + 1} minute(s)."), ephemeral=True)
            return
        await interaction.response.send_modal(PasscodeBox(self, guild_id))

    async def submit(self, interaction: discord.Interaction, guild_id: int, typed: str):
        await interaction.response.defer(ephemeral=True)
        item, guild = self.items.get(guild_id), self.bot.get_guild(guild_id)
        role = guild.get_role(item["role_id"]) if item and guild else None
        member = await self._member(guild, interaction.user.id) if guild else None
        if role is None or member is None:
            await interaction.followup.send(embed=_card("This lock isn't active any more", "Nothing to unlock."), ephemeral=True)
            return
        if role not in member.roles:
            await interaction.followup.send(embed=_card("You're already in", f"{guild.name} is open for you."), ephemeral=True)
            return
        key = (guild_id, member.id)
        wait = self._locked_for(*key)
        if wait:
            await interaction.followup.send(embed=_card("Too many wrong tries", f"Try again in {wait // 60 + 1} minute(s)."), ephemeral=True)
            return
        got = await asyncio.to_thread(_scrypt, typed.strip(), bytes.fromhex(item["salt"]))
        if not hmac.compare_digest(got, item["hash"]):
            entry = self._tries.setdefault(key, [0, 0.0])
            entry[0] += 1
            if entry[0] >= MAX_TRIES:
                self._tries[key] = [0, time.time() + LOCKOUT]
                log.warning("Gate: %s entered the wrong passcode %d times in %s and is locked out for %d minutes", member, MAX_TRIES, guild.name, LOCKOUT // 60)
                await interaction.followup.send(embed=_card("Wrong passcode", f"That was the last try. Come back in {LOCKOUT // 60} minutes."), ephemeral=True)
            else:
                left = MAX_TRIES - entry[0]
                await interaction.followup.send(embed=_card("Wrong passcode", f"{left} {'try' if left == 1 else 'tries'} left."), ephemeral=True)
            return
        self._tries.pop(key, None)
        try:
            await member.remove_roles(role, reason="Passcode accepted")
        except discord.HTTPException:
            log.warning("Gate: the passcode was right but I couldn't remove the role from %s in %s", member, guild.name)
            await interaction.followup.send(embed=_card("Right passcode, but...", "I couldn't open the server for you. Tell the admins my role has to sit above Unverified."), ephemeral=True)
            return
        await interaction.followup.send(embed=_card(f"Welcome to {guild.name}", "The channels are open now."), ephemeral=True)
        if interaction.message is not None and interaction.guild is None:      # in the DM, the button isn't needed any more
            try:
                await interaction.message.edit(embed=_card(f"✅ You're in {guild.name}", "The passcode was right."), view=None)
            except discord.HTTPException:
                pass
