"""Shared config and helpers for the Polymarket weather bot."""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data" / "pm_weather"
GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
NBM_S3 = "https://noaa-nbm-grib2-pds.s3.amazonaws.com"

# Polymarket "Highest temperature in <city>" events (US, whole-degree F, 2F buckets).
# slug -> (resolution station, IANA tz). Verified from event descriptions 2026-12-06.
CITIES: dict[str, tuple[str, str]] = {
    "nyc": ("KLGA", "America/New_York"),
    "chicago": ("KORD", "America/Chicago"),
    "miami": ("KMIA", "America/New_York"),
    "atlanta": ("KATL", "America/New_York"),
    "dallas": ("KDAL", "America/Chicago"),
    "seattle": ("KSEA", "America/Los_Angeles"),
    "los-angeles": ("KLAX", "America/Los_Angeles"),
    "denver": ("KDEN", "America/Denver"),
    "austin": ("KAUS", "America/Chicago"),
    "houston": ("KHOU", "America/Chicago"),
    "san-francisco": ("KSFO", "America/Los_Angeles"),
}

# Polymarket fee schedule on these markets (2026-12): takerOnly, rate 0.01, exponent 1.
# fee = shares * rate * (p * (1 - p)) ** exponent
FEE_RATE = 0.01
FEE_EXP = 1.0


def taker_fee(shares: float, price: float, rate: float = FEE_RATE, exp: float = FEE_EXP) -> float:
    return shares * rate * (price * (1 - price)) ** exp


def event_slug(city: str, d: date) -> str:
    return f"highest-temperature-in-{city}-on-{d.strftime('%B').lower()}-{d.day}-{d.year}"


def get_json(url: str, tries: int = 6, timeout: int = 60):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "pm-weather-research"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (400, 404):
                return None
            time.sleep(min(2 ** i, 20))
        except Exception:
            time.sleep(min(2 ** i, 20))
    return None


_BUCKET = re.compile(r"(-?\d+)\s*(?:-\s*(-?\d+))?\s*°?\s*F?\s*(or below|or lower|or higher|or above)?", re.I)


def parse_bucket(label: str) -> tuple[int | None, int | None] | None:
    """'60-61°F' -> (60, 61); '55°F or below' -> (None, 55); '72°F or higher' -> (72, None)."""
    m = _BUCKET.search(label)
    if not m:
        return None
    a = int(m.group(1))
    b = int(m.group(2)) if m.group(2) else None
    tail = (m.group(3) or "").lower()
    if "below" in tail or "lower" in tail:
        return (None, a)
    if "higher" in tail or "above" in tail:
        return (a, None)
    return (a, b if b is not None else a)
