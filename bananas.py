"""July's banana tree: harvest bananas of different ripeness and rarity, and keep a collection.

Every banana is a ripeness (unripe, ripe, overripe, spoiled) combined with a material (plain, bronze ... cosmic), so
there are 48 kinds to find. Each user's collection is one MongoDB document in `bananas`.
"""

import random
import time

import discord

import seasons

RIPENESS = [  # key, label, weight, base value
    ("unripe", "Unripe", 22, 4),
    ("ripe", "Ripe", 50, 10),
    ("overripe", "Overripe", 18, 6),
    ("spoiled", "Spoiled", 10, 1),
]
MATERIALS = [  # key, label, relative weight, value multiplier, emoji, colour
    ("common", "", 480, 1, "🍌", 0xF1C40F),
    ("bronze", "Bronze", 150, 2, "🥉", 0xCD7F32),
    ("copper", "Copper", 100, 3, "🟠", 0xB87333),
    ("silver", "Silver", 90, 5, "🥈", 0xC0C0C0),
    ("golden", "Golden", 60, 10, "🥇", 0xFFD700),
    ("emerald", "Emerald", 30, 20, "💚", 0x2ECC71),
    ("sapphire", "Sapphire", 25, 25, "🔷", 0x3B82F6),
    ("ruby", "Ruby", 20, 30, "❤️", 0xE0115F),
    ("diamond", "Diamond", 12, 60, "💎", 0x7DF9FF),
    ("obsidian", "Obsidian", 8, 80, "⬛", 0x2B2B3A),
    ("rainbow", "Rainbow", 4, 150, "🌈", 0xFF69B4),
    ("cosmic", "Cosmic", 1, 500, "🌌", 0x7B2FF7),
]
RANKS = [(0, "Seedling"), (50, "Banana Peeler"), (250, "Tree Shaker"), (1000, "Bunch Collector"),
         (5000, "Plantation Boss"), (20000, "Banana Baron"), (80000, "Banana King")]
COOLDOWN_SECONDS = 6
MAX_PER_HARVEST = 5

_RIP = {k: (label, w, base) for k, label, w, base in RIPENESS}
_MAT = {k: (label, w, mult, emoji, colour) for k, label, w, mult, emoji, colour in MATERIALS}
ALL_KEYS = [f"{r[0]}_{m[0]}" for m in MATERIALS for r in RIPENESS]  # grouped by material, plainest first
TOTAL_TYPES = len(ALL_KEYS)
PAGE_MATERIALS = 4  # materials per page of the collection

# July's reactions (his style: lowercase, no commas or periods). Picked by how rare the find is.
LINES_SPOILED = ["eww it squishy", "uh oh this one went bad", "me not eat that one", "oopsie it rotten"]
LINES_COMMON = ["got one", "shake shake shake and plop", "nice banana", "tree gave me a banana", "yum maybe"]
LINES_RARE = ["ooh shiny one", "wow this one sparkle", "look look this one special", "me find a good one"]
LINES_EPIC = ["wow wow wow", "boss look at this", "me not believe it", "this one so pretty me almost cry"]
LINES_LEGEND = ["me am shaking", "the whole tree glow", "no way no way no way", "best day of my life"]


def value_of(key: str) -> int:
    ripe, mat = key.split("_", 1)
    return _RIP[ripe][2] * _MAT[mat][2]


def name_of(key: str) -> str:
    ripe, mat = key.split("_", 1)
    label = _MAT[mat][0]
    return f"{_RIP[ripe][0]} {label + ' ' if label else ''}Banana"


def emoji_of(key: str) -> str:
    return _MAT[key.split("_", 1)[1]][3]


def colour_of(key: str) -> int:
    return _MAT[key.split("_", 1)[1]][4]


def roll(rng: random.Random | None = None) -> str:
    rng = rng or random
    ripe = rng.choices([r[0] for r in RIPENESS], weights=[r[2] for r in RIPENESS])[0]
    mat = rng.choices([m[0] for m in MATERIALS], weights=[m[2] for m in MATERIALS])[0]
    return f"{ripe}_{mat}"


