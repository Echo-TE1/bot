"""Seasonal events: July notices the date and gets festive (Christmas, Halloween, Valentine's, Lunar New Year,  ).

Dates are worked out in the owner's time zone. Fixed-date events are rules; Easter is computed; moon-based
holidays (Lunar New Year, Eid, Diwali, Hanukkah) come from a table for 2026-2030 and are windows of several
days so being a day off does not matter. After 2030 those events just stay quiet until the table is extended.
Lines follow July's writing style: lowercase, no commas or periods ("!" and "?" are fine).
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field
from datetime import date, timedelta

BONUS = 0.25  # festive banana bonus while an event is on


@dataclass(frozen=True)
class Event:
    key: str
    name: str
    emoji: str
    start: tuple      # (month, day) or a callable year -> date
    end: tuple | None = None
    note: str = ""    # what the AI may lean on
    banana: tuple = ()   # banana flavour lines
    greet: tuple = ()    # one-time greeting lines
    background: bool = False  # plain seasons: flavour only, no greeting or bonus
    table: dict = field(default_factory=dict)  # year -> date for moon-based events
    before: int = 0
    after: int = 0
    nights: int = 0   # window length for table events that start at a date (Hanukkah)


# Moon-based dates. Lunar New Year is confirmed for 2026-2028; the rest are the published astronomical dates
# (Diwali and Eid can differ by a day depending on sighting, which the multi-day windows absorb).
LUNAR_NEW_YEAR = {2026: date(2026, 2, 17), 2027: date(2027, 2, 6), 2028: date(2028, 1, 26), 2029: date(2029, 2, 13), 2030: date(2030, 2, 3)}
ZODIAC = {2026: "horse", 2027: "goat", 2028: "monkey", 2029: "rooster", 2030: "dog"}
EID_FITR = {2026: date(2026, 3, 20), 2027: date(2027, 3, 9), 2028: date(2028, 2, 26), 2029: date(2029, 2, 14), 2030: date(2030, 2, 4)}
EID_ADHA = {2026: date(2026, 5, 27), 2027: date(2027, 5, 16), 2028: date(2028, 5, 5), 2029: date(2029, 4, 24), 2030: date(2030, 4, 13)}
DIWALI = {2026: date(2026, 11, 8), 2027: date(2027, 10, 29), 2028: date(2028, 10, 17), 2029: date(2029, 11, 5), 2030: date(2030, 10, 26)}
HANUKKAH = {2026: date(2026, 12, 4), 2027: date(2027, 12, 24), 2028: date(2028, 12, 12), 2029: date(2029, 12, 1), 2030: date(2030, 12, 20)}  # first evening


def easter(year: int) -> date:
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = (h + l - 7 * m + 114) % 31 + 1
    return date(year, month, day)


def thanksgiving(year: int) -> date:  # fourth Thursday of November
    d = date(year, 11, 1)
    d += timedelta(days=(3 - d.weekday()) % 7)
    return d + timedelta(days=21)


EVENTS: list[Event] = [
    Event("new_year", "New Year", "🎆", (12, 30), (1, 3),
          "It is the New Year celebration. A small happy new-year touch fits.",
          ("tastes like a fresh start", "new year banana with extra sparkle", "first banana of the new year"),
          ("happy new year boss! me ready for a whole year of bananas", "new year new bananas! happy new year", "yay a brand new year! me stay up so late")),
    Event("lunar_new_year", "Lunar New Year", "🧧", "lny", None,
          "It is Lunar New Year. Lucky red envelopes, lanterns and good fortune fit. Be warm and respectful.",
          ("this one lucky like a red envelope", "lantern light makes it taste sweeter", "tastes like good fortune"),
          ("happy lunar new year boss! may you get lots of luck and bananas", "lanterns are up! happy lunar new year", "lucky red envelope day! happy new year"),
          before=2, after=7),
    Event("setsubun", "Setsubun", "👹", (2, 2), (2, 3),
          "It is Setsubun in Japan, when people throw beans to chase bad luck away.",
          ("chased the bad luck out of this one", "tastes like lucky beans"),
          ("setsubun day! throw beans at the bad luck boss",)),
    Event("valentines", "Valentine's Day", "💝", (2, 7), (2, 14),
          "It is Valentine's season. A sweet, friendly touch fits, nothing romantic about the user.",
          ("this one is full of banana love", "tastes extra sweet like valentine chocolate", "heart shaped feelings in this one"),
          ("happy valentines day boss! me give you the best banana", "its the love season! bananas for everyone", "valentines day! me made you a card but it is a banana")),
    Event("white_day", "White Day", "🍬", (3, 13), (3, 14),
          "It is White Day in Japan, the day for returning Valentine's gifts with sweets.",
          ("white day sweet banana",), ()),
    Event("st_patrick", "St. Patrick's Day", "☘️", (3, 14), (3, 17),
          "It is St. Patrick's Day. Green things and lucky clovers fit.",
          ("this one lucky like a clover", "green and lucky today", "tastes like a lucky clover"),
          ("happy st patricks day! me wearing green today", "lucky clover day boss! happy st patricks day")),
    Event("hanami", "Cherry Blossom Season", "🌸", (3, 25), (4, 10),
          "It is cherry blossom season (hanami) in Japan. Pink petals and picnics fit.",
          ("tastes better under the cherry blossoms", "a pink petal fell on this one", "picnic under the blossoms banana"),
          ("the cherry blossoms are out! boss we should have a picnic",)),
    Event("april_fools", "April Fools' Day", "🃏", (4, 1), (4, 1),
          "It is April Fools' Day. Light, harmless silliness fits, but never fake a real fact about uploads, assets or moderation.",
          ("this banana is totally real or is it", "april fools this one was a tricky banana"),
          ("april fools day! me did not do anything silly maybe",)),
    Event("easter", "Easter", "🐣", "easter", None,
          "It is around Easter. Spring, eggs and little chicks fit.",
          ("hid this banana in the grass for you", "tastes like a spring morning", "found this one like an easter egg"),
          ("happy easter boss! me hunting for eggs and bananas",), before=3, after=1),
    Event("golden_week", "Golden Week", "🎏", (4, 29), (5, 5),
          "It is Golden Week in Japan, a run of holidays with carp streamers.",
          ("golden week banana for a holiday", "a carp streamer is flying over this one"),
          ("golden week! no rest for the little bear but holiday is fun",)),
    Event("eid_al_adha", "Eid al-Adha", "🌙", "eid_adha", None,
          "It is Eid al-Adha. Be warm and respectful, a simple Eid greeting fits.",
          (), ("eid mubarak boss! wishing you a happy eid",), before=1, after=2),
    Event("eid_al_fitr", "Eid al-Fitr", "🌙", "eid_fitr", None,
          "It is Eid al-Fitr. Be warm and respectful, a simple Eid greeting fits.",
          (), ("eid mubarak boss! wishing you a happy eid",), before=1, after=2),
    Event("tanabata", "Tanabata", "🎋", (7, 6), (7, 7),
          "It is Tanabata in Japan, when people hang wishes on bamboo.",
          ("this banana is a wish come true", "wished on a star for this one"),
          ("tanabata! me hung a wish on the bamboo and it says more bananas",)),
    Event("obon", "Obon", "🏮", (8, 13), (8, 16),
          "It is Obon in Japan, lanterns and summer festivals.",
          ("summer festival banana", "lantern light on this one"),
          ()),
    Event("halloween", "Halloween", "🎃", (10, 20), (10, 31),
          "It is Halloween season. Spooky-cute pumpkins, ghosts and candy fit, keep it friendly.",
          ("spooky banana boo", "tastes better with a little halloween spook", "this one came out of a haunted tree", "a tiny ghost was hiding in this one"),
          ("boo! happy halloween boss", "halloween time! me dressed up as a banana wait i always am", "spooky season! me am not scared at all maybe a little")),
    Event("diwali", "Diwali", "🪔", "diwali", None,
          "It is Diwali, the festival of lights. Be warm and respectful.",
          ("lamp light makes it glow", "tastes sweet like a diwali treat"),
          ("happy diwali boss! may your lights shine bright",), before=2, after=3),
    Event("day_of_dead", "Day of the Dead", "💀", (11, 1), (11, 2),
          "It is Dia de Muertos. Be warm and respectful, marigolds and remembering loved ones.",
          ("marigold petals on this one",), ()),
    Event("shichi_go_san", "Shichi-Go-San", "👘", (11, 12), (11, 15),
          "It is Shichi-Go-San in Japan, when children are celebrated in festive clothes.",
          (), ()),
    Event("thanksgiving", "Thanksgiving", "🦃", "thanksgiving", None,
          "It is around US Thanksgiving. Gratitude and feasts fit.",
          ("me am thankful for this banana", "tastes like a thanksgiving feast"),
          ("happy thanksgiving boss! me am thankful for you and bananas",), before=3, after=0),
    Event("hanukkah", "Hanukkah", "🕎", "hanukkah", None,
          "It is Hanukkah, the festival of lights. Be warm and respectful.",
          ("candle light makes it glow",), ("happy hanukkah boss! wishing you warm lights",), nights=8),
    Event("christmas", "Christmas", "🎄", (12, 1), (12, 26),
          "It is the Christmas season. Snow, lights, cocoa and cozy presents fit, a little festive touch is welcome.",
          ("bananas taste better with christmas breeze", "this one is wrapped in christmas cheer", "frosty banana with a snowflake on top",
           "tastes like cocoa and cozy lights", "santa left this one under the tree"),
          ("its christmas season boss! me put lights on the banana tree", "ho ho ho! me love christmas time", "snow is coming! me made a tiny scarf for the banana")),
    Event("christmas_day", "Christmas Day", "🎁", (12, 24), (12, 25),
          "It is Christmas Eve or Christmas Day. Merry Christmas wishes fit.",
          ("merry christmas banana", "a christmas morning banana"),
          ("merry christmas boss! me got you a banana and wrapped it myself",)),
    # plain seasons (northern hemisphere), only flavour
    Event("winter", "Winter", "❄️", (12, 1), (2, 28), "It is winter. Cold air and cozy blankets fit.",
          ("cold crisp banana for winter",), (), background=True),
    Event("spring", "Spring", "🌱", (3, 1), (5, 31), "It is spring. Fresh green and flowers fit.",
          ("fresh spring banana",), (), background=True),
    Event("summer", "Summer", "☀️", (6, 1), (8, 31), "It is summer. Sun, sea breeze and ice cream fit.",
          ("sunny summer banana", "tastes like a sea breeze"), (), background=True),
    Event("autumn", "Autumn", "🍂", (9, 1), (11, 30), "It is autumn. Falling leaves and cozy sweaters fit.",
          ("crunchy leaf autumn banana",), (), background=True),
]
_BY_KEY = {e.key: e for e in EVENTS}


def _window(ev: Event, year: int) -> tuple[date, date] | None:
    """Start and end date of the event in the given year, or None when we have no date for it."""
    s = ev.start
    try:
        if s == "lny":
            d = LUNAR_NEW_YEAR.get(year)
        elif s == "eid_fitr":
            d = EID_FITR.get(year)
        elif s == "eid_adha":
            d = EID_ADHA.get(year)
        elif s == "diwali":
            d = DIWALI.get(year)
        elif s == "hanukkah":
            d = HANUKKAH.get(year)
        elif s == "easter":
            d = easter(year)
        elif s == "thanksgiving":
            d = thanksgiving(year)
        else:
            d = None
        if isinstance(s, str):
            if d is None:
                return None
            if ev.nights:
                return d, d + timedelta(days=ev.nights)
            return d - timedelta(days=ev.before), d + timedelta(days=ev.after)
        sm, sd = s
        em, ed = ev.end or s
        start = date(year, sm, sd)
        end = date(year, em, ed)
        if end < start:  # runs over New Year
            end = date(year + 1, em, ed)
        return start, end
    except ValueError:
        return None


def _span(ev: Event, today: date) -> tuple[int, date] | None:
    """If the event is on today, return (length in days, start date), else None. Checks last year's window too."""
    for year in (today.year - 1, today.year):
        w = _window(ev, year)
        if w and w[0] <= today <= w[1]:
            return (w[1] - w[0]).days + 1, w[0]
    return None


