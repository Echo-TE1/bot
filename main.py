"""July: a private Discord companion bot that also uploads images and decals to a Roblox group."""

import asyncio
import hashlib
import io
import json
import logging
import os
import re
import signal
import sys
import typing
import time
from datetime import datetime, timedelta, timezone

import discord
from aiohttp import ClientError, ClientSession, ClientTimeout, FormData, web
from discord import app_commands
from PIL import Image
from pymongo import AsyncMongoClient
from pymongo.errors import DuplicateKeyError

import activity
import bananas
import seasons
import chat_actions
import serveractions
import logrelay
import servers as server_commands
from crashguard import CrashGuard, env_flag, env_number
from lifecycle import INSTANCE_ID, Supervisor, install_pacer, retry_after
from uploadlog import AssetArchive, UploadLog
from walle import WallE, WallEConfig
from walle.config import OWNER_TZ
from walle.companion import human_duration
from walle import commands as walle_commands
from walle import tools as walle_tools

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("walle.bot")
LOG_CHANNEL_ID = int(os.getenv("LOG_CHANNEL_ID", "1581291084624175164") or 0)  # warnings and errors are copied here (0 = off)

# --- Configuration -----------------------------------------------------------

OWNER = env_number("DISCORD_OWNER_ID", 1219266886143967245, int, 1)
# Only these two accounts can use any command or plain-language request. Nobody else, and nothing in the environment, can add to it.
ALLOWED = frozenset({1219266886143967245, 1356624733373857902})
GROUP = int(os.environ["ROBLOX_GROUP_ID"])
ROBLOX_KEY = os.environ["ROBLOX_API_KEY"]
ROBLOX_BASE = "https://apis.roblox.com/assets/v1/"
REPO = "realecho253-coder/Bot"

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_AUDIO_BYTES = 20 * 1024 * 1024  # Roblox's own audio limit
MONTHLY_UPLOAD_BUDGET = 500_000_000
MAX_PIXELS = 16_000_000
POLL_INTERVAL = 300  # seconds between Roblox status checks
UPLOAD_LOG_CHANNEL = env_number("UPLOAD_LOG_CHANNEL_ID", 1580052129979306088, int, 1)    # live upload progress
ASSET_LOG_CHANNEL = env_number("ASSET_LOG_CHANNEL_ID", 1580052133468700672, int, 1)      # permanent asset record
DEPLOY_LOG_CHANNEL = env_number("DEPLOY_LOG_CHANNEL_ID", 1580052137667207281, int, 1)      # redeployment notices
UPLOAD_LOG_DELETE_SECONDS = env_number("UPLOAD_LOG_DELETE_SECONDS", 30.0, float, 0)
FOOTER = "July • Asset Manager"
WALLE_YELLOW = 0xF2B33D

Image.MAX_IMAGE_PIXELS = MAX_PIXELS

db = AsyncMongoClient(os.environ["MONGODB_URI"], serverSelectionTimeoutMS=10_000, timeoutMS=15_000)[
    os.getenv("MONGODB_DATABASE", "roblox_asset_bot")
]
assets = db.assets
jobs = db.operations

upload_lock = asyncio.Lock()
dm_users: dict[int, discord.abc.User] = {}
walle_config = WallEConfig.from_env()


# --- Client ------------------------------------------------------------------

class Bot(discord.Client):
    def __init__(self):
        super().__init__(
            intents=WallE.intents(walle_config, discord.Intents(guilds=True)),
            chunk_guilds_at_startup=False,  # July fetches only the owner's member record
            application_id=int(os.environ["DISCORD_CLIENT_ID"]),
            activity=discord.CustomActivity(name="🤖 booting up..."),  # replaced by the mood status
            status=discord.Status.online,
        )
        self.tree = app_commands.CommandTree(self)
        self.worker: asyncio.Task | None = None
        self.deploy_task: asyncio.Task | None = None

    async def setup_hook(self):
        # Local only: no Discord request here, so a failure can never be mistaken for a login failure.
        self.http_session = ClientSession(timeout=ClientTimeout(total=60))

    async def on_error(self, event_method, *args, **kwargs):
        """An event handler raised. discord.py keeps running; log it and leave a (deduplicated) crash report."""
        log.exception("Unhandled error in %s", event_method)
        await guard.record(f"event:{event_method}", sys.exc_info()[1], state="warning")

    async def close(self):
        await guard.stop()
        for name in ("worker", "deploy_task"):
            task = getattr(self, name, None)
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                setattr(self, name, None)
        await upload_log.close()
        session = getattr(self, "http_session", None)
        if session is not None:
            await session.close()
        await walle.close()
        await super().close()


bot = Bot()
log_relay = logrelay.LogRelay(bot, LOG_CHANNEL_ID, INSTANCE_ID[-8:]) if LOG_CHANNEL_ID else None
if log_relay:
    log_relay.install()  # lines logged before login are kept and sent once the bot is ready
tree = bot.tree
upload_log = UploadLog(bot, db, UPLOAD_LOG_CHANNEL, UPLOAD_LOG_DELETE_SECONDS)
asset_log = AssetArchive(bot, ASSET_LOG_CHANNEL)
walle = WallE(bot, db, OWNER, walle_config)
walle.register()


async def alert_owner(text: str):
    """DM the owner a crash alert. True = sent, False = temporary failure (retry later), None = can't DM."""
    try:
        user = await dm_user(OWNER)
        embed = discord.Embed(title="Heads up: there might be a problem", description=text[:3800], color=discord.Color.orange())
        embed.set_footer(text=FOOTER)
        await user.send(embed=embed)
        return True
    except (discord.Forbidden, discord.NotFound):
        log.warning("Cannot DM the owner; dropping the crash alert")
        return None
    except discord.HTTPException:
        return False


guard = CrashGuard(
    db.runtime, INSTANCE_ID, log, send=alert_owner, is_ready=bot.is_ready,
    enabled=env_flag("CRASH_ALERTS", True),
    min_gap=env_number("ALERT_MIN_GAP_SECONDS", 1800.0, float, 60),
    max_per_day=env_number("ALERT_MAX_PER_DAY", 6, int, 1),
    memory_warn_mb=env_number("MEMORY_WARN_MB", 400.0, float, 50),
)


async def sync_global_commands():
    """tree.sync(), but keeping the Activity's launch command. Discord adds that command when Activities are turned on,
    and refuses a bulk update that leaves it out (error 50240), so we send it back along with ours."""
    app_id = bot.application_id
    try:
        existing = await bot.http.get_global_commands(app_id)
    except discord.HTTPException:
        existing = []
    entry = [c for c in existing if c.get("type") == 4]  # PRIMARY_ENTRY_POINT
    if not entry:
        await tree.sync()
        return
    payload = [c.to_dict(tree) for c in tree.get_commands()]
    for c in entry:
        keep = {k: c[k] for k in ("name", "description", "type", "handler", "integration_types", "contexts",
                                   "name_localizations", "description_localizations", "default_member_permissions", "nsfw") if k in c}
        payload.append(keep)
    await bot.http.bulk_upsert_global_commands(app_id, payload=payload)
    log.info("Kept the Activity launch command while syncing")


async def sync_commands_if_changed():
    """Upload slash commands only when they changed; Discord rate limits re-syncing."""
    payload = sorted((c.to_dict(tree) for c in tree.get_commands()), key=lambda c: c["name"])
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()
    key = f"command_sync:{bot.application_id}"  # one record per Discord application
    record = await db.runtime.find_one({"_id": key})
    if not record:  # records written before this change had no application id; accept a matching one
        legacy = await db.runtime.find_one({"_id": "command_sync"})
        if legacy and legacy.get("hash") == digest:
            await db.runtime.update_one({"_id": key}, {"$set": {"hash": digest, "synced": legacy.get("synced")}}, upsert=True)
            record = legacy
    if record and record.get("hash") == digest:
        log.info("Slash commands unchanged; skipping sync")
        return
    await sync_global_commands()
    await db.runtime.update_one(
        {"_id": key},
        {"$set": {"hash": digest, "synced": datetime.now(timezone.utc)}},
        upsert=True,
    )
    log.info("Slash commands synced")


async def sync_commands_with_retry():
    """Command sync is optional: a failure never restarts the login. Retry a couple of times, politely."""
    for wait in (0, 900, 3600):
        if wait:
            await asyncio.sleep(wait)
        try:
            await sync_commands_if_changed()
            return
        except discord.HTTPException as exc:
            hint = retry_after(exc)
            log.warning("Slash command sync failed (HTTP %s); existing commands keep working", exc.status)
            if hint > wait:
                await asyncio.sleep(hint - wait)
        except Exception as exc:
            log.warning("Slash command sync failed (%s); existing commands keep working", type(exc).__name__)
    log.warning("Giving up on slash command sync until the next start")


async def after_ready():
    """Optional startup work. It runs only once the gateway is ready and can never restart the login."""
    try:
        await walle.start()
    except Exception:
        log.warning("July state could not be loaded", exc_info=True)
    await guard.start()  # heartbeat, memory watch, and the alert for a previous crash (if any)
    if bot.worker is None:
        bot.worker = guard.supervise("poll", poll)  # restarted with a growing delay if it ever dies
    if bot.deploy_task is None:
        bot.deploy_task = guard.supervise("deployment_notice", deployment_notice)
    await sync_commands_with_retry()


