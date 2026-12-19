"""Same-day ("intraday") model using live METAR observations.

On the settlement day the final high can't be below the highest reading so
far (and the final low can't be above the lowest so far). The rest of the day
is forecast by the hourly model blend, shifted by how wrong the models are
right now versus the latest observation.

Used by live.py (only today's markets are traded). Also:
    python intraday.py scan        # show today's picks, no trading
    python intraday.py collect     # backtest data, ~15 days (METAR archive limit)
    python intraday.py run
"""
from __future__ import annotations

import json
import math
import os
import re
import statistics
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time as dtime, timedelta, timezone

import weather_no as w

METAR = "https://aviationweather.gov/api/data/metar"
HOURLY = "https://historical-forecast-api.open-meteo.com/v1/forecast"
CACHE = os.path.join(w.HOME, "intraday.json")
CHECKPOINTS = (9, 12, 15, 18)
OBS_SD_F = 0.5        # true extreme can be a bit beyond the hourly readings
DELTA_DECAY_H = 8.0   # how fast the current model error fades (hours)


# ---------------------------------------------------------------- data
T_GROUP = re.compile(r"\bT([01])(\d{3})[01]\d{3}\b")


def metar_temp_c(rec):
    m = T_GROUP.search(rec.get("rawOb") or "")
    if m:
        v = int(m.group(2)) / 10
        return -v if m.group(1) == "1" else v
    return rec.get("temp")


def fetch_metars(stations, hours=None, date_utc=None):
    """{station: [(epoch, temp_c)]} sorted. Routine METARs only (no SPECI).
    The API returns at most 400 reports per request, so each station is
    fetched on its own, in chunks of 6 days."""
    out = defaultdict(list)
    sts = [s for s in stations if s != "HKO"]
    hours = hours or 3
    now = datetime.now(timezone.utc)
    jobs = []
    for st in sts:
        left, end = hours, now
        while left > 0:
            h = min(left, 144)
            jobs.append((st, h, end))
            left -= h
            end -= timedelta(hours=h)

    def get(job):
        st, h, end = job
        params = {"ids": st, "format": "json", "hours": h}
        if end < now - timedelta(minutes=5):
            params["date"] = end.strftime("%Y-%m-%dT%H:%M:%SZ")
        return st, w.get_json(METAR, params) or []

    with ThreadPoolExecutor(8) as ex:
        for st, d in ex.map(get, jobs):
            for r in d:
                if (r.get("metarType") or "METAR") != "METAR":
                    continue
                t = metar_temp_c(r)
                if t is not None and r.get("obsTime"):
                    out[r["icaoId"]].append((int(r["obsTime"]), float(t)))
    return {k: sorted(set(v)) for k, v in out.items()}


def hourly_blend(lat, lon, start, end, unit):
    """{epoch_hour: mean of models} (UTC)."""
    params = {"latitude": lat, "longitude": lon, "hourly": "temperature_2m", "timezone": "GMT",
              "start_date": start.isoformat(), "end_date": end.isoformat(), "models": ",".join(w.MODELS),
              "temperature_unit": "fahrenheit" if unit == "F" else "celsius"}
    out = {}
    for base in (HOURLY, w.FORECAST):
        d = w.get_json(base, params)
        if not d or "hourly" not in d:
            continue
        times = d["hourly"]["time"]
        for i, t in enumerate(times):
            ep = int(datetime.fromisoformat(t).replace(tzinfo=timezone.utc).timestamp())
            vals = [d["hourly"][k][i] for k in d["hourly"] if k.startswith("temperature_2m")
                    and d["hourly"][k][i] is not None]
            if vals and ep not in out:
                out[ep] = statistics.mean(vals)
        if out and max(out) >= int(datetime.combine(end, dtime(23), tzinfo=timezone.utc).timestamp()) - 3600:
            break
    return out


# ---------------------------------------------------------------- model
def to_unit(c, unit):
    return c * 1.8 + 32 if unit == "F" else c