def active(today: date) -> list[Event]:
    """Active events, most specific (shortest) first. Plain seasons come last."""
    found = []
    for ev in EVENTS:
        sp = _span(ev, today)
        if sp:
            found.append((ev.background, sp[0], ev))
    found.sort(key=lambda t: (t[0], t[1]))
    return [e for _, _, e in found]


def current(today: date) -> Event | None:
    """The single best event to talk about: a real event if one is on, else the plain season."""
    ev = active(today)
    return ev[0] if ev else None


def festive(today: date) -> Event | None:
    """A real (non-background) event, used for banana bonuses and greetings."""
    for ev in active(today):
        if not ev.background:
            return ev
    return None


def ai_note(today: date) -> str:
    """A line for the AI's prompt, or an empty string when there is nothing to say."""
    evs = active(today)
    if not evs:
        return ""
    real = [e for e in evs if not e.background]
    main = real[0] if real else evs[0]
    extra = [e.name for e in real[1:3]]
    text = f"{main.name}. {main.note}"
    if real and extra:
        text += " Also going on: " + ", ".join(extra) + "."
    if real and main.key == "lunar_new_year":
        animal = ZODIAC.get(today.year)
        if animal:
            text += f" It is the year of the {animal}."
    return (text + " Mention it only now and then and only when it fits, in your own words, never forced, and never as a description of what you are doing or where you are standing.")


def banana_line(today: date, rng: random.Random | None = None) -> tuple[Event, str] | None:
    """A seasonal banana flavour line (and its event) for harvests, or None."""
    rng = rng or random
    ev = current(today)
    if not ev:
        return None
    pool = ev.banana
    if not pool:  # fall back to another active event that has lines
        for other in active(today):
            if other.banana:
                ev, pool = other, other.banana
                break
    if not pool:
        return None
    return ev, rng.choice(pool)


def greeting(ev: Event, today: date, rng: random.Random | None = None) -> str | None:
    rng = rng or random
    if not ev.greet:
        return None
    line = rng.choice(ev.greet)
    if ev.key == "lunar_new_year":
        animal = ZODIAC.get(today.year)
        if animal:
            line += f" and welcome to the year of the {animal}"
    return line


def greeting_key(ev: Event, today: date) -> str:
    """One id per event per occurrence, so each is greeted once. Events that cross New Year use the year they began."""
    for year in (today.year - 1, today.year):
        w = _window(ev, year)
        if w and w[0] <= today <= w[1]:
            return f"{w[0].year}:{ev.key}"
    return f"{today.year}:{ev.key}"