async def dm_user(user_id: int):
    """Return a user for DMs, fetching from Discord at most once per process."""
    user = dm_users.get(user_id) or bot.get_user(user_id)
    if user is None:
        user = await bot.fetch_user(user_id)
    dm_users[user_id] = user
    return user


# --- Embeds and replies --------------------------------------------------------

def panel(title, message, color=discord.Color.blurple()):
    e = discord.Embed(title=title, description=str(message)[:4000], color=color)
    e.set_footer(text=FOOTER)
    return e


def asset_embed(row):
    aid = row["asset_id"]
    e = discord.Embed(
        title=row.get("name", "Asset"),
        url=f"https://create.roblox.com/store/asset/{aid}",
        description=(
            f"Asset ID: `{aid}`\n"
            f"Type: {row.get('type')}\n"
            f"Status: {row.get('status')}\n"
            f"Access: {row.get('access', 'Unverified')}"
        ),
        color=discord.Color.blurple(),
    )
    e.set_footer(text=FOOTER)
    if row.get("type") != "Audio":
        e.set_image(url=f"https://www.roblox.com/asset-thumbnail/image?assetId={aid}&width=420&height=420&format=png")
    return e


def asset_card(row):
    """(embed, file) for an asset. The picture is the preview saved at upload time, so it shows even
    while Roblox moderation is pending; older assets fall back to Roblox's own thumbnail."""
    e = asset_embed(row)
    preview = row.get("preview")
    if not preview:
        return e, None
    data = bytes(preview)
    filename = f"{row['asset_id']}.{'png' if data[:4] == b'\x89PNG' else 'jpg'}"
    e.set_image(url=f"attachment://{filename}")
    return e, discord.File(io.BytesIO(data), filename=filename)


def cards(rows):
    embeds, files = [], []
    for row in rows:
        embed, file = asset_card(row)
        embeds.append(embed)
        if file is not None:
            files.append(file)
    return embeds, files


async def reply(i: discord.Interaction, title, message, color=discord.Color.blurple(), flavor: str | None = None):
    """Send an ephemeral embed. flavor="success"/"failure" adds a short in-character reaction line."""
    if flavor:
        line = await walle.flavor(flavor, f"/{getattr(i.command, 'name', 'command')}", str(message))
        message = f"{message}\n\n*{line}*"
    e = panel(title, message, color)
    if i.response.is_done():
        await i.followup.send(embed=e, ephemeral=True)
    else:
        await i.response.send_message(embed=e, ephemeral=True)


async def notify(message, recipient=OWNER):
    """DM a user. True = sent, False = temporary failure (retry), None = give up."""
    try:
        user = await dm_user(recipient)
        await user.send(embed=panel("Asset status update", message))
        return True
    except (discord.Forbidden, discord.NotFound):
        # Retrying a 403/404 forever counts toward Discord's invalid-request limit,
        # which is what triggers temporary IP bans.
        log.warning("Cannot DM user %s; dropping notification", recipient)
        return None
    except discord.HTTPException:
        return False


async def walle_welcome(guild: discord.Guild):
    me = guild.me
    if me is None:
        return
    role = next((r for r in me.roles if r.tags and r.tags.bot_id == bot.user.id), None)
    if role and role.name != "July":
        try:
            await role.edit(name="July", reason="July bot role")
        except discord.HTTPException:
            log.warning("Cannot rename managed bot role in guild %s", guild.id)

    candidates = []
    for channel in guild.text_channels:
        p = channel.permissions_for(me)
        if not (p.view_channel and p.send_messages and p.embed_links):
            continue
        name = channel.name.lower().replace("_", "-")
        score = 0
        if channel == guild.system_channel and guild.system_channel_flags.join_notifications:
            score += 100
        if any(w in name for w in ("welcome", "member-join", "joins", "join-log", "arrival", "new-member")):
            score += 60
        if any(w in name for w in ("leave", "goodbye", "staff", "mod-log")):
            score -= 80
        if score > 0:
            candidates.append((score, channel))
    candidates.sort(key=lambda pair: pair[0], reverse=True)

    for _, channel in candidates[:3]:
        try:
            e = discord.Embed(title="🐻 July online", description="july here. ready for jobs!", color=WALLE_YELLOW)
            await channel.send(embed=e, allowed_mentions=discord.AllowedMentions.none())
            return
        except discord.HTTPException:
            continue
    log.info("No accessible welcome channel in guild %s", guild.id)


@bot.event
async def on_guild_join(guild):
    await walle_welcome(guild)  # the bot never leaves a server by itself; commands are locked to ALLOWED users instead


@bot.event
async def on_ready():
    log.info("July ready as %s", bot.user)
    if log_relay:
        log_relay.start()
    try:
        await walle.on_ready()
    except Exception:
        log.exception("July startup failed")


# --- Deployment notice ---------------------------------------------------------

async def deployment_notice():
    await bot.wait_until_ready()
    sha = os.getenv("RENDER_GIT_COMMIT", "")
    if not sha:
        return
    # Keyed by commit only, so restarts of the same deploy don't send duplicate DMs.
    if await db.deployments.find_one({"_id": sha, "sent": True}):
        return

    message, actor = "Commit metadata unavailable", "Unknown"
    try:
        async with bot.http_session.get(f"https://api.github.com/repos/{REPO}/commits/{sha}") as response:
            if response.status == 200:
                info = await response.json()
                message = info.get("commit", {}).get("message", message)
                actor = (info.get("author") or {}).get("login", "Unknown")
    except Exception:
        log.warning("Commit metadata unavailable")

    await db.deployments.update_one(
        {"_id": sha},
        {"$setOnInsert": {"created": datetime.now(timezone.utc), "sent": False}},
        upsert=True,
    )
    version = await db.deployments.count_documents({})
    branch = os.getenv("RENDER_GIT_BRANCH", "main")

    e = discord.Embed(title="Redeployment", color=discord.Color.green())
    e.add_field(name="Bot version", value=f"`v{version} ({sha[:7]})`", inline=False)
    e.add_field(name="Branch", value=branch[:100], inline=False)
    e.add_field(name="Commit author", value=actor[:100], inline=False)
    e.add_field(name="Started at", value=f"<t:{int(time.time())}:F>", inline=False)
    e.add_field(name="Updated content", value=message[:1000], inline=False)
    e.add_field(name="Commit", value=f"[{sha[:7]}](https://github.com/{REPO}/commit/{sha})", inline=False)
    try:
        channel = bot.get_channel(DEPLOY_LOG_CHANNEL) or await bot.fetch_channel(DEPLOY_LOG_CHANNEL)
        await channel.send(embed=e, allowed_mentions=discord.AllowedMentions.none())
        await db.deployments.update_one({"_id": sha}, {"$set": {"sent": True}})
    except discord.HTTPException as exc:
        log.warning("Could not post the redeployment notice to channel %s (HTTP %s); check the bot's permissions", DEPLOY_LOG_CHANNEL, exc.status)


# --- Roblox ------------------------------------------------------------------

async def roblox(method, path, **kwargs):
    async with bot.http_session.request(method, ROBLOX_BASE + path, headers={"x-api-key": ROBLOX_KEY}, **kwargs) as r:
        if r.status >= 400:
            raise ValueError(f"Roblox API HTTP {r.status}. Please check API permissions or try again later.")
        return await r.json() if r.content_type == "application/json" else {}


def check_asset_id(asset_id: str):
    if not asset_id.isascii() or not asset_id.isdigit() or len(asset_id) > 20:
        raise ValueError("Enter a valid numeric asset ID.")


async def owned(asset_id: str):
    """Return (db row, live asset) if the asset is tracked and Roblox confirms group ownership."""
    check_asset_id(asset_id)
    row = await assets.find_one({"asset_id": asset_id, "group_id": GROUP})
    if not row:
        raise ValueError("Asset not tracked by this bot for your group.")
    live = await roblox("GET", f"assets/{asset_id}")
    creator = live.get("creationContext", {}).get("creator", live.get("creator", {}))
    if str(creator.get("groupId", "")) != str(GROUP):
        raise ValueError("Roblox did not confirm group ownership; refusing modification.")
    return row, live


async def claim_once(key: str, seconds: int = 120) -> bool:
    """True for the first caller in the window. If two copies of the bot briefly run side by side (a redeploy), both see the
    same Discord message; only one of them gets to act on it."""
    now = time.time()
    try:
        await db.claims.insert_one({"_id": key, "at": now})
    except DuplicateKeyError:
        res = await db.claims.update_one({"_id": key, "at": {"$lt": now - seconds}}, {"$set": {"at": now}})
        return res.modified_count == 1
    if now % 20 < 1:  # tidy up old claims once in a while
        await db.claims.delete_many({"at": {"$lt": now - 3600}})
    return True


