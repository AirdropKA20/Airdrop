"""Weather intelligence.

* NBM (NOAA National Blend of Models) station guidance: TXN = daytime max at the
  settlement station, XND = its spread. A calibrated blend of ~30 models
  (GFS, ECMWF, ICON, HRRR, NAM, CMC + ensembles). This is the probability source:
  it is what the backtest validated.
* Open-Meteo ECMWF / GFS / ICON daily max at the same station: second opinion.
  If they disagree with NBM by more than DISAGREE_F, the bot skips.
* NWS official observations: highest temperature so far today (a hard floor).
* Station bias: mean(Polymarket result - NBM) over recent settled days.
"""
from __future__ import annotations

import json
import math
import re
from fractions import Fraction
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from config import DATA
from net import get_json, stream_lines

# Polymarket event slug -> settlement station (Weather Underground history page), tz, lat, lon
CITIES: dict[str, tuple[str, str, float, float]] = {
    "nyc": ("KLGA", "America/New_York", 40.7769, -73.8740),
    "chicago": ("KORD", "America/Chicago", 41.9786, -87.9048),
    "miami": ("KMIA", "America/New_York", 25.7906, -80.3164),
    "atlanta": ("KATL", "America/New_York", 33.6407, -84.4277),
    "dallas": ("KDAL", "America/Chicago", 32.8471, -96.8518),
    "seattle": ("KSEA", "America/Los_Angeles", 47.4502, -122.3088),
    "los-angeles": ("KLAX", "America/Los_Angeles", 33.9382, -118.3866),
    "denver": ("KDEN", "America/Denver", 39.8467, -104.6562),
    "austin": ("KAUS", "America/Chicago", 30.1945, -97.6699),
    "houston": ("KHOU", "America/Chicago", 29.6454, -95.2789),
    "san-francisco": ("KSFO", "America/Los_Angeles", 37.6190, -122.3749),
}
NBM_S3 = "https://noaa-nbm-grib2-pds.s3.amazonaws.com"
NBM_CYCLES = (1, 7, 13, 19)
NBM_DIR = DATA / "nbm"


# ------------------------------------------------------------------ NBM
def parse_nbe(lines, stations: set[str], init: datetime) -> dict:
    """NBE text bulletin -> {station: [[local_date, txn, xnd, fhr], ...]}.
    The max valid at 00Z belongs to the previous local (US) day."""
    out, cur, rows = {}, None, {}

    def flush():
        if cur and {"FHR", "TXN", "XND"} <= rows.keys():
            res = []
            for i, h in enumerate(rows["FHR"]):
                if i >= len(rows["TXN"]) or i >= len(rows["XND"]) or not h.isdigit():
                    continue
                valid = init + timedelta(hours=int(h))
                if valid.hour != 0:
                    continue
                try:
                    res.append([(valid - timedelta(days=1)).date().isoformat(),
                                int(rows["TXN"][i]), int(rows["XND"][i]), int(h)])
                except ValueError:
                    pass
            out[cur] = res

    for raw in lines:
        if "NBE GUIDANCE" in raw:
            flush()
            sid = raw.split()[0]
            cur, rows = (sid if sid in stations else None), {}
            continue
        if cur is None:
            continue
        tok = raw.replace("|", " ").split()
        if tok and tok[0] in ("FHR", "TXN", "XND"):
            rows[tok[0]] = tok[1:]
    flush()
    return out


_nbm_mem: dict[datetime, dict] = {}


def nbm_run(init: datetime) -> dict | None:
    if init in _nbm_mem:
        return _nbm_mem[init]
    p = NBM_DIR / f"{init:%Y%m%d%H}.json"
    if p.exists():
        res = json.loads(p.read_text())
    else:
        url = f"{NBM_S3}/blend.{init:%Y%m%d}/{init:%H}/text/blend_nbetx.t{init:%H}z"
        try:
            res = parse_nbe(stream_lines(url), {c[0] for c in CITIES.values()}, init)
        except Exception:
            return None
        if not res:
            return None
        NBM_DIR.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(res))
        _prune_nbm()
    _nbm_mem[init] = res
    return res