def line_for(key: str, rng: random.Random | None = None) -> str:
    rng = rng or random
    ripe, mat = key.split("_", 1)
    if mat in ("diamond", "obsidian", "rainbow", "cosmic"):
        pool = LINES_LEGEND
    elif mat in ("emerald", "sapphire", "ruby"):
        pool = LINES_EPIC
    elif ripe == "spoiled":
        pool = LINES_SPOILED
    elif mat in ("silver", "golden"):
        pool = LINES_RARE
    else:
        pool = LINES_COMMON
    return rng.choice(pool).lower()


def rank_for(score: int) -> str:
    return [name for need, name in RANKS if score >= need][-1]


def next_rank(score: int) -> tuple[str, int] | None:
    for need, name in RANKS:
        if score < need:
            return name, need - score
    return None


async def harvest(db, user_id: int, count: int = 1, rng: random.Random | None = None, today=None) -> list[dict]:
    """Shake the tree `count` times. Returns one dict per banana: key, value, new (first of its kind), owned (how many now)."""
    count = max(1, min(int(count), MAX_PER_HARVEST))
    found = []
    fest = seasons.festive(today) if today else None  # a real event gives a bonus
    for _ in range(count):
        key = roll(rng)
        base = value_of(key)
        value = max(base + 1, round(base * (1 + seasons.BONUS))) if fest else base
        doc = await db.bananas.find_one_and_update(
            {"_id": user_id},
            {"$inc": {"total": 1, "score": value, f"counts.{key}": 1}, "$set": {"last_at": time.time()}},
            upsert=True, return_document=True,  # AFTER
        )
        owned = (doc.get("counts") or {}).get(key, 1)
        best = (doc.get("best") or {}).get("value", 0)
        if value > best:
            await db.bananas.update_one({"_id": user_id}, {"$set": {"best": {"key": key, "value": value, "at": time.time()}}})
        item = {"key": key, "value": value, "new": owned == 1, "owned": owned, "line": line_for(key, rng)}
        if today:
            sl = seasons.banana_line(today, rng)
            if sl:
                item["season"] = f"{sl[0].emoji} {sl[1]}"
            if fest:
                item["bonus"] = value - base
        found.append(item)
    return found


async def load(db, user_id: int) -> dict:
    return await db.bananas.find_one({"_id": user_id}) or {"_id": user_id, "total": 0, "score": 0, "counts": {}}


def harvest_embed(found: list[dict], doc: dict, who: str) -> discord.Embed:
    top = max(found, key=lambda f: f["value"])
    if len(found) == 1:
        title = f"{emoji_of(top['key'])} {name_of(top['key'])}"
        body = f"*{top['line']}*\n\n**+{top['value']}** points" + ("  ·  ✨ **new type!**" if top["new"] else f"  ·  you own **{top['owned']}**")
    else:
        title = f"{emoji_of(top['key'])} July shook the tree {len(found)} times"
        lines = [f"{emoji_of(f['key'])} {name_of(f['key'])}  **+{f['value']}**" + ("  ✨ new" if f["new"] else "") for f in found]
        body = f"*{top['line']}*\n\n" + "\n".join(lines) + f"\n\n**+{sum(f['value'] for f in found)}** points"
    flavour = top.get("season")
    if flavour:
        bonus = sum(f.get("bonus", 0) for f in found)
        body += f"\n\n{flavour}" + (f"  ·  festive bonus **+{bonus}**" if bonus else "")
    discovered = sum(1 for k in ALL_KEYS if (doc.get("counts") or {}).get(k))
    e = discord.Embed(title=title, description=body, color=colour_of(top["key"]))
    e.set_footer(text=f"{who} · {discovered}/{TOTAL_TYPES} types · {doc.get('score', 0):,} points · {rank_for(doc.get('score', 0))}")
    return e


def _pages() -> list[list[str]]:
    per = PAGE_MATERIALS * len(RIPENESS)
    return [ALL_KEYS[i:i + per] for i in range(0, TOTAL_TYPES, per)]