async def archive_assets(rows: list[dict]) -> str:
    """Archive tracked group assets on Roblox (it has no permanent delete; archived assets can be restored)."""
    done, problems = [], []
    for row in rows:
        label = f"{row.get('name', '?')[:40]} ({row['asset_id']})"
        try:
            await owned(row["asset_id"])  # Roblox must confirm the group owns it
            await roblox("POST", f"assets/{row['asset_id']}:archive")
            await assets.update_one({"_id": row["_id"]}, {"$set": {"status": "Archived", "notice_pending": False}})
            try:
                await asset_log.update_status(row.get("archive_message_id"), "Archived", name=row.get("name"), type=row.get("type"),
                                              access=row.get("requested_access"), user_id=row.get("recipient"),
                                              asset_id=row["asset_id"], group_id=GROUP)
            except Exception:
                log.warning("Could not update the asset log for an archived asset", exc_info=True)
            done.append(label)
        except ValueError as exc:
            problems.append(f"{label}: {exc}")
        except Exception:
            log.warning("Archive failed", exc_info=True)
            problems.append(f"{label}: failed, try again later")
    lines = []
    if done:
        lines.append("🗑️ **Archived:** " + ", ".join(done) + "\nRoblox archives instead of deleting: they're gone from the website and experiences, and can be restored.")
    lines += [f"⚠️ {p}" for p in problems]
    return "\n".join(lines) or "Nothing was archived."


async def restore_assets(rows: list[dict]) -> str:
    done, problems = [], []
    for row in rows:
        label = f"{row.get('name', '?')[:40]} ({row['asset_id']})"
        try:
            check_asset_id(row["asset_id"])
            await roblox("POST", f"assets/{row['asset_id']}:restore")
            await assets.update_one({"_id": row["_id"]}, {"$set": {"status": "Uploaded; moderation unverified"}})
            done.append(label)
        except ValueError as exc:
            problems.append(f"{label}: {exc}")
        except Exception:
            log.warning("Restore failed", exc_info=True)
            problems.append(f"{label}: failed, try again later")
    lines = (["♻️ **Restored:** " + ", ".join(done)] if done else []) + [f"⚠️ {p}" for p in problems]
    return "\n".join(lines) or "Nothing was restored."


async def authorized(i: discord.Interaction):
    if i.user.id not in ALLOWED:
        await reply(i, "Access denied", "Only authorized accounts can use this app.", discord.Color.red())
        return False
    await i.response.defer(ephemeral=True, thinking=True)
    return True


def read_image(data: bytes):
    """Validate image bytes; return 'PNG' or 'JPEG'."""
    try:
        with Image.open(io.BytesIO(data)) as im:
            if im.format not in ("PNG", "JPEG") or im.width * im.height > MAX_PIXELS:
                raise ValueError("Use a PNG or JPEG under 16 megapixels.")
            fmt = im.format
            im.verify()
            return fmt
    except (OSError, Image.DecompressionBombError):
        raise ValueError("Invalid or oversized image.") from None


def read_audio(data: bytes) -> tuple[str, str]:
    """Check an audio file by its first bytes and return (content type, file extension). Roblox takes MP3, OGG, WAV and FLAC."""
    head = data[:12]
    if head[:3] == b"ID3" or (len(head) > 1 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0):
        return "audio/mpeg", "mp3"
    if head[:4] == b"OggS":
        return "audio/ogg", "ogg"
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "audio/wav", "wav"
    if head[:4] == b"fLaC":
        return "audio/flac", "flac"
    raise ValueError("Use an MP3, OGG, WAV or FLAC audio file.")


def make_preview(data: bytes) -> bytes | None:
    """A small picture (at most 256 px, under 200 KB) kept with the asset so it can always be shown."""
    try:
        with Image.open(io.BytesIO(data)) as im:
            im.thumbnail((256, 256))
            out = io.BytesIO()
            if im.mode in ("RGBA", "LA", "P") and ("A" in im.getbands() or "transparency" in im.info):
                im.convert("RGBA").save(out, "PNG", optimize=True)
            else:
                im.convert("RGB").save(out, "JPEG", quality=85, optimize=True)
            return out.getvalue() if len(out.getvalue()) <= 200_000 else None
    except Exception:
        return None