def _prune_nbm(keep_days: int = 40):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=keep_days)).strftime("%Y%m%d%H")
    for f in NBM_DIR.glob("*.json"):
        if f.stem < cutoff:
            f.unlink(missing_ok=True)


def latest_nbm(now: datetime | None = None) -> tuple[datetime, dict] | None:
    now = now or datetime.now(timezone.utc)
    t = now.replace(minute=0, second=0, microsecond=0)
    for _ in range(36):
        if t.hour in NBM_CYCLES and now - t >= timedelta(minutes=80):
            r = nbm_run(t)
            if r:
                return t, r
        t -= timedelta(hours=1)
    return None


def nbm_for(run: dict, station: str, day: date) -> tuple[int, int] | None:
    for d, txn, xnd, _ in run.get(station, []):
        if d == day.isoformat():
            return txn, xnd
    return None


# ------------------------------------------------------------------ second opinion
OM_MODELS = ("ecmwf_ifs025", "gfs_seamless", "icon_seamless")
_om_cache: dict[tuple, dict] = {}


def open_meteo_highs(city: str) -> dict[str, dict[str, float]] | None:
    """{model: {date: daily max F}} from Open-Meteo (cached 1h). None if unreachable."""
    st, tz, lat, lon = CITIES[city]
    key = (city, datetime.now(timezone.utc).strftime("%Y%m%d%H"))
    if key in _om_cache:
        return _om_cache[key]
    url = (f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}"
           f"&daily=temperature_2m_max&temperature_unit=fahrenheit&timezone={tz}"
           f"&forecast_days=4&models={','.join(OM_MODELS)}")
    d = get_json(url, tries=2)
    if not d or "daily" not in d:
        return None
    daily = d["daily"]
    out: dict[str, dict[str, float]] = {}
    for m in OM_MODELS:
        vals = daily.get(f"temperature_2m_max_{m}")
        if vals:
            out[m] = {t: v for t, v in zip(daily["time"], vals) if v is not None}
    _om_cache[key] = out
    return out


def model_check(city: str, day: date, nbm_txn: float, max_diff: float):
    """Returns (ok, detail). ok=None when no second opinion is available."""
    om = open_meteo_highs(city)
    if not om:
        return None, "open-meteo unavailable"
    vals = {m: v[day.isoformat()] for m, v in om.items() if day.isoformat() in v}
    if len(vals) < 2:
        return None, "open-meteo: <2 models"
    mean = sum(vals.values()) / len(vals)
    spread = max(vals.values()) - min(vals.values())
    detail = f"NBM {nbm_txn:.0f}F vs models " + " ".join(f"{m.split('_')[0]} {v:.0f}" for m, v in vals.items())
    ok = abs(mean - nbm_txn) <= max_diff and spread <= 2 * max_diff
    return ok, detail


# ------------------------------------------------------------------ observations
_T_GROUP = re.compile(r"\bT([01])(\d{3})[01]\d{3}\b")
_BODY_T = re.compile(r"\s(M?\d{2})/(M?\d{2})?(?=\s)")
_STAMP = re.compile(r"\b(\d{2})(\d{2})(\d{2})Z\b")


def c_tenths_to_f(tenths: int) -> int:
    """Polymarket rule: F = C*9/5+32, rounded to nearest whole degree, exact halves up."""
    f = Fraction(tenths, 10) * Fraction(9, 5) + 32
    return math.floor(f + Fraction(1, 2))