def phi(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def p_final(observed, rem_mu, rem_sd, lo, hi, low_market):
    """P(final whole-degree extreme in [lo, hi]); final = max(observed, rest)
    for highs (min for lows). Integrates over the observed value's small
    upward (downward for lows) uncertainty and the rest-of-day forecast."""
    if low_market:  # mirror: min(a, b) = -max(-a, -b)
        observed = -observed
        rem_mu = None if rem_mu is None else -rem_mu
        lo, hi = (None if hi is None else -hi), (None if lo is None else -lo)
    # discretise final = max(O, R), O ~ observed + |N(0, OBS_SD)|, R ~ N(rem_mu, rem_sd)
    def cdf_final(x):  # P(final <= x)
        # P(O <= x) * P(R <= x)
        po = 0.0 if x < observed else (2 * phi((x - observed) / max(OBS_SD, 1e-6)) - 1)
        pr = 1.0 if rem_mu is None else phi((x - rem_mu) / rem_sd)
        return po * pr
    up = 1.0 if hi is None else cdf_final(hi + 0.5)
    dn = 0.0 if lo is None else cdf_final(lo - 0.5)
    return max(0.0, min(1.0, up - dn))


OBS_SD = 0.5  # overwritten per unit in model_at


def model_at(now_ep, day_start_ep, day_end_ep, obs, hourly, unit, low_market):
    """Returns (observed extreme so far, rest-of-day mu, sd, hours left) or None."""
    global OBS_SD
    seen = [t for e, t in obs if day_start_ep <= e <= now_ep]
    if not seen:
        return None
    seen_u = [to_unit(t, unit) for t in seen]
    observed = min(seen_u) if low_market else max(seen_u)
    last_e, last_t = [(e, t) for e, t in obs if e <= now_ep][-1]
    hour = last_e - last_e % 3600
    fc_now = hourly.get(hour)
    delta = (to_unit(last_t, unit) - fc_now) if fc_now is not None else 0.0
    rest = []
    for h in range(hour + 3600, day_end_ep, 3600):
        if h in hourly:
            decay = math.exp(-(h - last_e) / 3600 / DELTA_DECAY_H)
            rest.append(hourly[h] + delta * decay)
    hours_left = (day_end_ep - now_ep) / 3600
    to_f = 1.8 if unit == "C" else 1.0
    OBS_SD = OBS_SD_F / to_f
    if not rest:
        return observed, None, 1.0, 0
    rem_mu = min(rest) if low_market else max(rest)
    rem_sd = max(1.0, 0.8 + 0.12 * hours_left) / to_f
    return observed, rem_mu, rem_sd, hours_left


# ---------------------------------------------------------------- live scan
# Same-day rules (backtest: 2 weeks, 77 city markets, prices + 5c, extra
# forecast error added: 84-98% wins). Only TODAY's markets are traded.
START_HOUR = 14       # local hour from which today's highs are traded (live.py: START_HOUR in .env).
                      # Round-by-round replay, Nov 24 - Dec 15: from 13:00 or 15:00 made less
LOW_START_HOUR = 10   # daily lows (LOW_START_HOUR in .env). Same replay: from 12:00 made less,
                      # 09:00 about the same; most of the profit comes from lows
END_HOUR = 23
CITIES = set()        # trade only these cities (empty = all); live.py: CITIES in .env, e.g. london,miami-low
SKIP_CITIES = set()   # never trade these (live.py: SKIP_CITIES in .env)
SKIP_LOWS = True      # never trade "lowest temperature" markets (-low): the daily low can still fall in the evening (live.py: SKIP_LOWS=no to allow)
# The cities where, over a year of airport reports (Dec 2025 - Nov 2026), the model's sure calls were wrong
# at most 1.5% of the time (and at most 2% in Dec-Feb). CITIES=stable in .env means these.
STABLE_CITIES = {
    "amsterdam", "ankara", "atlanta", "austin", "busan", "cape-town", "dallas", "denver", "guangzhou-low",
    "houston", "istanbul", "jeddah-low", "karachi", "karachi-low", "london", "london-low", "los-angeles",
    "lucknow", "manila", "mexico-city", "miami", "milan", "paris-low", "qingdao", "seattle-low", "seoul-low",
    "shanghai", "shenzhen", "singapore", "taipei-low", "tel-aviv", "tokyo-low"}
SD_MULT = 1.5         # widen the rest-of-day uncertainty (safety margin)
MAX_YES = 0.05        # model must be >= 95% sure (backtest: 99.9% of those won)
MIN_EDGE = 0.05       # model P(NO) - price - fee
MIN_NO = 0.70         # real NO ask between 70c and 90c: cheaper means the market strongly disagrees
MAX_NO = 0.90         # disagrees (Madrid 13C @42c lost); dearer leaves almost no profit
SEEN = os.path.join(w.HOME, "seen.jsonl")
MAX_OBS_AGE_MIN = 100  # skip a city if its latest airport report is older


def scan_today(verbose=True):
    """Picks (same format as weather_no.scan) for TODAY's markets only,
    using the airport reports so far plus the hourly forecast for the rest
    of the day."""
    cal = w.load_calibration()  # only for each city's time zone
    events = w.fetch_events(closed=False, days_back=1, days_ahead=1)
    todays = []
    for e in events:
        city, d, st = w.city_of(e["slug"]), w.event_date(e), w.station_of(e)
        c = cal.get(city)
        if not (city and d and st in w.STATIONS and st != "HKO" and c and c.get("tz")):
            continue
        if (CITIES and city not in CITIES) or city in SKIP_CITIES or (SKIP_LOWS and city.endswith("-low")):
            continue
        now_l = w.local_now(c["tz"])
        first = LOW_START_HOUR if city.endswith("-low") else START_HOUR
        if d == now_l.date() and first <= now_l.hour < END_HOUR:
            todays.append((e, city, d, st, c))
    if verbose:
        print(f"{len(todays)} markets are on their own day right now (local {START_HOUR}:00-{END_HOUR}:00).")
    if not todays:
        return []
    obs = fetch_metars(sorted({t[3] for t in todays}), hours=36)
    hourly_cache, picks, seen = {}, [], []
    now_ep = int(datetime.now(timezone.utc).timestamp())
    for e, city, d, st, c in todays:
        low = city.endswith("-low")
        unit = c["unit"]
        o = obs.get(st, [])
        if not o or (now_ep - o[-1][0]) / 60 > MAX_OBS_AGE_MIN:
            if verbose:
                print(f"  skip {city}: no recent airport report from {st}")
            continue
        key = (st, unit)
        if key not in hourly_cache:
            lat, lon = w.STATIONS[st]
            hourly_cache[key] = hourly_blend(lat, lon, d - timedelta(days=1), d + timedelta(days=1), unit)
        s, end = local_bounds(d, c["tz"])
        mod = model_at(now_ep, s, end, o, hourly_cache[key], unit, low)
        if not mod:
            continue
        observed, rem_mu, rem_sd, _ = mod
        rem_sd *= SD_MULT
        for m in e.get("markets") or []:
            b = w.parse_bucket(m.get("groupItemTitle") or m.get("question"))
            if not b or not m.get("acceptingOrders", True) or m.get("closed"):
                continue
            bid = m.get("bestBid")
            if bid is None:
                continue
            no_price = round(1 - float(bid), 4)
            p_yes = p_final(observed, rem_mu, rem_sd, b[0], b[1], low)
            fee = w.fee_per_share(no_price, m.get("feeSchedule"))
            edge = (1 - p_yes) - no_price - fee
            ya = m.get("bestAsk")
            if p_yes >= 0.85 and ya is not None:  # YES side, logged only (not traded)
                seen.append({"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "market_id": m["id"],
                             "city": city, "date": d.isoformat(), "bucket": m.get("groupItemTitle"), "side": "YES",
                             "p_no": round(p_yes, 4), "no_price": round(float(ya), 4)})
            if p_yes <= 0.15:  # shadow log: every confident call with its real price, scored by `review`
                seen.append({"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "market_id": m["id"],
                             "city": city, "date": d.isoformat(), "bucket": m.get("groupItemTitle"),
                             "p_no": round(1 - p_yes, 4), "no_price": no_price})
            if not (p_yes <= MAX_YES and edge >= MIN_EDGE and MIN_NO <= no_price <= MAX_NO):
                continue
            picks.append({"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "market_id": m["id"],
                          "city": city, "date": d.isoformat(), "bucket": m.get("groupItemTitle"), "unit": unit,
                          "forecast": round(observed, 1), "rest": None if rem_mu is None else round(rem_mu, 1),
                          "sigma": round(rem_sd, 2), "p_yes": round(p_yes, 4), "no_price": no_price,
                          "edge": round(edge, 4), "dist_f": None, "p_no": round(1 - p_yes, 4),
                          "no_token": w.no_token(m), "neg_risk": bool(m.get("negRisk")),
                          "tick": m.get("orderPriceMinTickSize"), "min_size": m.get("orderMinSize"),
                          "fee": m.get("feeSchedule"), "p_model": "intraday"})
    picks.sort(key=lambda r: r["edge"], reverse=True)
    if seen:
        os.makedirs(w.HOME, exist_ok=True)
        with open(SEEN, "a") as f:
            for r in seen:
                f.write(json.dumps(r) + "\n")
    if verbose:
        print(f"{len(picks)} picks.\n")
        for r in picks:
            rest = "-" if r["rest"] is None else f"{r['rest']:.1f}"
            print(f"BUY NO  {r['city'][:17]:17s} {r['date']} {r['bucket']:>14s} @ {r['no_price']:.2f}  "
                  f"{'low' if r['city'].endswith('-low') else 'high'} so far {r['forecast']:.1f}°{r['unit']}, "
                  f"rest of day {rest}  P(yes) {r['p_yes']:4.0%}  edge {r['edge']:+.1%}")
    return picks


# ---------------------------------------------------------------- limit-order (maker) scan
# The maker strategy runs every few minutes, so airport reports and forecasts
# are cached: forecasts are refreshed once an hour, reports with one small
# request per 20 airports (full 36-hour reload once an hour).
_OBS = {"full": 0.0, "obs": {}}
_FC = {}


def recent_metars(stations):
    sts = sorted(s for s in set(stations) if s != "HKO")
    now = time.time()
    missing = [s for s in sts if s not in _OBS["obs"]]
    if now - _OBS["full"] > 3600:
        _OBS["obs"].update(fetch_metars(sts, hours=36))
        _OBS["full"] = now
    else:
        if missing:
            _OBS["obs"].update(fetch_metars(missing, hours=36))
        for i in range(0, len(sts), 20):
            d = w.get_json(METAR, {"ids": ",".join(sts[i:i + 20]), "format": "json", "hours": 3}, tries=3) or []
            for r in d:
                if (r.get("metarType") or "METAR") != "METAR":
                    continue
                t = metar_temp_c(r)
                if t is not None and r.get("obsTime") and r.get("icaoId") in _OBS["obs"]:
                    _OBS["obs"][r["icaoId"]].append((int(r["obsTime"]), float(t)))
    cut = now - 40 * 3600
    for s in list(_OBS["obs"]):
        _OBS["obs"][s] = sorted({x for x in _OBS["obs"][s] if x[0] >= cut})
    return {s: _OBS["obs"].get(s, []) for s in sts}


def cached_hourly(st, unit, d):
    key = (st, unit, d.isoformat())
    hit = _FC.get(key)
    if hit and time.time() - hit[0] < 3600 and hit[1]:
        return hit[1]
    lat, lon = w.STATIONS[st]
    h = hourly_blend(lat, lon, d - timedelta(days=1), d + timedelta(days=1), unit)
    if h:
        _FC[key] = (time.time(), h)
    return h or (hit[1] if hit else {})


def bucket_models(verbose=True):
    """Every bucket of the markets that are on their own day right now, with
    the model's P(YES) and the market data needed to place a limit order."""
    cal = w.load_calibration()  # each city's time zone
    events = w.fetch_events(closed=False, days_back=1, days_ahead=1)
    todays = []
    for e in events:
        city, d, st = w.city_of(e["slug"]), w.event_date(e), w.station_of(e)
        c = cal.get(city)
        if not (city and d and st in w.STATIONS and st != "HKO" and c and c.get("tz")):
            continue
        if (CITIES and city not in CITIES) or city in SKIP_CITIES or (SKIP_LOWS and city.endswith("-low")):
            continue
        now_l = w.local_now(c["tz"])
        first = LOW_START_HOUR if city.endswith("-low") else START_HOUR
        if d == now_l.date() and first <= now_l.hour < END_HOUR:
            todays.append((e, city, d, st, c, now_l.hour))
    if verbose:
        unknown = sorted((CITIES | SKIP_CITIES) - set(cal)) if cal else []
        if unknown:
            print(f"  CITIES / SKIP_CITIES in .env: no such city (check the spelling): {', '.join(unknown)}")
        print(f"{len(todays)} markets are on their own day right now"
              f"{' (only cities listed in CITIES)' if CITIES else ''}"
              f"{', skipping the cities in SKIP_CITIES' if SKIP_CITIES else ''}{', skipping all lows markets (SKIP_LOWS)' if SKIP_LOWS else ''}.")
    if not todays:
        return []
    obs = recent_metars([t[3] for t in todays])
    now_ep = int(datetime.now(timezone.utc).timestamp())
    out = []
    for e, city, d, st, c, hour in todays:
        low = city.endswith("-low")
        unit = c["unit"]
        o = obs.get(st, [])
        if not o or (now_ep - o[-1][0]) / 60 > MAX_OBS_AGE_MIN:
            if verbose:
                print(f"  skip {city}: no recent airport report from {st}")
            continue
        hourly = cached_hourly(st, unit, d)
        if not hourly:
            if verbose:
                print(f"  skip {city}: no forecast")
            continue
        s, end = local_bounds(d, c["tz"])
        mod = model_at(now_ep, s, end, o, hourly, unit, low)
        if not mod:
            continue
        observed, rem_mu, rem_sd, left = mod
        rem_sd *= SD_MULT
        for m in e.get("markets") or []:
            b = w.parse_bucket(m.get("groupItemTitle") or m.get("question"))
            if not b or not m.get("acceptingOrders", True) or m.get("closed"):
                continue
            try:
                toks = json.loads(m.get("clobTokenIds") or "[]")
                outs = json.loads(m.get("outcomes") or '["Yes", "No"]')
                yes_tok, no_tok = toks[outs.index("Yes")], toks[outs.index("No")]
            except (ValueError, IndexError):
                continue
            p_yes = p_final(observed, rem_mu, rem_sd, b[0], b[1], low)
            out.append({"market_id": m["id"], "city": city, "date": d.isoformat(),
                        "bucket": m.get("groupItemTitle"), "unit": unit, "low": low, "hour": hour,
                        "observed": round(observed, 1), "rest": None if rem_mu is None else round(rem_mu, 1),
                        "p_yes": round(p_yes, 4), "yes_token": yes_tok, "no_token": no_tok,
                        "best_bid": m.get("bestBid"), "best_ask": m.get("bestAsk"),
                        "neg_risk": bool(m.get("negRisk")), "tick": m.get("orderPriceMinTickSize"),
                        "min_size": m.get("orderMinSize"), "fee": m.get("feeSchedule")})
    return out


# ---------------------------------------------------------------- review
def review():
    """Score everything the bot has seen (real prices, logged each round)
    against how the markets settled. Honest answer to: does the price band
    and confidence rule really win?"""
    if not os.path.exists(SEEN):
        print("Nothing logged yet: run live.py (or `intraday.py scan`) for a day first.")
        return
    first = {}
    for line in open(SEEN):
        r = json.loads(line)
        k = (r["market_id"], r.get("side", "NO"))
        if k not in first or r["p_no"] > first[k]["p_no"]:
            first[k] = r  # best-confidence sighting of each bucket and side
    res = {}
    for e in w.fetch_events(closed=True, days_back=6):
        for m in e.get("markets") or []:
            try:
                pr = [float(x) for x in json.loads(m.get("outcomePrices") or "[]")]
            except ValueError:
                continue
            if len(pr) == 2 and max(pr) > 0.99:
                res[m["id"]] = pr[0] < 0.5  # NO won
    rows = []
    for (mid, side), r in first.items():
        if mid in res:
            rows.append((r, res[mid] if side == "NO" else not res[mid]))
    print(f"{len(first)} buckets seen, {len(rows)} settled.\n")
    if not rows:
        return
    print("side  price band (real price + 2c)   confidence   buckets  win%   ROI")
    for side in ("NO", "YES"):
        for lo, hi in ((0.30, 0.47), (0.47, 0.65), (0.65, 0.80), (0.80, 0.90), (0.90, 0.97)):
            for conf in (0.85, 0.95):
                t = [(r, won) for r, won in rows if r.get("side", "NO") == side
                     and lo <= r["no_price"] + 0.02 <= hi and r["p_no"] >= conf]
                if not t:
                    continue
                pnl = cost = 0.0
                for r, won in t:
                    px = min(0.999, r["no_price"] + 0.02)
                    fee = 0.01 * px * (1 - px)
                    pnl += (1 - px - fee) if won else (-px - fee)
                    cost += px + fee
                print(f"  {side:3s} {lo:.2f}-{hi:.2f}                    >= {conf:.0%}    {len(t):6d}  "
                      f"{100 * sum(w_ for _, w_ in t) / len(t):5.1f}%  {100 * pnl / cost:+6.1f}%")


# ---------------------------------------------------------------- backtest
def local_bounds(d, tz):
    from zoneinfo import ZoneInfo
    z = ZoneInfo(tz)
    s = datetime.combine(d, dtime(0), tzinfo=z)
    e = datetime.combine(d + timedelta(days=1), dtime(0), tzinfo=z)
    return int(s.timestamp()), int(e.timestamp())


def collect(days=14):
    events = w.fetch_events(closed=True, days_back=days + 1)
    first = date.today() - timedelta(days=days)
    rows = defaultdict(list)
    for e in events:
        city, d, st = w.city_of(e["slug"]), w.event_date(e), w.station_of(e)
        if d and d >= first and st in w.STATIONS and st != "HKO":
            rows[city].append((d, st, e))
    stations = sorted({r[1] for v in rows.values() for r in v})
    print(f"{sum(len(v) for v in rows.values())} events, {len(stations)} stations", flush=True)
    obs = fetch_metars(stations, hours=(days + 2) * 24)
    print(f"METAR for {len(obs)} stations", flush=True)
    out, jobs = {}, []
    for city, evs in sorted(rows.items()):
        evs.sort(key=lambda r: r[0])
        st = evs[0][1]
        unit = None
        for _, _, e in evs:
            for m in e["markets"]:
                b = w.parse_bucket(m.get("groupItemTitle"))
                if b:
                    unit = b[2]
                    break
            if unit:
                break
        lat, lon = w.STATIONS[st]
        hourly = hourly_blend(lat, lon, evs[0][0] - timedelta(days=1), evs[-1][0] + timedelta(days=1), unit)
        _, tz = w.model_highs(lat, lon, evs[0][0], evs[0][0], unit)
        if not hourly or not tz:
            continue
        days_out = {}
        for d, _, e in evs:
            mk = []
            for m in e["markets"]:
                b = w.parse_bucket(m.get("groupItemTitle"))
                try:
                    prices = [float(x) for x in json.loads(m.get("outcomePrices") or "[]")]
                    tok = json.loads(m.get("clobTokenIds") or "[]")[0]
                except (ValueError, IndexError):
                    continue
                if b and len(prices) == 2:
                    rec = {"lo": b[0], "hi": b[1], "yes_won": prices[0] > 0.5, "fee": m.get("feeSchedule"),
                           "token": tok, "prices": {}}
                    mk.append(rec)
                    jobs.append((rec, d, tz))
            days_out[d.isoformat()] = mk
        out[city] = {"station": st, "unit": unit, "tz": tz, "hourly": {str(k): v for k, v in hourly.items()},
                     "obs": obs.get(st, []), "days": days_out}
    print(f"price history for {len(jobs)} buckets...", flush=True)

    def fetch(job):
        rec, d, tz = job
        s, e = local_bounds(d, tz)
        h = w.get_json("https://clob.polymarket.com/prices-history",
                       {"market": rec["token"], "fidelity": 60, "startTs": s, "endTs": e})
        hist = sorted((h or {}).get("history", []), key=lambda p: p["t"])
        for hr in CHECKPOINTS:
            ts = s + hr * 3600
            p = None
            for pt in hist:
                if pt["t"] <= ts:
                    p = pt["p"]
                else:
                    break
            if p is not None:
                rec["prices"][str(hr)] = p
        del rec["token"]

    with ThreadPoolExecutor(12) as ex:
        for i, _ in enumerate(ex.map(fetch, jobs), 1):
            if i % 2000 == 0:
                print(f"  {i}/{len(jobs)}", flush=True)
    with open(CACHE, "w") as f:
        json.dump(out, f)
    print("saved", CACHE)


def simulate(data, hour, rules, spread=0.03):
    trades = []
    for city, c in data.items():
        low = city.endswith("-low")
        hourly = {int(k): v for k, v in c["hourly"].items()}
        obs = [tuple(x) for x in c["obs"]]
        for d, markets in c["days"].items():
            s, e = local_bounds(date.fromisoformat(d), c["tz"])
            now = s + hour * 3600
            mod = model_at(now, s, e, obs, hourly, c["unit"], low)
            if not mod:
                continue
            observed, rem_mu, rem_sd, _ = mod
            snaps = defaultdict(list)
            cands = []
            for m in markets:
                p_mkt = m["prices"].get(str(hour))
                if p_mkt is None:
                    continue
                vals = [m["prices"].get(str(h)) for h in CHECKPOINTS if m["prices"].get(str(h)) is not None]
                if len(vals) >= 3 and len({round(v, 3) for v in vals}) == 1 and 0.02 < p_mkt < 0.98:
                    continue  # frozen = empty book
                no_px = round(min(0.999, 1 - p_mkt + spread), 3)
                p_yes = p_final(observed, rem_mu, rem_sd, m["lo"], m["hi"], low)
                fee = w.fee_per_share(no_px, m.get("fee"))
                edge = (1 - p_yes) - no_px - fee
                if p_yes <= rules["max_yes"] and edge >= rules["edge"] and rules["min_px"] <= no_px <= rules["max_px"]:
                    cands.append((edge, no_px, fee, m))
            for edge, no_px, fee, m in sorted(cands, key=lambda x: -x[0])[: rules["per_city"]]:
                won = not m["yes_won"]
                trades.append((d, (1 - no_px - fee) if won else (-no_px - fee), no_px + fee, won))
    return trades


def run():
    from backtest_no import summary
    data = json.load(open(CACHE))
    print(f"{len(data)} city markets")
    for spread in (0.03, 0.05):
        print(f"--- spread {spread * 100:.0f}c")
        for hour in CHECKPOINTS:
            for max_px in (0.90, 0.97):
                for edge in (0.03, 0.08):
                    r = dict(max_yes=0.10, edge=edge, min_px=0.30, max_px=max_px, per_city=3)
                    print(f"  {hour:2d}h NO<={max_px:.2f} edge>={edge:.2f}: {summary(simulate(data, hour, r, spread))}")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "scan"
    {"collect": collect, "run": run, "scan": scan_today, "review": review}[cmd]()