def fingerprint(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


async def find_duplicate(digest: str, kind: str) -> dict | None:
    """An earlier, still-wanted upload of exactly the same file as the same kind (a Decal and an Image of one picture are different assets).

    Archived and rejected uploads don't count, so those can be uploaded again. Uploads from before fingerprints were kept can't be recognised.
    """
    row = await assets.find_one({"group_id": GROUP, "sha256": digest, "type": kind, "status": {"$nin": ["Archived", "Rejected"]}})
    if row:
        return {"name": row.get("name", "?"), "asset_id": row.get("asset_id")}
    job = await jobs.find_one({"sha256": digest, "type": kind, "state": "pending"})
    if job:
        return {"name": job.get("name", "?"), "asset_id": None}
    return None


def duplicate_text(found: dict) -> str:
    return f"“{found['name']}”" + (f" (asset ID {found['asset_id']})" if found.get("asset_id") else " (still processing)")


async def submit_upload(user_id: int, attachment: discord.Attachment, access: str, kind: str, name: str | None = None, *, allow_duplicate: bool = False) -> str:
    """Validate and send one image to Roblox. Returns the display name. Raises ValueError for user errors (including "already uploaded")."""
    audio = kind == "Audio"
    limit = MAX_AUDIO_BYTES if audio else MAX_UPLOAD_BYTES
    if not 0 < attachment.size <= limit:
        raise ValueError(f"Maximum attachment size is {limit // (1024 * 1024)} MB.")

    data = await attachment.read()
    if audio:
        mime, ext = read_audio(data)
        fmt, preview = None, None  # audio has no picture to keep
    else:
        fmt = read_image(data)
        preview = make_preview(data)

    digest = fingerprint(data)
    if not allow_duplicate:
        found = await find_duplicate(digest, kind)
        if found:
            raise ValueError(f"already uploaded as {duplicate_text(found)}. Say \"upload it again\" if you really want a second copy.")

    claim = f"upload:{attachment.id}:{kind}:{access}:{name or ''}"
    if not await claim_once(claim, 120):
        raise ValueError("That file was just sent for upload already.")

    # Conservative monthly upload allowance. Counted only for valid images.
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    async with upload_lock:
        usage = await db.usage.find_one({"_id": month}) or {}
        if usage.get("bytes", 0) + attachment.size > MONTHLY_UPLOAD_BUDGET:
            await db.claims.delete_one({"_id": claim})
            raise ValueError("Monthly upload budget reached.")
        await db.usage.update_one({"_id": month}, {"$inc": {"bytes": attachment.size}}, upsert=True)

    name = chat_actions.clean_name(name, chat_actions.clean_name(attachment.filename.rsplit(".", 1)[0]))
    request = {
        "assetType": kind,
        "displayName": name,
        "description": "Uploaded through private asset manager",
        "creationContext": {"creator": {"groupId": str(GROUP)}},
    }
    form = FormData()
    form.add_field("request", json.dumps(request), content_type="application/json")
    if audio:
        form.add_field("fileContent", data, filename=f"upload.{ext}", content_type=mime)
    elif fmt == "PNG":
        form.add_field("fileContent", data, filename="upload.png", content_type="image/png")
    else:
        form.add_field("fileContent", data, filename="upload.jpg", content_type="image/jpeg")

    log_info = {"name": name, "type": kind, "access": access, "user_id": user_id}
    log_id = await upload_log.start(**log_info)
    try:
        result = await roblox("POST", "assets", data=form)
        operation = result.get("path")
        if not operation or not operation.startswith("operations/"):
            raise RuntimeError("Roblox did not return an operation ID.")
    except Exception as exc:
        await db.claims.delete_one({"_id": claim})  # it didn't go through, so a retry is allowed
        await upload_log.update(log_id, "failed", detail=str(exc)[:300], **log_info)
        try:  # nothing was uploaded, so give the monthly allowance back
            await db.usage.update_one({"_id": month}, {"$inc": {"bytes": -attachment.size}})
        except Exception:
            log.warning("Could not refund the upload budget", exc_info=True)
        raise
    await upload_log.update(log_id, "processing", **log_info)
    await jobs.update_one(
        {"operation": operation},
        {"$setOnInsert": {
            "operation": operation, "name": name, "type": kind, "requested_access": access,
            "state": "pending", "group_id": GROUP, "recipient": user_id, "log_message_id": log_id, "sha256": digest,
            **({"preview": preview} if preview else {}),
        }},
        upsert=True,
    )
    return name


async def upload(i: discord.Interaction, attachment: discord.Attachment, access: str, kind: str, name: str = "", again: bool = False):
    if not await authorized(i):
        return
    try:
        name = await submit_upload(i.user.id, attachment, access, kind, name or None, allow_duplicate=again)
    except ValueError as exc:
        text = str(exc)
        await reply(i, "Not uploaded", text[0].upper() + text[1:] if text.startswith("already") else text, discord.Color.orange(), flavor="failure")
        return
    await reply(
        i, "Upload submitted",
        f"**Name:** {name}\n**Requested access:** {access}\n**Status:** Processing\n"
        "Updates will arrive by DM. The bot does not change access; set it in Creator Hub.",
        discord.Color.orange(), flavor="success",
    )


# --- Background polling --------------------------------------------------------

async def check_operations():
    async for job in jobs.find({"state": "pending"}).sort("checked_at", 1).limit(10):
        try:
            now = datetime.now(timezone.utc)
            claimed = await jobs.update_one(  # only one copy of the bot may handle a job at a time
                {"_id": job["_id"], "state": "pending",
                 "$or": [{"checked_at": {"$exists": False}}, {"checked_at": {"$lt": now - timedelta(seconds=20)}}]},
                {"$set": {"checked_at": now}})
            if claimed.modified_count != 1:
                continue
            result = await roblox("GET", job["operation"])
            if not result.get("done"):
                continue
            log_info = {"name": job["name"], "type": job["type"], "access": job["requested_access"], "user_id": job.get("recipient")}
            if result.get("error"):
                message = f"Upload failed: {job['name']} — {str(result['error'])[:500]}"
                await upload_log.update(job.get("log_message_id"), "failed", detail=str(result["error"])[:300], **log_info)
            else:
                aid = str(result.get("response", {}).get("assetId", ""))
                if not aid.isdigit():
                    raise RuntimeError("Missing asset ID in completed operation")
                row = {
                    "asset_id": aid, "group_id": GROUP, "name": job["name"], "type": job["type"],
                    "status": "Uploaded; moderation unverified", "access": "Unverified",
                    "requested_access": job["requested_access"], "recipient": job.get("recipient", OWNER),
                }
                archive_info = {**log_info, "asset_id": aid, "group_id": GROUP}
                if job.get("preview"):
                    row["preview"] = job["preview"]
                if job.get("sha256"):
                    row["sha256"] = job["sha256"]
                row["archive_message_id"] = await asset_log.post(**archive_info)
                row["log_message_id"] = job.get("log_message_id")
                await assets.update_one({"asset_id": aid}, {"$setOnInsert": row}, upsert=True)
                await upload_log.update(job.get("log_message_id"), "moderation", asset_id=aid, **log_info)
                message = (
                    f"Upload processed: {job['name']} — asset ID {aid}. Moderation is pending. "
                    f"Requested access: {job['requested_access']}. Set access in Creator Hub."
                )
            await jobs.update_one(
                {"_id": job["_id"]},
                {"$set": {"state": "notification", "message": message, "result": "failed" if result.get("error") else "ok"},
                 "$unset": {"preview": ""}},  # the asset row has its own copy now
            )
        except Exception:
            log.warning("Operation polling failed; will retry", exc_info=True)


async def check_moderation():
    async for row in assets.find({"status": {"$nin": ["Approved", "Rejected", "Archived"]}}).sort("checked_at", 1).limit(10):
        try:
            await assets.update_one({"_id": row["_id"]}, {"$set": {"checked_at": datetime.now(timezone.utc)}})
            live = await roblox("GET", "assets/" + row["asset_id"])
            status = live.get("moderationResult", {}).get("moderationState", "")
            if status in ("Approved", "Rejected", "MODERATION_STATE_APPROVED", "MODERATION_STATE_REJECTED"):
                final = "Approved" if status.lower().endswith("approved") else "Rejected"
                await assets.update_one({"_id": row["_id"]}, {"$set": {"status": final, "notice_pending": True}})
                info = {"name": row["name"], "type": row["type"], "access": row.get("requested_access"),
                        "user_id": row.get("recipient"), "asset_id": row["asset_id"], "group_id": GROUP}
                await upload_log.update(row.get("log_message_id"), final.lower(), **info)
                await asset_log.update_status(row.get("archive_message_id"), final, **info)
        except Exception:
            log.warning("Moderation lookup failed; will retry", exc_info=True)


async def send_notifications():
    async for row in assets.find({"notice_pending": True}).limit(10):
        now = time.time()
        got = await assets.update_one({"_id": row["_id"], "notice_pending": True,
                                       "$or": [{"claimed_at": {"$exists": False}}, {"claimed_at": {"$lt": now - 120}}]},
                                      {"$set": {"claimed_at": now}})
        if got.modified_count != 1:
            continue
        text = f"{row['name']} ({row['asset_id']}): {row['status']}."
        text += f"\n\n*{await walle.flavor('success' if row['status'] == 'Approved' else 'failure', 'upload moderation', text)}*"
        if await notify(text, row.get("recipient", OWNER)) is not False:
            await assets.update_one({"_id": row["_id"]}, {"$set": {"notice_pending": False}})
        await asyncio.sleep(1)
    async for job in jobs.find({"state": "notification"}).limit(10):
        now = time.time()
        got = await jobs.update_one({"_id": job["_id"], "state": "notification",
                                     "$or": [{"claimed_at": {"$exists": False}}, {"claimed_at": {"$lt": now - 120}}]},
                                    {"$set": {"claimed_at": now}})
        if got.modified_count != 1:
            continue
        text = job["message"] + f"\n\n*{await walle.flavor('failure' if job.get('result') == 'failed' else 'success', 'upload', job['message'])}*"
        if await notify(text, job.get("recipient", OWNER)) is not False:
            await jobs.update_one({"_id": job["_id"]}, {"$set": {"state": "done"}})
        await asyncio.sleep(1)


async def poll():
    await bot.wait_until_ready()
    while not bot.is_closed():
        for step in (check_operations, check_moderation, send_notifications, upload_log.sweep):
            try:
                await step()
            except Exception:
                log.warning("%s failed; will retry", step.__name__, exc_info=True)
        await asyncio.sleep(POLL_INTERVAL)


# --- Live data for the AI -------------------------------------------------------

_db_facts_cache: tuple[float, str] | None = None


def _rss_mb() -> float | None:
    try:
        with open("/proc/self/status") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024
    except (OSError, ValueError):
        pass
    return None


def _command_lines() -> list[str]:
    out = []
    for c in sorted(tree.get_commands(), key=lambda c: c.name):
        subs = getattr(c, "commands", None)
        if subs:
            out.extend(f"/{c.name} {s.name}: {s.description}" for s in subs)
        else:
            out.append(f"/{c.name}: {c.description}")
    return out


def runtime_facts() -> str:
    try:
        return _runtime_facts()
    except Exception:
        log.warning("Could not gather runtime facts", exc_info=True)
        return f"Uptime: {human_duration(time.time() - walle_commands.STARTED)}. (Other runtime details are unavailable right now.)"


def _runtime_facts() -> str:
    """Live facts about the running bot itself (what /status shows, and more). Nothing here touches the database or Discord."""
    now = datetime.now(OWNER_TZ)
    up = time.time() - walle_commands.STARTED
    lines = [
        f"Right now: {now.strftime('%A %Y-%m-%d %H:%M')} (owner's time zone).",
        f"Uptime: {human_duration(up)} since this instance started. Connection state: {bot_state()}; logged in and ready: {'yes' if bot.is_ready() else 'no'}.",
        f"Discord ping: {round(bot.latency * 1000)} ms." if bot.latency == bot.latency else "Discord ping: not available yet.",
        f"Servers: {len(bot.guilds)} ({', '.join(g.name[:30] for g in bot.guilds[:8]) or 'none'}).",
        f"Instance: {INSTANCE_ID}. Python {sys.version.split()[0]}, discord.py {discord.__version__}.",
    ]
    sha = os.getenv("RENDER_GIT_COMMIT", "")
    if sha:
        lines.append(f"Running commit: {sha[:7]} on branch {os.getenv('RENDER_GIT_BRANCH', 'main')}.")
    rss = _rss_mb()
    if rss:
        lines.append(f"Memory in use: {rss:.0f} MB.")
    if walle.enabled:
        v, s, c = walle.voice, walle.store.state, walle.config
        lines.append(f"AI brain: {v.calls_today}/{v.daily_limit} AI calls used today. Models in use: {v.tier_summary().replace(chr(10), '; ')}")
        mood = walle.mood.describe() if walle.mood else None
        if mood:
            lines.append(f"Mood: {mood['emoji']} {mood['label']}.")
        lines.append(f"Chat session #{s.session}; owner presence: {'online' if s.status == 'online' else 'offline'}"
                     f"{'' if walle.presence_tracked else ' (presence unavailable, using DM activity)'}.")
        lines.append(f"Features: typing reactions {'on' if c.typing_enabled else 'off'}, server mentions {'on' if c.chat_in_servers else 'off'}, "
                     f"mood status {'on' if c.mood_status else 'off'}, voice channel {'set' if walle.voice_presence.enabled else 'off'}.")
        if walle.instructions.enabled:
            lines.append(f"Instructions channel: {len(walle.instructions.items)} standing instruction(s) in mind "
                         "(the owner writes them in that channel; delete a message there and it is forgotten).")
        if walle.guest_ids:
            lines.append(f"Alt account: {'has owner access' if walle.alt_access else 'limited to asset help (turned off with /alt)'}.")
        lines.append(f"Memory: {len(walle.memory.notes)} saved notes, {len(walle.memory.reminders)} pending reminders. Chat history kept: last {c.history_turns} turns.")
    ev = seasons.current(walle.today())
    if ev:
        lines.append(f"Season: {ev.emoji} {ev.name}.")
    lines.append("Slash commands:\n" + "\n".join(_command_lines()))
    lines.append("Things only the owner can set in Render: environment variables (GEMINI_API_KEY, tokens, channel IDs). You can't see or change them.")
    return "\n".join(lines)


async def bot_facts() -> str:
    """Real bot state for the AI: live runtime facts plus the database snapshot (cached for a few seconds)."""
    global _db_facts_cache
    if _db_facts_cache and time.monotonic() - _db_facts_cache[0] < 20:
        return runtime_facts() + "\n" + _db_facts_cache[1]
    text = await _db_facts()
    _db_facts_cache = (time.monotonic(), text)
    return runtime_facts() + "\n" + text


async def _db_facts() -> str:
    """A compact snapshot of the bot's database, given to the AI so it can answer questions about uploads and assets."""
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    group = {"group_id": GROUP}
    waiting_filter = {**group, "status": {"$nin": ["Approved", "Rejected", "Archived"]}}
    (total, approved, rejected, waiting, waiting_count, uploading, uploading_count, failed, recent, usage) = await asyncio.gather(
        assets.count_documents(group),
        assets.count_documents({**group, "status": "Approved"}),
        assets.count_documents({**group, "status": "Rejected"}),
        assets.find(waiting_filter).limit(5).to_list(5),
        assets.count_documents(waiting_filter),
        jobs.find({"state": "pending"}).limit(5).to_list(5),
        jobs.count_documents({"state": "pending"}),
        jobs.count_documents({"result": "failed"}),
        assets.find({**group, "status": {"$ne": "Archived"}}).sort("_id", -1).limit(5).to_list(5),
        db.usage.find_one({"_id": month}),
    )
    used = (usage or {}).get("bytes", 0)

    def names(rows, key="name"):
        return ", ".join(str(r.get(key, "?"))[:40] for r in rows) or "none"

    lines = [
        f"Assets uploaded and tracked: {total} (approved {approved}, rejected {rejected}, awaiting moderation {waiting_count}).",
        f"Uploads currently processing on Roblox: {uploading_count} ({names(uploading)}).",
        f"Assets waiting for moderation: {waiting_count} ({names(waiting)}).",
        f"Failed uploads (all time): {failed}.",
        f"Upload data used this month: {used / 1_000_000:.1f} MB of {MONTHLY_UPLOAD_BUDGET / 1_000_000:.0f} MB.",
        "Most recent uploads: " + (", ".join(f"{r.get('name', '?')[:40]} (ID {r['asset_id']}, {r.get('type')}, {r.get('status')})" for r in recent) or "none") + ".",
    ]
    return "\n".join(lines)


walle.context_provider = bot_facts


# --- Plain-language requests in the home channel / DMs --------------------------

async def chat_allowed(message: discord.Message) -> bool:
    """Same rule as the slash commands: only the allowed users."""
    return message.author.id in ALLOWED


async def chat_send(message: discord.Message, title: str, text: str, color=discord.Color.blurple(),
                    flavor: str | None = None, embeds=None, files=None):
    if flavor:
        line = await walle.flavor(flavor, title, text)
        text = f"{text}\n\n*{line}*"
    try:
        await message.channel.send(
            embeds=[panel(title, text, color)] + list(embeds or []), files=list(files or []),
            reference=message, mention_author=False, allowed_mentions=discord.AllowedMentions.none(),
        )
    except discord.HTTPException as exc:
        log.warning("Could not answer in the channel (HTTP %s)", exc.status)


async def preview_duplicates(pictures: list, kind: str) -> list[dict | None]:
    """For each file: the earlier upload of exactly the same file, or None. Files are read one at a time and not kept, so ten big files never sit in memory together.

    A repeat inside the same batch counts as a duplicate of the earlier file. A file that can't be read or is too big gets None (the upload itself reports that).
    """
    limit = MAX_AUDIO_BYTES if kind == "Audio" else MAX_UPLOAD_BYTES
    seen: dict[str, str] = {}
    found: list[dict | None] = []
    for attachment in pictures:
        if not 0 < attachment.size <= limit:
            found.append(None)
            continue
        try:
            digest = fingerprint(await attachment.read())
            earlier = await find_duplicate(digest, kind)
        except Exception:
            log.warning("Could not check %s for duplicates", attachment.filename, exc_info=True)
            found.append(None)
            continue
        if earlier is None and digest in seen:
            earlier = {"name": seen[digest], "asset_id": None, "same_batch": True}
        seen.setdefault(digest, attachment.filename.rsplit(".", 1)[0])
        found.append(earlier)
    return found


async def confirm_chat_upload(message: discord.Message, pictures: list, names: list, kind: str, access: str, notes: str = "", again: bool = False) -> dict:
    """Show what would be uploaded with an Upload button; nothing is sent to Roblox until an allowed user presses it.

    Files that were already uploaded are flagged and skipped, unless `again` is set. If nothing would be uploaded, no button is shown.
    """
    dupes = [None] * len(pictures) if again else await preview_duplicates(pictures, kind)
    fresh = [i for i, d in enumerate(dupes) if d is None]
    word = "audio file" if kind == "Audio" else kind.lower()
    if not fresh:
        lines = [f"• {names[i]}: already uploaded as {duplicate_text(d)}" if not d.get("same_batch") else f"• {names[i]}: the same file as “{d['name']}” in this batch"
                 for i, d in enumerate(dupes)]
        await chat_send(message, "Already uploaded", "\n".join(lines) + "\nSay \"upload again\" if you want a second copy.", discord.Color.orange(), flavor="failure")
        return {"ok": False, "final": True, "summary": "Nothing to upload: " + ("this file was" if len(pictures) == 1 else "all of these files were") +
                " already uploaded before, and I told them. Say so in your own words and that \"upload again\" uploads a second copy anyway."}

    async def do() -> str:
        done, problems = [], []
        for index in fresh:
            attachment, name = pictures[index], names[index]
            try:
                done.append(await submit_upload(message.author.id, attachment, access, kind, name, allow_duplicate=again))
            except ValueError as exc:
                problems.append(f"{attachment.filename}: {exc}")
            except Exception:
                log.warning("Chat upload failed", exc_info=True)
                problems.append(f"{attachment.filename}: the upload failed, try again later")
        lines = []
        if done:
            lines.append(f"✅ **{'Audio' if kind == 'Audio' else kind + ('s' if len(done) > 1 else '')} submitted:** " + ", ".join(done))
            lines.append(f"**Requested access:** {access} · **Status:** Processing")
            lines.append("Updates will arrive in the log channels and by DM. The bot does not change access; set it in Creator Hub.")
        lines += [f"⚠️ {problem}" for problem in problems]
        lines += [f"↩️ Skipped {pictures[i].filename}: already uploaded as {duplicate_text(d)}" for i, d in enumerate(dupes) if d is not None]
        return "\n".join(lines) or "❌ Nothing was uploaded."

    skipped = [i for i, d in enumerate(dupes) if d is not None]
    body = "\n".join(f"• {names[i]}" for i in fresh) + f"\n\n**Requested access:** {access}"
    if skipped:
        body += "\n\n⚠️ **Skipped (already uploaded):**\n" + "\n".join(
            f"• {names[i]} → {duplicate_text(dupes[i])}" if not dupes[i].get("same_batch") else f"• {names[i]} → same file as “{dupes[i]['name']}” in this batch" for i in skipped)
        body += "\nSay \"upload again\" to include them."
    if notes:
        body += f"\n{notes}"
    embed = discord.Embed(title=f"Upload {len(fresh)} {word}{'s' if len(fresh) > 1 else ''}?", description=body[:4000], color=discord.Color.orange())
    if kind != "Audio":
        embed.set_image(url=pictures[fresh[0]].url)
    result = await serveractions.ask(message, ALLOWED, "Ready to upload to Roblox. Press **Upload** to send it (nothing is sent until you do).",
                                     do, embed=embed, label="Upload", style=discord.ButtonStyle.success, icon="📤")
    result["skipped"] = len(skipped)
    return result


async def chat_upload(message: discord.Message, request: chat_actions.UploadRequest):
    images = [a for a in message.attachments if chat_actions.is_image_attachment(a.filename, a.content_type)]
    sounds = [a for a in message.attachments if chat_actions.is_audio_attachment(a.filename, a.content_type)]
    kind = request.kind
    if request.kind_guessed and sounds and not images:
        kind = "Audio"  # they attached a sound and didn't say what to make of it
    files = sounds if kind == "Audio" else images
    if not files:
        what, hint = ("audio files", "an MP3, OGG, WAV or FLAC file") if kind == "Audio" else ("pictures", "a PNG or JPEG picture")
        await chat_send(message, "Nothing to upload", f"I can only upload {what} I can see. Attach {hint} and ask again.",
                        discord.Color.orange(), flavor="failure")
        return
    chosen = files[:chat_actions.MAX_FILES]
    names = chat_actions.numbered_names(request.name, [a.filename for a in chosen])
    notes = []
    if request.kind_guessed and kind != "Audio":
        notes.append("You didn't say decal or image, so this is a decal. Say \"image\" next time if you want an image.")
    if len(files) > len(chosen):
        notes.append(f"I only take {chat_actions.MAX_FILES} files at a time; the rest were skipped.")
    await confirm_chat_upload(message, chosen, names, kind, request.access, "\n".join(notes), again=request.again)


def status_filter(status: str | None) -> dict:
    """Mongo filter: 'active' (the default) hides archived and rejected assets; 'archived', 'rejected' or 'all' show those."""
    if status == "archived":
        return {"status": "Archived"}
    if status == "rejected":
        return {"status": "Rejected"}
    if status == "all":
        return {}
    return {"status": {"$nin": ["Archived", "Rejected"]}}


async def chat_show(message: discord.Message, request: chat_actions.ShowRequest):
    query: dict = {"group_id": GROUP}
    if request.asset_ids:
        query["asset_id"] = {"$in": request.asset_ids}
    if request.kind:
        query["type"] = request.kind
    if request.name:
        query["name"] = {"$regex": re.escape(request.name), "$options": "i"}
    if not request.asset_ids:
        query.update(status_filter(request.status))
    rows = await assets.find(query).sort("_id", -1).limit(request.count).to_list(length=request.count)
    if not rows:
        await chat_send(message, "Nothing found", "I couldn't find a matching asset. Try an asset ID, a name, or ask for the latest ones.",
                        discord.Color.orange())
        return
    embeds, files = cards(rows)
    await chat_send(message, "Your assets", f"Showing {len(rows)} matching asset{'s' if len(rows) != 1 else ''}.", embeds=embeds, files=files)


async def chat_actions_handler(message: discord.Message) -> bool:
    """Called for the owner's DMs and home-channel messages before the AI chats. True = handled here.

    Only a clear request acts: an upload needs an attachment plus "upload"/"make this a decal" wording,
    and showing needs a show verb plus an asset word. Everything else goes on to normal AI chat.
    """
    text = (message.content or "").strip()
    if message.attachments:
        request = chat_actions.parse_upload(text)
        if request is None:
            return False
    else:
        request = chat_actions.parse_show(text)
        if request is None:
            return False
        if walle.enabled and walle.voice.available():
            return False  # the AI understands the request itself (cards, names, IDs, filters) and answers what was asked
    if not await chat_allowed(message):
        return False
    if isinstance(request, chat_actions.UploadRequest):
        await chat_upload(message, request)
    else:
        await chat_show(message, request)
    return True


walle.action_handler = chat_actions_handler


async def walle_tool(message: discord.Message, name: str, args: dict, images: list) -> dict:
    """Runs a tool the AI asked for. Only reached for the owner's DMs / home-channel messages."""
    if not await chat_allowed(message):
        return {"ok": False, "summary": "Not allowed."}
    if name in walle_tools.SERVER_TOOLS:
        keep = frozenset(i for i in (walle.config.home_channel_id, walle.config.voice_channel_id) if i)
        return await serveractions.run(name, args, message, bot, ALLOWED, walle.config.home_channel_id, keep)
    if name in (walle_tools.HARVEST, walle_tools.BANANA_LIST):
        who = message.author.display_name
        if name == walle_tools.HARVEST:
            if not await claim_once(f"banana:{message.author.id}", bananas.COOLDOWN_SECONDS):
                return {"ok": False, "summary": "The tree needs a few seconds to grow back. Tell them to wait a moment."}
            found = await bananas.harvest(db, message.author.id, args.get("count") or 1, today=walle.today())
            doc = await bananas.load(db, message.author.id)

            async def send_banana():
                await message.channel.send(embed=bananas.harvest_embed(found, doc, who), allowed_mentions=discord.AllowedMentions.none())

            walle.after_reply(message.id, send_banana)
            listing = "; ".join(f"{bananas.name_of(f['key'])} (+{f['value']} points{', a new type' if f['new'] else ''})" for f in found)
            return {"ok": True, "summary": f"You shook the tree and got: {listing}. A card with it appears right after your reply, so react to it in your own words."}
        doc = await bananas.load(db, message.author.id)
        discovered = sum(1 for k in bananas.ALL_KEYS if (doc.get("counts") or {}).get(k))

        async def send_collection():
            view = bananas.DexView(doc, who, ALLOWED)
            view.message = await message.channel.send(embed=bananas.dex_embed(doc, who, 0), view=view,
                                                       allowed_mentions=discord.AllowedMentions.none())

        walle.after_reply(message.id, send_collection)
        return {"ok": True, "summary": f"Their collection card appears right after your reply: {discovered} of {bananas.TOTAL_TYPES} banana types, {int(doc.get('score', 0))} points, rank {bananas.rank_for(int(doc.get('score', 0)))}."}
    if message.guild is not None and not walle.is_home(message.channel.id):
        return {"ok": False, "summary": "Uploads and asset cards only work in DMs and the private home channel."}
    if name == "upload_asset":
        sounds = [a for a in message.attachments if chat_actions.is_audio_attachment(a.filename, a.content_type)]
        kind = args.get("kind") if args.get("kind") in ("Decal", "Image", "Audio") else ("Audio" if sounds and not images else "Decal")
        access = args.get("access") if args.get("access") in ("Private", "Open Use") else "Private"
        if kind == "Audio":
            pictures = sounds
            if not pictures:
                return {"ok": False, "summary": "No audio file attached. Ask them to send an MP3, OGG, WAV or FLAC file with the request."}
        else:
            pictures = [a for a in images if chat_actions.is_image_attachment(a.filename, a.content_type)]
            if not pictures:
                return {"ok": False, "summary": "No PNG or JPEG picture to upload. Ask them to send one (Roblox only takes PNG or JPEG)."}
        chosen = pictures[:chat_actions.MAX_FILES]
        names = chat_actions.numbered_names(chat_actions.clean_name(args.get("name"), "") or None, [a.filename for a in chosen])
        given = [chat_actions.clean_name(str(n), "") for n in (args.get("names") or []) if isinstance(n, (str, int))]
        if len(given) == len(chosen) and all(given):
            names = given   # one name per picture, in the order they were sent
        notes = f"Only {chat_actions.MAX_FILES} pictures at a time, the rest were skipped." if len(pictures) > len(chosen) else ""
        result = await confirm_chat_upload(message, chosen, names, kind, access, notes, again=bool(args.get("again")))
        if not result.get("final"):
            skipped = f" {result['skipped']} of them were already uploaded before, so the preview skips them (they say \"upload again\" for a second copy)." if result.get("skipped") else ""
            result["summary"] = (f"Nothing is uploaded yet: I posted a preview of {len(chosen) - result.get('skipped', 0)} {kind}(s) ({', '.join(names)}, {access}) with an Upload button.{skipped} "
                                 "Tell them to press Upload to send it to Roblox.")
        return result
    if name == "list_pending_open_use":
        rows, total, moderating = await pending_summary()
        if not rows and not moderating:
            return {"ok": True, "summary": "Nothing is waiting for Open Use: every approved asset they asked to be Open Use is ticked off."}
        listing = "\n".join(f"- {r.get('name', '?')[:40]} | ID {r['asset_id']} | {r.get('type')} | https://create.roblox.com/store/asset/{r['asset_id']}" for r in rows)
        return {"ok": True, "summary": f"{total} approved asset(s) wait for Open Use; {moderating} more are still in moderation.\n{listing}\n"
                                       "Tell them which ones, with the links. Roblox's API can't switch Open Use on, so they must do it in Creator Hub (it can't be undone); "
                                       "after that they can tell you to mark them as done."}
    if name == "mark_open_use_done":
        ids = [str(a) for a in (args.get("asset_ids") or []) if str(a).isdigit()]
        if not ids and not args.get("all"):
            return {"ok": False, "summary": "Which assets? Ask for the asset IDs, or whether to tick off everything that's pending."}
        count = await mark_open_use_done(None if args.get("all") and not ids else ids)
        return {"ok": count > 0, "summary": f"Ticked off {count} asset(s) as Open Use done." if count else "None of those were waiting (wrong ID, not approved yet, or already ticked off)."}
    if name == "list_assets":
        query: dict = {"group_id": GROUP, **status_filter(args.get("status"))}
        if args.get("kind") in ("Decal", "Image", "Audio"):
            query["type"] = args["kind"]
        if args.get("name"):
            query["name"] = {"$regex": re.escape(str(args["name"])[:80]), "$options": "i"}
        try:
            limit = max(1, min(int(args.get("limit") or 60), 60))
        except (TypeError, ValueError):
            limit = 60
        total = await assets.count_documents(query)
        rows = await assets.find(query).sort("_id", -1).limit(limit).to_list(length=limit)
        if not rows:
            return {"ok": False, "summary": "No matching assets found."}
        listing = "\n".join(f"- {r.get('name', '?')[:40]} | ID {r['asset_id']} | {r.get('type')} | {r.get('status')}" for r in rows)
        more = f" Showing the newest {len(rows)} of {total}." if total > len(rows) else ""
        return {"ok": True, "summary": f"{total} matching asset(s).{more} Names, newest first:\n{listing}\n"
                                       "Answer exactly what they asked for, as a tidy '-' list: only names if they asked for names, names with IDs if they asked for IDs too, "
                                       "plus type or status only if they asked. Don't show picture cards."}
    if name == "show_assets":
        query: dict = {"group_id": GROUP}
        ids = [str(i) for i in (args.get("asset_ids") or []) if str(i).isdigit()][:chat_actions.MAX_SHOWN]
        if ids:
            query["asset_id"] = {"$in": ids}
        if args.get("kind") in ("Decal", "Image", "Audio"):
            query["type"] = args["kind"]
        if args.get("name"):
            query["name"] = {"$regex": re.escape(str(args["name"])[:80]), "$options": "i"}
        if not ids:  # asking for specific IDs shows them whatever their status
            query.update(status_filter(args.get("status")))
        try:
            count = max(1, min(int(args.get("count") or chat_actions.MAX_SHOWN), chat_actions.MAX_SHOWN))
        except (TypeError, ValueError):
            count = chat_actions.MAX_SHOWN
        rows = await assets.find(query).sort("_id", -1).limit(count).to_list(length=count)
        if not rows:
            return {"ok": False, "summary": "No matching assets found."}
        embeds, files = cards(rows)

        async def send_cards():
            await message.channel.send(embeds=embeds, files=files, mention_author=False,
                                       allowed_mentions=discord.AllowedMentions.none())

        walle.after_reply(message.id, send_cards)  # the cards follow the AI's comment, not the other way round
        listing = "; ".join(f"{r.get('name', '?')[:40]} (ID {r['asset_id']}, {r.get('status')})" for r in rows)
        return {"ok": True, "summary": (f"{len(rows)} asset card(s) will appear right after your reply: {listing}. "
                                        "Write your comment as an intro to them, and don't describe each card; they follow it.")}
    if name == "edit_asset":
        asset_id = str(args.get("asset_id", "")).strip()
        try:
            check_asset_id(asset_id)
            await owned(asset_id)
        except ValueError as exc:
            return {"ok": False, "summary": str(exc)}
        patch = {}
        if str(args.get("name") or "").strip():
            patch["displayName"] = str(args["name"]).strip()[:50]
        if str(args.get("description") or "").strip():
            patch["description"] = str(args["description"]).strip()[:1000]
        if not patch:
            return {"ok": False, "summary": "Ask what the new name or description should be. Access changes need Creator Hub."}
        form = FormData()
        form.add_field("request", json.dumps(patch), content_type="application/json")
        await roblox("PATCH", f"assets/{asset_id}", params={"updateMask": ",".join(patch)}, data=form)
        return {"ok": True, "summary": f"Roblox accepted the edit for asset {asset_id} ({', '.join(patch)} changed)."}
    if name in ("delete_asset", "restore_asset"):
        archiving = name == "delete_asset"
        query: dict = {"group_id": GROUP}
        ids = [str(i) for i in (args.get("asset_ids") or []) if str(i).isdigit()][:10]
        if ids:
            query["asset_id"] = {"$in": ids}
        elif args.get("name"):
            query["name"] = {"$regex": re.escape(str(args["name"])[:80]), "$options": "i"}
        else:
            return {"ok": False, "summary": "Ask which asset: I need an asset ID or part of its name."}
        if archiving:
            query["status"] = {"$ne": "Archived"}
        else:
            query["status"] = "Archived"
        rows = await assets.find(query).sort("_id", -1).limit(6).to_list(length=6)
        if not rows:
            return {"ok": False, "summary": "No matching " + ("tracked assets" if archiving else "archived assets") + " found."}
        if len(rows) > 5 and not ids:
            return {"ok": False, "summary": "That matches too many assets. Ask them to be more specific or give asset IDs."}
        if not archiving:
            return {"ok": True, "summary": await restore_assets(rows)}
        embed = discord.Embed(
            title=f"Archive {len(rows)} asset{'s' if len(rows) != 1 else ''}?",
            description="\n".join(f"• {r.get('name', '?')[:50]} (`{r['asset_id']}`, {r.get('type')})" for r in rows)
                        + "\n\nThey disappear from the website and from experiences that use them. This can be restored later.",
            color=discord.Color.red(),
        )
        return await serveractions.ask(message, ALLOWED, "Roblox archives assets instead of deleting them. Press **Archive** to do it.",
                                       lambda: archive_assets(rows), embed=embed, label="Archive", icon="🗑️")
    return {"ok": False, "summary": "Unknown tool."}


walle.tool_handler = walle_tool
walle.guest_ids = ALLOWED - {OWNER}  # the owner's alt: full access while /alt is on, asset help only when it's off


# --- Slash commands ------------------------------------------------------------

ACCESS_CHOICES = [
    app_commands.Choice(name="Private", value="Private"),
    app_commands.Choice(name="Open Use", value="Open Use"),
]


def everywhere(command):
    """Allow a command in servers, DMs and group DMs, for both install types."""
    command = app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)(command)
    return app_commands.allowed_installs(guilds=True, users=True)(command)