def dex_embed(doc: dict, who: str, page: int) -> discord.Embed:
    counts = doc.get("counts") or {}
    pages = _pages()
    page = max(0, min(page, len(pages) - 1))
    discovered = sum(1 for k in ALL_KEYS if counts.get(k))
    score = int(doc.get("score", 0))
    nxt = next_rank(score)
    head = (f"Collection: **{discovered / TOTAL_TYPES:.1%}** ({discovered}/{TOTAL_TYPES} types)\n"
            f"Rank: **{rank_for(score)}**" + (f" (next: {nxt[0]} in {nxt[1]:,} points)" if nxt else " (top rank!)") + "\n"
            f"Harvested: **{int(doc.get('total', 0)):,}** bananas · **{score:,}** points")
    best = doc.get("best")
    if best and best.get("key") in ALL_KEYS:
        head += f"\nBest find: {emoji_of(best['key'])} **{name_of(best['key'])}**"
    keys = pages[page]
    owned = [k for k in keys if counts.get(k)]
    missing = [k for k in keys if not counts.get(k)]
    e = discord.Embed(title=f"🍌 {who}'s banana collection", description=head, color=0xF1C40F)
    e.add_field(name=f"Owned ({len(owned)}/{len(keys)})",
                value="\n".join(f"{emoji_of(k)} {name_of(k)} ×{counts[k]}" for k in owned) or "None on this page yet.", inline=False)
    e.add_field(name="Missing",
                value="\n".join(f"▫️ {name_of(k)}" for k in missing) or "You have them all here! 🎉", inline=False)
    e.set_footer(text=f"Page {page + 1}/{len(pages)}")
    return e


class DexView(discord.ui.View):
    """« Back Next » Quit, like a paged card list. Only the allowed users can press the buttons."""

    def __init__(self, doc: dict, who: str, allowed: frozenset, page: int = 0):
        super().__init__(timeout=180)
        self.doc, self.who, self.allowed, self.page = doc, who, allowed, page
        self.message: discord.Message | None = None
        self._sync()

    def _sync(self):
        last = len(_pages()) - 1
        self.first.disabled = self.back.disabled = self.page <= 0
        self.next.disabled = self.last.disabled = self.page >= last

    async def _go(self, interaction: discord.Interaction, page: int):
        if interaction.user.id not in self.allowed:
            await interaction.response.send_message("This isn't yours.", ephemeral=True)
            return
        self.page = page
        self._sync()
        await interaction.response.edit_message(embed=dex_embed(self.doc, self.who, self.page), view=self)

    @discord.ui.button(label="«", style=discord.ButtonStyle.secondary)
    async def first(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._go(interaction, 0)

    @discord.ui.button(label="Back", style=discord.ButtonStyle.primary)
    async def back(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._go(interaction, self.page - 1)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.primary)
    async def next(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._go(interaction, self.page + 1)

    @discord.ui.button(label="»", style=discord.ButtonStyle.secondary)
    async def last(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._go(interaction, len(_pages()) - 1)

    @discord.ui.button(label="Quit", style=discord.ButtonStyle.danger)
    async def quit(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id not in self.allowed:
            await interaction.response.send_message("This isn't yours.", ephemeral=True)
            return
        self.stop()
        await interaction.response.edit_message(embed=dex_embed(self.doc, self.who, self.page), view=None)

    async def on_timeout(self):
        if self.message is not None:
            try:
                await self.message.edit(view=None)
            except discord.HTTPException:
                pass


def catalog() -> dict:
    """Everything the in-app game needs to draw the collection: materials, ripeness levels and every type."""
    total_w = sum(m[2] for m in MATERIALS)
    return {
        "materials": [{"key": k, "label": label or "Plain", "emoji": emoji, "colour": f"#{colour:06x}", "mult": mult,
                       "odds": round(100 * w / total_w, 2)} for k, label, w, mult, emoji, colour in MATERIALS],
        "ripeness": [{"key": k, "label": label, "base": base} for k, label, w, base in RIPENESS],
        "types": [{"key": k, "name": name_of(k), "emoji": emoji_of(k), "value": value_of(k)} for k in ALL_KEYS],
        "ranks": [{"at": at, "name": name} for at, name in RANKS],
        "cooldown": COOLDOWN_SECONDS,
    }


def state_of(doc: dict) -> dict:
    """A user's progress as plain JSON."""
    counts = {k: int(v) for k, v in (doc.get("counts") or {}).items() if k in ALL_KEYS and v}
    score = int(doc.get("score", 0))
    nxt = next_rank(score)
    best = doc.get("best") or {}
    return {
        "score": score, "total": int(doc.get("total", 0)), "counts": counts, "discovered": len(counts),
        "types": TOTAL_TYPES, "rank": rank_for(score), "next": ({"name": nxt[0], "in": nxt[1]} if nxt else None),
        "best": best.get("key") if best.get("key") in ALL_KEYS else None,
    }
