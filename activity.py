"""July's Discord Activity: a banana-tree game that opens inside Discord, like the apps in the Activities shelf.

The page itself is static (activity_static/). The API below talks to the same MongoDB as /banana, so the
bananas you shake in the Activity are the same ones in your /banana collection.

Needed on Render: DISCORD_CLIENT_SECRET (Developer Portal > OAuth2). The client id is the bot's own application id,
or DISCORD_CLIENT_ID if you set it. Only the allowed users can play.
"""
from __future__ import annotations

import logging
import os
import time
from pathlib import Path

import aiohttp
from aiohttp import web

import bananas

log = logging.getLogger("july.activity")
STATIC = Path(__file__).parent / "activity_static"
DISCORD_API = "https://discord.com/api/v10"
TOKEN_CACHE_SECONDS = 300
MAX_CACHE = 200


class Activity:
    def __init__(self, db, allowed: set[int], claim_once, today, client_id):
        self.db, self.allowed, self.claim_once, self.today, self._client_id = db, set(allowed), claim_once, today, client_id
        self.secret = os.getenv("DISCORD_CLIENT_SECRET", "").strip()
        self._tokens: dict[str, tuple[int, float]] = {}
        self._http: aiohttp.ClientSession | None = None

    # -- helpers ---------------------------------------------------------------
    def client_id(self) -> str:
        return os.getenv("DISCORD_CLIENT_ID", "").strip() or str(self._client_id() or "")

    def session(self) -> aiohttp.ClientSession:
        if self._http is None or self._http.closed:
            self._http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10))
        return self._http

    async def close(self):
        if self._http and not self._http.closed:
            await self._http.close()

    async def user_id(self, request: web.Request) -> int | None:
        """The Discord user behind this request's access token (checked with Discord), or None."""
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Bearer ") or len(auth) > 300:
            return None
        token = auth[7:].strip()
        hit = self._tokens.get(token)
        now = time.monotonic()
        if hit and hit[1] > now:
            return hit[0]
        try:
            async with self.session().get(f"{DISCORD_API}/users/@me", headers={"Authorization": f"Bearer {token}"}) as r:
                if r.status != 200:
                    return None
                uid = int((await r.json())["id"])
        except (aiohttp.ClientError, KeyError, ValueError, TimeoutError):
            return None
        if len(self._tokens) >= MAX_CACHE:
            self._tokens = {t: v for t, v in self._tokens.items() if v[1] > now}
            if len(self._tokens) >= MAX_CACHE:
                self._tokens.clear()
        self._tokens[token] = (uid, now + TOKEN_CACHE_SECONDS)
        return uid

    def _season(self) -> dict | None:
        import seasons
        ev = seasons.festive(self.today())
        return {"name": ev.name, "emoji": ev.emoji, "bonus": int(seasons.BONUS * 100)} if ev else None

    # -- routes ------------------------------------------------------------------
    async def page(self, request: web.Request):
        html = (STATIC / "index.html").read_text(encoding="utf-8").replace("__CLIENT_ID__", self.client_id())
        return web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-store"})

    async def token(self, request: web.Request):
        """Trade the code from Discord's authorize step for an access token (needs the client secret)."""
        if not self.secret or not self.client_id():
            log.warning("Activity login failed: DISCORD_CLIENT_SECRET (or the client id) is not set")
            return web.json_response({"error": "The bot is missing DISCORD_CLIENT_SECRET."}, status=503)
        try:
            body = await request.json()
            code = str(body["code"])[:200]
        except Exception:
            return web.json_response({"error": "bad request"}, status=400)
        form = {"client_id": self.client_id(), "client_secret": self.secret, "grant_type": "authorization_code", "code": code}
        try:
            async with self.session().post(f"{DISCORD_API}/oauth2/token", data=form) as r:
                data = await r.json(content_type=None)
                if r.status != 200 or "access_token" not in data:
                    log.warning("Activity token exchange failed: HTTP %s %s", r.status, str(data.get("error_description") or data.get("error"))[:120])
                    return web.json_response({"error": "Discord refused the login."}, status=502)
        except (aiohttp.ClientError, TimeoutError):
            return web.json_response({"error": "Could not reach Discord."}, status=502)
        return web.json_response({"access_token": data["access_token"]})

    async def _authorized(self, request: web.Request):
        uid = await self.user_id(request)
        if uid is None:
            return None, web.json_response({"error": "Please reopen the activity."}, status=401)
        if uid not in self.allowed:
            return None, web.json_response({"error": "This activity is only for July's owners."}, status=403)
        return uid, None

    async def state(self, request: web.Request):
        uid, err = await self._authorized(request)
        if err:
            return err
        doc = await bananas.load(self.db, uid)
        return web.json_response({"catalog": bananas.catalog(), "state": bananas.state_of(doc), "season": self._season()})

    async def harvest(self, request: web.Request):
        uid, err = await self._authorized(request)
        if err:
            return err
        if not await self.claim_once(f"banana:{uid}", bananas.COOLDOWN_SECONDS):
            return web.json_response({"error": "wait", "wait": bananas.COOLDOWN_SECONDS}, status=429)
        found = await bananas.harvest(self.db, uid, 1, today=self.today())
        item = found[0]
        doc = await bananas.load(self.db, uid)
        out = {k: item[k] for k in ("key", "value", "new", "owned", "line") if k in item}
        out.update(name=bananas.name_of(item["key"]), emoji=bananas.emoji_of(item["key"]),
                   season=item.get("season"), bonus=item.get("bonus", 0))
        return web.json_response({"found": out, "state": bananas.state_of(doc)})

    def register(self, app: web.Application):
        app.router.add_post("/api/token", self.token)
        app.router.add_get("/api/state", self.state)
        app.router.add_post("/api/harvest", self.harvest)
        app.router.add_static("/activity/", STATIC, follow_symlinks=False)