@tree.command(name="decals", description="Upload a group decal")
@everywhere
@app_commands.choices(access=ACCESS_CHOICES)
@app_commands.describe(attachment="PNG or JPEG", access="Requested access", name="Name for the decal (default: the file name)", again="Upload it even if this exact file was uploaded before")
async def decals(i: discord.Interaction, attachment: discord.Attachment, access: str, name: app_commands.Range[str, None, 50] = "", again: bool = False):
    await upload(i, attachment, access, "Decal", name, again)


@tree.command(name="image", description="Upload a group image")
@everywhere
@app_commands.choices(access=ACCESS_CHOICES)
@app_commands.describe(attachment="PNG or JPEG", access="Requested access", name="Name for the image (default: the file name)", again="Upload it even if this exact file was uploaded before")
async def image(i: discord.Interaction, attachment: discord.Attachment, access: str, name: app_commands.Range[str, None, 50] = "", again: bool = False):
    await upload(i, attachment, access, "Image", name, again)


@tree.command(name="audio", description="Upload a group audio file")
@everywhere
@app_commands.choices(access=ACCESS_CHOICES)
@app_commands.describe(attachment="MP3, OGG, WAV or FLAC (up to 20 MB, 7 minutes)", access="Requested access", name="Name for the audio (default: the file name)", again="Upload it even if this exact file was uploaded before")
async def audio(i: discord.Interaction, attachment: discord.Attachment, access: str, name: app_commands.Range[str, None, 50] = "", again: bool = False):
    await upload(i, attachment, access, "Audio", name, again)