def parse_metar(line: str, now: datetime):
    """-> (utc_time, temp_f, routine) or None. Implements the market's reading rules:
    SPECI lines don't count; T-group (tenths C) first, else body temperature (whole C)."""
    line = " " + line.strip() + " "
    if not line.strip():
        return None
    routine = not line.strip().upper().startswith("SPECI")
    m = _STAMP.search(line)
    if not m:
        return None
    day, hh, mm = int(m.group(1)), int(m.group(2)), int(m.group(3))
    ts = now.replace(day=1, hour=hh, minute=mm, second=0, microsecond=0)
    if day > now.day + 1:  # report from the previous month
        ts = (ts - timedelta(days=1)).replace(day=1)
    try:
        ts = ts.replace(day=day)
    except ValueError:
        return None
    body, _, rmk = line.partition(" RMK ")
    t = _T_GROUP.search(" " + rmk + " ")
    if t:
        tenths = int(t.group(2)) * (-1 if t.group(1) == "1" else 1)
    else:
        b = _BODY_T.search(body + " ")
        if not b:
            return ts, None, routine
        v = b.group(1)
        tenths = (-int(v[1:]) if v.startswith("M") else int(v)) * 10
    return ts, c_tenths_to_f(tenths), routine


def observed_high_today(city: str) -> float | None:
    """Highest settlement-rule temperature (F) observed so far today (routine METARs, local day).
    Falls back to NWS observations if aviationweather.gov is unreachable."""
    st, tz, _, _ = CITIES[city]
    now = datetime.now(timezone.utc)
    local_day = now.astimezone(ZoneInfo(tz)).date()
    try:
        lines = list(stream_lines(f"https://aviationweather.gov/api/data/metar?ids={st}&format=raw&hours=30",
                                  timeout=30))
        vals = []
        for ln in lines:
            r = parse_metar(ln, now)
            if r and r[1] is not None and r[2] and r[0].astimezone(ZoneInfo(tz)).date() == local_day:
                vals.append(r[1])
        if lines:
            return float(max(vals)) if vals else None
    except Exception:
        pass
    start = datetime.now(ZoneInfo(tz)).replace(hour=0, minute=0, second=0, microsecond=0)
    d = get_json(f"https://api.weather.gov/stations/{st}/observations?start="
                 f"{start.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}", tries=2)
    temps = [f["properties"]["temperature"]["value"] for f in (d or {}).get("features", [])
             if f["properties"].get("temperature", {}).get("value") is not None]
    return float(c_tenths_to_f(round(max(temps) * 10))) - 1 if temps else None  # -1: NWS rounds, be safe


# ------------------------------------------------------------------ station bias
def station_bias(city: str, days: int, gamma_event) -> float:
    """Shrunk mean of (Polymarket winning bucket mid - NBM 19Z D-1 forecast) over recent days."""
    if days <= 0:
        return 0.0
    st = CITIES[city][0]
    cache_f = DATA / "bias_cache.json"
    cache = json.loads(cache_f.read_text()) if cache_f.exists() else {}
    today = datetime.now(ZoneInfo(CITIES[city][1])).date()
    res = []
    for k in range(2, days + 1):
        d = today - timedelta(days=k)
        key = f"{city}:{d.isoformat()}"
        if key not in cache:
            cache[key] = None
            ev = gamma_event(city, d)
            run = nbm_run(datetime(d.year, d.month, d.day, tzinfo=timezone.utc) - timedelta(hours=5))
            f = nbm_for(run, st, d) if run else None
            if ev and ev.get("closed") and f:
                from scanner import bucket_of
                for m in ev["markets"]:
                    pr = json.loads(m.get("outcomePrices") or "[]")
                    iv = bucket_of(m)
                    if pr and float(pr[0]) > 0.5 and iv and None not in iv:
                        cache[key] = max(-10.0, min(10.0, (iv[0] + iv[1]) / 2 - f[0]))
        if cache[key] is not None:
            res.append(cache[key])
    cache_f.write_text(json.dumps(cache))
    return sum(res) / (len(res) + 10.0) if res else 0.0
