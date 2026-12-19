"""July slash commands: /ask, /mood, /status, /time, /lookup and more."""

import asyncio
import logging
import re
import time
import typing
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

import discord
from discord import app_commands

from . import lines, userlookup
from .companion import human_duration
from .config import OWNER_TZ
from .countdowns import target_day
from .gate import SetBox

log = logging.getLogger("walle.commands")
WALLE_COLOR = 0x49365B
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
    e = discord.Embed(title=title, description=description, color=WALLE_COLOR)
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
        self.guild_id = interaction.guild_id     # set even when the bot isn't in that server, so an action never lands on a different one
        self.attachments = attachments
        self.content = ""
        self.question = ""   # the /ask text, so a timetable request is recognised
        self.reference = None
        self.mentions: list = []
        self.channel = _InteractionChannel(interaction, private)


def setup(tree: app_commands.CommandTree, walle, *, authorized, everywhere, allowed):
    """Register July's commands. `authorized` and `everywhere` come from main.py."""

    @tree.command(name="ask", description="Ask July anything")
    @everywhere
    @app_commands.describe(question="What do you want to ask?", attachment="A picture, PDF, Word, PowerPoint or text file to read, or a picture or audio file to upload",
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
        msg.question = question
        guest = walle.is_guest(i.user.id)  # the alt while its owner access is off: assets only, never the owner's chat
        try:
            usable = walle._image_attachments(msg)
            pictures = await walle._read_images(usable)
            files = [] if guest else await walle._collect_files(msg, question)
            assets = True  # /ask is locked to the allowed users, and cards outside DMs/home are private
            if guest:
                line = await walle.guest_reply(msg, question, usable, pictures, assets)
            else:
                line = await walle.converse(question, where="through the /ask command", message=msg, usable_images=usable,
                                            pictures=pictures, assets=assets, files=files)
            if line is None:
                await i.followup.send(lines.BUSY, ephemeral=private)
                return
            await i.followup.send(line, ephemeral=private, allowed_mentions=discord.AllowedMentions.none())
            if not guest:
                await walle.record(line)
        finally:
            await walle.finish(msg)  # cards the AI asked for follow its answer (and a timetable request always gets its picture)

    timetable = app_commands.Group(
        name="timetable", description="Your school timetable, read from the picture",
        allowed_contexts=app_commands.AppCommandContext(guild=True, dm_channel=True, private_channel=True),
        allowed_installs=app_commands.AppInstallationType(guild=True, user=True))

    async def _tt_guard(i: discord.Interaction) -> bool:
        if not await authorized(i):
            return False
        if i.user.id not in {walle.owner_id, *walle.guest_ids} or walle.is_guest(i.user.id):
            await i.followup.send(embed=card("Not for you", "The timetable is only for the owner account."), ephemeral=True)
            return False
        return True

    async def _tt_grades(i: discord.Interaction, current: str):
        seen = []
        for entry in walle.timetable.known_classes():
            g = entry.get("grade", "")
            if g and g not in seen and current.lower() in g.lower():
                seen.append(g)
        return [app_commands.Choice(name=g[:100], value=g[:100]) for g in seen[:25]]

    async def _tt_classes(i: discord.Interaction, current: str):
        grade = getattr(i.namespace, "grade", "") or ""
        seen = []
        for entry in walle.timetable.known_classes():
            k = entry.get("klass", "")
            if k and k not in seen and current.lower() in k.lower() and (not grade or entry.get("grade", "").lower() == grade.lower()):
                seen.append(k)
        return [app_commands.Choice(name=k[:100], value=k[:100]) for k in seen[:25]]

    @timetable.command(name="set", description="Choose your grade and class: the timetable is read for that class")
    @app_commands.describe(grade="Your grade, as it appears in the picture", klass="Your class, as it appears in the picture")
    @app_commands.rename(klass="class")
    @app_commands.autocomplete(grade=_tt_grades, klass=_tt_classes)
    async def timetable_set(i: discord.Interaction, grade: str, klass: str):
        if not await _tt_guard(i):
            return
        try:
            label = await walle.timetable.set_class(grade, klass)
            result, source = await walle.timetable.current()
        except ValueError as exc:
            await i.followup.send(embed=card("Couldn't set it", str(exc)), ephemeral=True)
            return
        except Exception as exc:
            await i.followup.send(embed=card(f"Class set to {label}" if "label" in locals() else "Couldn't read it",
                                             f"I saved your class, but reading the timetable failed: {exc}. Try `/timetable rescan`."), ephemeral=True)
            return
        from . import timetable as tt
        await i.followup.send(content=f"your class is {label}. here is the week:", **await tt.pictured(tt.embed_week(result, source), result), ephemeral=True)

    @timetable.command(name="show", description="Show your timetable")
    @app_commands.describe(day="today, tomorrow, a weekday, or the whole week")
    async def timetable_show(i: discord.Interaction, day: typing.Literal["today", "tomorrow", "week", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"] = "today"):
        if not await _tt_guard(i):
            return
        from . import timetable as tt
        now = datetime.now(OWNER_TZ)
        target = None if day == "week" else now if day == "today" else now + timedelta(days=1) if day == "tomorrow" else now + timedelta(days=(tt.DAYS_EN.index(day.capitalize()) - now.weekday()) % 7)
        try:
            result, source = await walle.timetable.current(when=target)     # the picture whose week covers that day (next week's may already be posted)
        except Exception as exc:
            await i.followup.send(embed=card("No timetable", str(exc)), ephemeral=True)
            return
        if day == "week":
            kwargs = await tt.pictured(tt.embed_week(result, source), result)
        else:
            kwargs = await tt.pictured(tt.embed_day(result, target, day.capitalize()), result, target)
        await i.followup.send(**kwargs, ephemeral=True)

    @timetable.command(name="rescan", description="Read your class from the timetable picture again, from scratch")
    async def timetable_rescan(i: discord.Interaction):
        if not await _tt_guard(i):
            return
        from . import timetable as tt

        async def finished(result, source, error):
            if error:
                await i.followup.send(embed=card("Couldn't read it", error), ephemeral=True)
            else:
                await i.followup.send(content="done reading! here is the fresh week:", **await tt.pictured(tt.embed_week(result, source), result), ephemeral=True)

        if not walle.timetable.start_rescan(finished):
            await i.followup.send(embed=card("Already reading it", "I'm still reading the picture. The result arrives here when it's done."), ephemeral=True)
            return
        await i.followup.send(embed=card("Reading it again", "Started! This takes about a minute. The result arrives here when it's done, and the old timetable keeps working meanwhile."), ephemeral=True)

    @timetable.command(name="post", description="Post today's timetable in the timetable channel right now")
    async def timetable_post(i: discord.Interaction):
        if not await _tt_guard(i):
            return
        status = await walle.timetable.post_today(force=True)
        await i.followup.send(embed=card("Posted" if status == "posted" else "Couldn't post it", "Done." if status == "posted" else status), ephemeral=True)

    tree.add_command(timetable)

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
            body = f"{names} has **owner access**: July talks to them like you, with memory, server tools and everything."
        else:
            body = f"{names} has **limited access**: only asset help in their own DMs and `/ask`. Nothing of yours is shared with them."
        await i.followup.send(embed=card("🌱 Alt access: " + ("on" if walle.alt_access else "off"), body), ephemeral=True)

    @tree.command(name="countdown", description="Count down the days to something (winter break, a trip, sports day...)")
    @everywhere
    @app_commands.describe(action="add: start one. list: show them. remove: delete one", name="What it counts down to",
                           days="Days from today (add)", date="Or the day itself, like 2026-12-25 or 12-25 (add)")
    async def countdown(i: discord.Interaction, action: typing.Literal["add", "list", "remove"] = "list", name: str | None = None,
                        days: app_commands.Range[int, 0, 3650] | None = None, date: str | None = None):
        if not await authorized(i):
            return
        today = walle.today()
        if action == "add":
            end = target_day({"days_from_now": days, "date": date}, today)
            if not name or end is None:
                await i.followup.send(embed=card("Need a name and a day", "Give `name` and either `days` or `date` (like `2026-12-25`)."), ephemeral=True)
                return
            result = await walle.countdowns.add(name, end, today)
        elif action == "remove":
            result = await walle.countdowns.remove(name or "")
        else:
            await walle.countdowns.purge(today)
            found = walle.countdowns.lines(today)
            await i.followup.send(embed=card("🌱 Countdowns", "\n".join(found) if found else "No countdowns yet. Add one with `/countdown add`."), ephemeral=True)
            return
        await i.followup.send(embed=card("🌱 Countdowns", result), ephemeral=True)

    @tree.command(name="digest", description="A short summary of what happened in a channel, now or every day")
    @everywhere
    @app_commands.describe(action="add: send one every day. now: summarise it now. list / remove", channel="The channel to read",
                           hour="Hour of day to send it, 0 to 23 Tokyo time (add)", post_in="Where to post it (add); empty = your DMs")
    async def digest(i: discord.Interaction, action: typing.Literal["now", "add", "list", "remove"] = "list", channel: discord.TextChannel | None = None,
                     hour: app_commands.Range[int, 0, 23] | None = None, post_in: discord.TextChannel | None = None):
        if not await authorized(i):
            return
        if action == "list":
            found = walle.digests.lines()
            await i.followup.send(embed=card("🌱 Daily digests", "\n".join(found) if found else "None yet. Add one with `/digest add`."), ephemeral=True)
            return
        if channel is None:
            await i.followup.send(embed=card("Which channel?", "Give the `channel` to read."), ephemeral=True)
            return
        if action == "remove":
            await i.followup.send(embed=card("🌱 Daily digests", await walle.digests.remove(str(channel.id))), ephemeral=True)
        elif action == "add":
            ok, text = await walle.digest_set(channel, hour, post_in)
            await i.followup.send(embed=card("🌱 Daily digests" if ok else "Couldn't set that", text), ephemeral=True)
        else:
            embed, reason = await walle.build_digest(channel, datetime.now(OWNER_TZ))
            if embed is None:
                await i.followup.send(embed=card("🌱 Digest", reason), ephemeral=True)
            else:
                await i.followup.send(embed=embed, ephemeral=True)

    # --- /gate: passcode lock for a server ------------------------------------------------

    gate = app_commands.Group(
        name="gate", description="Passcode lock: new members see nothing until they enter it",
        allowed_contexts=app_commands.AppCommandContext(guild=True, dm_channel=False, private_channel=False),
        allowed_installs=app_commands.AppInstallationType(guild=True, user=False))

    async def _operator(i: discord.Interaction) -> bool:
        """Like authorized(), but without deferring, because the passcode boxes must be the first thing the command answers with."""
        if i.user.id not in allowed:
            await i.response.send_message(embed=card("Access denied", "July only takes assignments from its operators."), ephemeral=True)
            return False
        if not walle.enabled or i.guild is None:
            await i.response.send_message(embed=card("Not available", "The gate works in a server, and July's brain has to be connected."), ephemeral=True)
            return False
        return True

    async def _gate_guard(i: discord.Interaction) -> bool:
        if not await authorized(i):
            return False
        if not walle.enabled or i.guild is None:
            await i.followup.send(embed=card("Not available", "The gate works in a server, and July's brain has to be connected."), ephemeral=True)
            return False
        return True

    @gate.command(name="setup", description="Turn the gate on in this server (you'll be asked for the passcode)")
    @app_commands.describe(landing="A channel locked members can see (read only) with the button, in case their DMs are closed")
    async def gate_setup(i: discord.Interaction, landing: discord.TextChannel | None = None):
        if not await _operator(i):
            return
        guild = i.guild

        async def done(i2: discord.Interaction, code: str):
            ok, text = await walle.gate.setup(guild, code, landing)
            await i2.followup.send(embed=card("🔒 Gate on" if ok else "Couldn't turn the gate on", text), ephemeral=True)

        await i.response.send_modal(SetBox("Choose the passcode", done))

    @gate.command(name="passcode", description="Change the passcode")
    async def gate_passcode(i: discord.Interaction):
        if not await _operator(i):
            return
        guild = i.guild

        async def done(i2: discord.Interaction, code: str):
            ok, text = await walle.gate.set_passcode(guild, code)
            await i2.followup.send(embed=card("🔒 Passcode" if ok else "Couldn't change it", text), ephemeral=True)

        await i.response.send_modal(SetBox("Choose the new passcode", done))

    @gate.command(name="off", description="Turn the gate off and let everybody in")
    async def gate_off(i: discord.Interaction):
        if await _gate_guard(i):
            await i.followup.send(embed=card("🔓 Gate", await walle.gate.teardown(i.guild)), ephemeral=True)

    @gate.command(name="status", description="Is the gate on, and how many channels it hides")
    async def gate_status(i: discord.Interaction):
        if await _gate_guard(i):
            await i.followup.send(embed=card("🔒 Gate", walle.gate.status(i.guild)), ephemeral=True)

    @gate.command(name="lock", description="Put one member behind the gate (to try it out)")
    @app_commands.describe(member="Who to lock. Owners and administrators see every channel anyway, so use a normal member.")
    async def gate_lock(i: discord.Interaction, member: discord.Member):
        if await _gate_guard(i):
            ok, text = await walle.gate.lock(i.guild, member)
            await i.followup.send(embed=card("🔒 Gate" if ok else "Couldn't lock them", text), ephemeral=True)

    @gate.command(name="unlock", description="Let one member through without the passcode")
    async def gate_unlock(i: discord.Interaction, member: discord.Member):
        if await _gate_guard(i):
            ok, text = await walle.gate.unlock(i.guild, member)
            await i.followup.send(embed=card("🔓 Gate" if ok else "Couldn't unlock them", text), ephemeral=True)

    @gate.command(name="repair", description="Hide any channels the gate missed (for example ones made while I was offline)")
    async def gate_repair(i: discord.Interaction):
        if await _gate_guard(i):
            covered, failed = await walle.gate.repair(i.guild)
            body = "The gate isn't on in this server." if not covered and not failed else f"{covered} channel(s) are covered" + (f", {failed} couldn't be changed (check my permissions)." if failed else ".")
            await i.followup.send(embed=card("🔒 Gate", body), ephemeral=True)

    tree.add_command(gate)

    spam = {"running": False, "last": 0.0}   # one run at a time, and a pause between runs

    @tree.command(name="spamtest", description="Reply to this command 50 times, to test an anti-spam bot")
    @everywhere
    @app_commands.describe(identical="Send the same text every time (to test duplicate detection) instead of numbered replies")
    async def spamtest(i: discord.Interaction, identical: bool = False):
        """The command's own message ("you used /spamtest") is what gets replied to.

        Where July is a member (a server she's in, or a DM with her) the replies are real replies sent as the bot. Where she is only a user-installed
        app (a server she isn't in, or a DM with someone else) Discord lets an app send just 5 follow-up messages per command, so that's all it can do.
        """
        if i.user.id not in allowed:
            await i.response.send_message(embed=card("Access denied", "July only takes assignments from its operators."), ephemeral=True)
            return
        cooldown = 60
        if spam["running"]:
            await i.response.send_message(embed=card("Already running", "A test is still sending. Wait for it to finish."), ephemeral=True)
            return
        wait = spam["last"] + cooldown - time.time()
        if wait > 0:
            await i.response.send_message(embed=card("Easy", f"Wait {int(wait) + 1} more seconds before another run."), ephemeral=True)
            return
        context = getattr(i, "context", None)
        installed = i.guild is not None or bool(context is not None and getattr(context, "dm_channel", False))   # July is a member here
        total = 50 if installed else 5
        spam["running"] = True
        sent, notes, started = 0, [], time.monotonic()
        try:
            await i.response.send_message("Anti-spam test")      # public: this is the message that gets replied to
            prompt = await i.original_response()
            channel = i.channel
            direct = installed and channel is not None and hasattr(channel, "send")
            guild = getattr(channel, "guild", None)
            if direct and guild is not None and guild.me is not None:
                perms = channel.permissions_for(guild.me)
                if not (perms.send_messages and perms.read_message_history):
                    direct = False
                    notes.append("I can't post in this channel myself, so these went out as follow-ups of the command instead of real replies.")
            reference = discord.MessageReference(message_id=prompt.id, channel_id=getattr(channel, "id", i.channel_id), guild_id=i.guild_id, fail_if_not_exists=False)
            log.info("spamtest: %s, %d messages, %s", i.user.id, total, "replies" if direct else "followups")
            for number in range(1, total + 1):
                text = "Anti-spam test" if identical else f"Anti-spam test {number}/{total}"
                try:
                    # Discord's own rate limits apply: the library waits when it is told to slow down, so 50 take about a minute.
                    if direct:
                        await channel.send(text, reference=reference, mention_author=False, allowed_mentions=discord.AllowedMentions.none())
                    else:
                        await i.followup.send(text, allowed_mentions=discord.AllowedMentions.none())
                    sent += 1
                except discord.Forbidden:
                    if direct and sent == 0:
                        direct = False          # not allowed to post as the bot here: use the command's follow-ups instead
                        notes.append("I couldn't post as myself here, so these went out as follow-ups of the command instead of real replies.")
                        try:
                            await i.followup.send(f"Anti-spam test {number}/{total}" if not identical else "Anti-spam test", allowed_mentions=discord.AllowedMentions.none())
                            sent += 1
                            continue
                        except discord.HTTPException as exc:
                            notes.append(f"Discord stopped me ({exc.status}).")
                            break
                    notes.append("I lost permission to post (an anti-spam bot may have muted or restricted me).")
                    break
                except discord.HTTPException as exc:
                    notes.append(f"Discord stopped me ({exc.status}).")
                    break
        except discord.HTTPException as exc:
            notes.append(f"Discord refused to start the test ({exc.status}).")
        finally:
            spam["running"] = False
            spam["last"] = time.time()
        if not installed:
            notes.append("I'm only installed as your app here, not in this server, so Discord allows 5 follow-ups per command. Run it again for more, or add me to the server for all 50.")
        summary = f"Sent {sent} of {total} in {time.monotonic() - started:.0f} seconds." + "".join(f"\n{n}" for n in notes)
        try:
            if installed:
                await i.followup.send(embed=card("🌱 Spam test", summary), ephemeral=True)
            else:
                await i.edit_original_response(content=f"Anti-spam test\n-# {summary.replace(chr(10), ' ')}")   # follow-ups are used up, so the note goes on the command's own message
        except discord.HTTPException:
            log.warning("spamtest: could not post the summary", exc_info=True)

    @tree.command(name="briefing", description="Post the morning briefing now")
    @everywhere
    async def briefing(i: discord.Interaction):
        if not await authorized(i):
            return
        now = datetime.now(OWNER_TZ)
        embed = await walle.build_briefing(now)
        if embed is None:
            await i.followup.send(embed=card("🌱 Briefing", "Nothing to put in it today: no countdowns, reminders or scheduled posts."), ephemeral=True)
            return
        await i.followup.send(await walle.briefing_comment(now), embed=embed)

    @tree.command(name="mood", description="Show July's current mood")
    @everywhere
    async def mood(i: discord.Interaction):
        if not await authorized(i):
            return
        if not walle.mood:
            await i.followup.send(embed=card("🌱 Mood: unknown", "July's brain isn't connected."), ephemeral=True)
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
        e = card("🌱 July status")
        e.add_field(name="Uptime", value=human_duration(time.time() - STARTED))
        e.add_field(name="Ping", value=f"{round(bot.latency * 1000)} ms" if bot.latency == bot.latency else "—")
        e.add_field(name="Servers", value=str(len(bot.guilds)))
        if walle.enabled:
            s = walle.store.state
            m = walle.mood.describe() if walle.mood else None
            if m:
                e.add_field(name="Mood", value=f"{m['emoji']} {m['label']}")
            v = walle.voice
            e.add_field(name=f"Brain ({len(v.models)} models)", value=f"{v.tier_summary()}\n{v.calls_today}/{v.daily_limit} thoughts today", inline=False)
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

    @tree.command(name="lookup", description="Look up a Discord account by its user ID (public profile only)")
    @everywhere
    @app_commands.describe(user_id="The user's ID (digits), or a mention. Right-click a person with Developer Mode on and choose Copy User ID")
    async def lookup_cmd(i: discord.Interaction, user_id: str):
        if not await authorized(i):
            return
        try:
            user = await userlookup.fetch(walle.bot, user_id)
        except userlookup.LookupFailed as exc:
            await i.followup.send(embed=card("Couldn't look that up", str(exc)), ephemeral=True)
            return
        await i.followup.send(embed=userlookup.embed(user, WALLE_COLOR), ephemeral=True)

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