@tree.command(name="banana", description="Make July harvest a banana from his tree, or see your banana collection")
@everywhere
@app_commands.choices(action=[app_commands.Choice(name="Harvest a banana", value="harvest"), app_commands.Choice(name="List my collection", value="list")])
@app_commands.describe(action="Harvest (default) or list your collection", count="How many times to shake the tree (1 to 5)")
async def banana(i: discord.Interaction, action: str = "harvest", count: app_commands.Range[int, 1, 5] = 1):
    if i.user.id not in ALLOWED:
        await reply(i, "Access denied", "Only authorized accounts can use this app.", discord.Color.red())
        return
    await i.response.defer(thinking=True)  # public: the banana is for showing off
    who = i.user.display_name
    if action == "list":
        doc = await bananas.load(db, i.user.id)
        view = bananas.DexView(doc, who, ALLOWED)
        view.message = await i.followup.send(embed=bananas.dex_embed(doc, who, 0), view=view, wait=True)
        return
    if not await claim_once(f"banana:{i.user.id}", bananas.COOLDOWN_SECONDS):
        await i.followup.send("july still catching his breath! try again in a few seconds", ephemeral=True)
        return
    found = await bananas.harvest(db, i.user.id, count, today=walle.today())
    await i.followup.send(embed=bananas.harvest_embed(found, await bananas.load(db, i.user.id), who))


