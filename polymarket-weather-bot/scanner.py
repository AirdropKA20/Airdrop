"""Polymarket weather-market scanner: events, buckets, settlement rules, executable prices, liquidity."""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from net import get_json
from weather import CITIES

GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
_BUCKET = re.compile(r"(-?\d+)\s*(?:-\s*(-?\d+))?\s*°?\s*F?\s*(or below|or lower|or higher|or above)?", re.I)


def event_slug(city: str, d: date) -> str:
    return f"highest-temperature-in-{city}-on-{d.strftime('%B').lower()}-{d.day}-{d.year}"


def gamma_event(city: str, d: date) -> dict | None:
    evs = get_json(f"{GAMMA}/events?slug={event_slug(city, d)}")
    return evs[0] if evs else None


def parse_bucket(label: str):
    """'60-61°F' -> (60, 61); '55°F or below' -> (None, 55); '72°F or higher' -> (72, None)."""
    if "°c" in label.lower():
        return None
    m = _BUCKET.search(label)
    if not m:
        return None
    a = int(m.group(1))
    tail = (m.group(3) or "").lower()
    if "below" in tail or "lower" in tail:
        return (None, a)
    if "higher" in tail or "above" in tail:
        return (a, None)
    return (a, int(m.group(2)) if m.group(2) else a)


def bucket_of(m: dict):
    return parse_bucket(m.get("groupItemTitle") or "")


# Phrases of the settlement rules the model was validated on. If Polymarket rewrites the
# rules and any phrase disappears, the bot skips the event and alerts ("settlement unclear").
METAR_RULES = ("routine (metar) observation", "begins with speci", "tenths of a degree celsius",
               "whole degrees fahrenheit", "rounded to the nearest whole degree", "station's local time",
               "aviationweather.gov")


def settlement_ok(ev: dict, station: str) -> tuple[bool, str]:
    """Trade only when the rules are the known ones and name our station."""
    desc = (ev.get("description") or "").lower()
    if f"({station.lower()})" not in desc and station.lower() not in desc:
        return False, f"rules do not name {station}"
    if "highest temperature" not in desc:
        return False, "not a daily-high market"
    missing = [p for p in METAR_RULES if p not in desc]
    if not missing:
        return True, "metar"
    if "wunderground" in desc and "fahrenheit" in desc and "aviationweather" not in desc:
        return True, "wunderground"  # older rule set (Feb-Nov 2026 backtest period)
    return False, "unrecognised settlement rules (missing: " + ", ".join(missing) + ")"


@dataclass
class Book:
    bid: float | None
    ask: float | None
    ask_size: float          # shares available at the best ask
    min_size: float
    tick: float

    @property
    def spread(self) -> float | None:
        return None if self.bid is None or self.ask is None else self.ask - self.bid


def book(token: str) -> Book:
    b = get_json(f"{CLOB}/book?token_id={token}") or {}
    bids = [(float(x["price"]), float(x["size"])) for x in b.get("bids", []) if float(x["size"]) > 0]
    asks = [(float(x["price"]), float(x["size"])) for x in b.get("asks", []) if float(x["size"]) > 0]
    ask = min(asks)[0] if asks else None
    return Book(bid=max(bids)[0] if bids else None, ask=ask,
                ask_size=sum(s for p, s in asks if p == ask) if asks else 0.0,
                min_size=float(b.get("min_order_size") or 5), tick=float(b.get("tick_size") or 0.01))


def price_moves(token: str, hours: float = 6) -> int:
    now = int(time.time())
    h = get_json(f"{CLOB}/prices-history?market={token}&startTs={now - int(hours * 3600)}&endTs={now}&fidelity=10") or {}
    ps = [x["p"] for x in h.get("history", [])]
    return sum(1 for a, b in zip(ps, ps[1:]) if a != b)


@dataclass
class Bucket:
    label: str
    lo: int | None
    hi: int | None
    yes_token: str
    no_token: str
    closed: bool
    yes_bid: float | None = None     # from the event payload; confirmed with the real book later
    yes_ask: float | None = None

    def approx_ask(self, side: str) -> float | None:
        if side == "yes":
            return self.yes_ask
        return None if self.yes_bid is None else round(1 - self.yes_bid, 4)


@dataclass
class Event:
    city: str
    day: date
    slug: str
    station: str
    lead_h: float                       # hours until the target local day ends
    buckets: list[Bucket] = field(default_factory=list)
    settlement: tuple[bool, str] = (True, "")


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def open_events(max_days_ahead: int = 2) -> list[Event]:
    """All open daily-high events for our cities from today to today + max_days_ahead."""
    out = []
    now = datetime.now(timezone.utc)
    for city, (st, tz, _, _) in CITIES.items():
        today = now.astimezone(ZoneInfo(tz)).date()
        for k in range(max_days_ahead + 1):
            d = today + timedelta(days=k)
            ev = gamma_event(city, d)
            if not ev or ev.get("closed"):
                continue
            end = datetime(d.year, d.month, d.day, tzinfo=ZoneInfo(tz)) + timedelta(days=1)
            e = Event(city, d, ev["slug"], st, (end - now).total_seconds() / 3600,
                      settlement=settlement_ok(ev, st))
            for m in ev.get("markets", []):
                iv = bucket_of(m)
                toks = json.loads(m.get("clobTokenIds") or "[]")
                if iv and len(toks) == 2:
                    e.buckets.append(Bucket(m.get("groupItemTitle"), iv[0], iv[1], toks[0], toks[1],
                                            bool(m.get("closed")) or not m.get("acceptingOrders", True),
                                            _f(m.get("bestBid")), _f(m.get("bestAsk"))))
            out.append(e)
    return out


def market_result(slug: str, token: str) -> bool | None:
    """True/False if the outcome owning `token` won/lost, None while unresolved."""
    evs = get_json(f"{GAMMA}/events?slug={slug}")
    for m in (evs[0]["markets"] if evs else []):
        toks = json.loads(m.get("clobTokenIds") or "[]")
        if token in toks and m.get("closed"):
            prices = json.loads(m.get("outcomePrices") or "[]")
            if len(prices) == 2:
                return float(prices[toks.index(token)]) > 0.5
    return None