@tree.command(name="list", description="List tracked group assets")
@everywhere
@app_commands.describe(page="Page number", show="active (default, hides archived and rejected), archived, rejected or all")
async def list_assets(i: discord.Interaction, page: app_commands.Range[int, 1, 100000] = 1,
                      show: typing.Literal["active", "archived", "rejected", "all"] = "active"):
    if not await authorized(i):
        return
    rows = await assets.find({"group_id": GROUP, **status_filter(show)}).sort("_id", -1).skip((page - 1) * 5).limit(5).to_list(length=5)
    if rows:
        shown, files = cards(rows)
        embeds = [panel("Asset library", f"Page {page}")] + shown
    else:
        embeds, files = [panel("Asset library", "No assets on this page.")], []
    await i.followup.send(embeds=embeds, files=files, ephemeral=True)


PENDING_SHOWN = 15


def pending_query() -> dict:
    """Approved assets that were uploaded asking for Open Use and haven't been ticked off as done."""
    return {"group_id": GROUP, "requested_access": "Open Use", "status": "Approved", "open_use_done": {"$ne": True}}


async def pending_summary() -> tuple[list[dict], int, int]:
    """(rows to show, total waiting, how many more are still in moderation and can't be switched yet)."""
    total = await assets.count_documents(pending_query())
    rows = await assets.find(pending_query()).sort("_id", 1).limit(PENDING_SHOWN).to_list(length=PENDING_SHOWN)
    moderating = await assets.count_documents({"group_id": GROUP, "requested_access": "Open Use", "status": {"$nin": ["Approved", "Rejected", "Archived"]},
                                               "open_use_done": {"$ne": True}})
    return rows, total, moderating


def pending_lines(rows: list[dict], total: int, moderating: int) -> str:
    if not rows and not moderating:
        return "Nothing is waiting. Every approved asset you asked to be Open Use is ticked off."
    lines = [f"{n}. **{row.get('name', '?')[:40]}** · {row.get('type', '?')} · [open it](https://create.roblox.com/store/asset/{row['asset_id']}) · `{row['asset_id']}`"
             for n, row in enumerate(rows, 1)]
    if total > len(rows):
        lines.append(f"…and {total - len(rows)} more.")
    if rows:
        lines.append("\nOpen each one in Creator Hub and switch on **Open Use** yourself (Roblox's API can't do it, and it can't be undone). Then tick them off here.")
    if moderating:
        lines.append(f"\n⏳ {moderating} more {'is' if moderating == 1 else 'are'} still in moderation and can't be switched yet.")
    return "\n".join(lines)


async def mark_open_use_done(asset_ids: list[str] | None) -> int:
    """Tick off the given asset IDs (or every pending one when None). Returns how many were changed."""
    query = pending_query()
    if asset_ids is not None:
        query["asset_id"] = {"$in": [str(a) for a in asset_ids]}
    result = await assets.update_many(query, {"$set": {"open_use_done": True}})
    return result.modified_count


class PendingView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=300)

    @discord.ui.button(label="Mark all as done", style=discord.ButtonStyle.success, emoji="✅")
    async def done(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id not in ALLOWED:
            await interaction.response.send_message("This isn't yours to press.", ephemeral=True)
            return
        self.stop()
        count = await mark_open_use_done(None)
        await interaction.response.edit_message(embed=panel("Open Use", f"Ticked off {count} asset{'s' if count != 1 else ''}."), view=None)


@tree.command(name="pending", description="Assets waiting for you to switch on Open Use in Creator Hub")
@everywhere
@app_commands.choices(action=[app_commands.Choice(name="Show the list", value="list"), app_commands.Choice(name="Mark one as done", value="done"),
                              app_commands.Choice(name="Mark all as done", value="all")])
@app_commands.describe(action="Show the list (default) or tick assets off once you've switched them on", asset_id="The asset ID to tick off (for 'Mark one as done')")
async def pending(i: discord.Interaction, action: str = "list", asset_id: str = ""):
    if not await authorized(i):
        return
    if action == "done":
        ids = re.findall(r"\d{5,}", asset_id)
        if not ids:
            await reply(i, "Open Use", "Give me the asset ID to tick off.", discord.Color.orange())
            return
        count = await mark_open_use_done(ids)
        await reply(i, "Open Use", f"Ticked off {count} asset{'s' if count != 1 else ''}." if count else "None of those were waiting (wrong ID, not approved yet, or already ticked off).",
                    discord.Color.green() if count else discord.Color.orange())
        return
    if action == "all":
        count = await mark_open_use_done(None)
        await reply(i, "Open Use", f"Ticked off {count} asset{'s' if count != 1 else ''}.", discord.Color.green())
        return
    rows, total, moderating = await pending_summary()
    await i.followup.send(embed=panel(f"Waiting for Open Use ({total})", pending_lines(rows, total, moderating), discord.Color.orange()),
                          view=PendingView() if rows else discord.utils.MISSING, ephemeral=True)


@tree.command(name="view", description="View a tracked asset")
@everywhere
async def view(i: discord.Interaction, asset_id: str):
    if not await authorized(i):
        return
    check_asset_id(asset_id)
    row = await assets.find_one({"asset_id": asset_id, "group_id": GROUP})
    if not row:
        raise ValueError("Asset not found.")
    embed, file = asset_card(row)
    await i.followup.send(embed=embed, **({"file": file} if file else {}), ephemeral=True)


@tree.command(name="edit", description="Edit tracked asset metadata")
@everywhere
async def edit(i: discord.Interaction, asset_id: str, name: str = "", description: str = ""):
    if not await authorized(i):
        return
    await owned(asset_id)
    patch = {}
    if name:
        patch["displayName"] = name[:50]
    if description:
        patch["description"] = description[:1000]
    if not patch:
        raise ValueError("Provide a name or description. Access changes require Creator Hub.")
    form = FormData()
    form.add_field("request", json.dumps(patch), content_type="application/json")
    await roblox("PATCH", f"assets/{asset_id}", params={"updateMask": ",".join(patch)}, data=form)
    await reply(i, "Edit submitted", f"Asset ID: `{asset_id}`\nRoblox accepted the request.", discord.Color.orange(), flavor="success")


@tree.command(name="archive", description="Archive a tracked asset (Roblox has no permanent delete)")
@everywhere
async def archive_cmd(i: discord.Interaction, asset_id: str):
    if not await authorized(i):
        return
    row, _ = await owned(asset_id)
    await reply(i, "Asset archived", await archive_assets([row]), discord.Color.orange(), flavor="success")


@tree.command(name="restore", description="Restore an archived asset")
@everywhere
async def restore(i: discord.Interaction, asset_id: str):
    if not await authorized(i):
        return
    check_asset_id(asset_id)
    row = await assets.find_one({"asset_id": asset_id, "group_id": GROUP})
    if not row:
        raise ValueError("Asset not tracked by this bot for your group.")
    await reply(i, "Asset restored", await restore_assets([row]), discord.Color.orange(), flavor="success")


walle_commands.setup(tree, walle, authorized=authorized, everywhere=everywhere, allowed=ALLOWED)
server_commands.setup(tree, authorized=authorized, everywhere=everywhere, flavor=walle.flavor)


@tree.error
async def on_command_error(i: discord.Interaction, exc):
    original = getattr(exc, "original", exc)
    log.error(
        "Command %s failed: %s HTTP=%s code=%s",
        getattr(i.command, "name", "unknown"), type(original).__name__,
        getattr(original, "status", None), getattr(original, "code", None),
    )
    if isinstance(original, discord.HTTPException):
        msg = f"Discord HTTP {original.status}"
    elif isinstance(original, ValueError):
        msg = str(original)[:300]
    else:
        msg = "An internal or external service error occurred. Try again later."
        if not isinstance(original, (ClientError, asyncio.TimeoutError)):
            await guard.record(f"command:{getattr(i.command, 'name', 'unknown')}", original, state="warning")
    if "<html" in msg.lower() or "<!doctype" in msg.lower():
        msg = "External API returned an HTML error page."
    try:
        await reply(i, "Request failed", msg, discord.Color.red(), flavor="failure")
    except discord.HTTPException as delivery:
        log.warning("Could not deliver error embed: HTTP %s code=%s", delivery.status, delivery.code)


# --- Web server (Render health checks) ---------------------------------------

STARTED = time.monotonic()
supervisor: Supervisor | None = None
_last_health = [time.monotonic()]


def bot_state() -> str:
    return supervisor.state if supervisor else "starting"


activity_app = activity.Activity(db, ALLOWED, claim_once, walle.today, lambda: bot.application_id)


async def health(request):
    """Lightweight and always 200 (also during a Discord cooldown). It never touches Discord."""
    if "frame_id" in request.query or "instance_id" in request.query:
        return await activity_app.page(request)  # Discord opens the Activity at "/" with these in the address
    now = time.monotonic()
    idle = now - _last_health[0]
    _last_health[0] = now
    if idle > 1200:
        # Render spins free services down after ~15 idle minutes; a long gap means this request woke it.
        log.info("Health request after %.0f s without traffic (the instance was probably asleep)", idle)
    # 204 with no body and one tiny header, so uptime pingers (cron-job.org) never see "output too large".
    # The bot's state is on /ready.
    return web.Response(status=204, headers={"Cache-Control": "no-store"})


async def readiness(request):
    ready = bot.is_ready()
    return web.Response(text="OK" if ready else f"WAIT: {bot_state()}", status=200 if ready else 503)


async def start_web():
    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    app.router.add_get("/ready", readiness)
    activity_app.register(app)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", env_number("PORT", 10000, int, 1)).start()
    return runner


# --- Startup -------------------------------------------------------------------

async def prepare_database():
    """MongoDB first: the cooldown and the instance lease live there. No Discord request is made."""
    while True:
        try:
            await db.command("ping")
            await assets.create_index("asset_id", unique=True)
            await jobs.create_index("operation", unique=True)
            return
        except Exception as exc:
            log.warning("MongoDB not reachable yet (%s); not logging in. Retrying in 15 s", type(exc).__name__)
            await asyncio.sleep(15)


async def main():
    global supervisor
    log.info("Starting instance %s", INSTANCE_ID)
    runner = await start_web()  # 1. health server first, so Render and the cron ping see 200 immediately
    try:
        await prepare_database()  # 2. MongoDB
        clear = (os.getenv("CLEAR_SAVED_COOLDOWN") or "").strip().lower() in ("1", "true", "yes", "on")
        install_pacer(bot.http, env_number("DISCORD_MIN_REQUEST_INTERVAL", 0.25, float, 0))  # at most ~4 REST requests/s
        supervisor = Supervisor(
            bot, os.environ["DISCORD_TOKEN"], db.runtime, log, after_ready=after_ready, clear_cooldown=clear,
            on_stop=guard.mark_clean,
        )
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(guard.loop_handler)  # errors nobody caught become crash reports, not silence
        for name in ("SIGTERM", "SIGINT"):  # Render sends SIGTERM on deploy: release the lease quickly
            try:
                loop.add_signal_handler(getattr(signal, name), supervisor.request_shutdown)
            except (NotImplementedError, RuntimeError):
                pass
        await supervisor.run()  # 3-9. lease, cooldown, login, gateway, optional startup, keep the lease
    except Exception as exc:
        # A real crash: leave a report for the next run, then exit non-zero so the host restarts the process.
        log.exception("The bot crashed")
        await guard.record_fatal(exc)
        raise
    finally:
        await activity_app.close()
        await runner.cleanup()
        await db.client.close()


if __name__ == "__main__":
    asyncio.run(main())
