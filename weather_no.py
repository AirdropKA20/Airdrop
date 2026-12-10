"""Weather NO bot for Polymarket daily "Highest temperature in <city>" markets.
This file is PAPER ONLY: it prints and logs trades, never places orders, and
needs no keys and no pip packages. Real trading is in live.py (opt-in).

    python weather_no.py            # scan once, print NO picks, log paper trades
    python weather_no.py loop       # scan every 30 minutes
    python weather_no.py report     # score settled paper trades
    python weather_no.py all        # also show the closest rejected buckets

Strategy (backtested on a year of Kalshi data; also how the most profitable
Polymarket weather wallets trade): buy NO on temperature buckets that are far
from the forecast. In the backtest these won 80-92% of the time for a +2% to
+8% return. Cheap YES longshots and NO near the forecast lost money and are
never traded.

Forecast: six weather models at the settlement station's coordinates (Open-
Meteo), each corrected for its own recent bias at that station, weighted by
recent accuracy. Bias and accuracy are measured on the last ~35 days of
Polymarket results for that city (the winning bucket).
"""
from __future__ import annotations

import gzip
import json
import math
import os
import re
import statistics
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

# ---------------------------------------------------------------- settings
STAKE = 10.0                # paper $ per trade
MAX_NO_PRICE = 0.97         # never pay more than this for NO
MIN_NO_PRICE = 0.50
MIN_EDGE = 0.05             # model P(NO) - price - fee
MAX_YES_PROB = 0.15         # model must give the bucket <= 15% chance
MIN_DIST_F = 3.0            # bucket at least 3F (1.7C) from the forecast
SIGMA_INFLATE_TOMORROW = 1.5  # archived forecasts are short-range: widen for D+1
SIGMA_INFLATE_TODAY = 1.2
# Minimum forecast uncertainty (F). Calibration uses archived short-range
# forecasts, which look more accurate than a real next-day forecast; real
# next-day error was ~2F in testing.
SIGMA_FLOOR_TOMORROW_F = 2.5
SIGMA_FLOOR_TODAY_F = 1.8
# Timing (local time at the city), chosen by backtest_no.py on settled
# Polymarket markets: early entries were profitable; same-day daily-high
# entries were not (the market already knows the morning's temperatures).
TOMORROW_CUTOFF_HOUR = 15   # tomorrow's markets: trade until 15:00 the day before
TODAY_LOW_CUTOFF_HOUR = 7   # today's daily-low markets: trade until 07:00
CALIB_DAYS = 35
MIN_CALIB_DAYS = 10
LOOP_MINUTES = 15

HOME = os.path.join(os.path.expanduser("~"), "weather_no_data")
LOG = os.path.join(HOME, "paper.jsonl")
CAL_CACHE = os.path.join(HOME, "calibration.json")

GAMMA = "https://gamma-api.polymarket.com"
ARCHIVE = "https://historical-forecast-api.open-meteo.com/v1/forecast"
FORECAST = "https://api.open-meteo.com/v1/forecast"
MODELS = ["gfs_seamless", "ecmwf_ifs025", "icon_seamless", "gem_seamless", "jma_seamless", "ukmo_seamless"]

# Settlement stations (from each market's rules) -> lat, lon
STATIONS = {
    "EHAM": (52.308, 4.764), "LTAC": (40.128, 32.995), "KATL": (33.637, -84.428),
    "KAUS": (30.194, -97.670), "ZBAA": (40.080, 116.585), "SAEZ": (-34.822, -58.536),
    "RKPK": (35.180, 128.938), "FACT": (-33.965, 18.602), "ZUUU": (30.578, 103.947),
    "KORD": (41.979, -87.905), "ZUCK": (29.719, 106.642), "KDAL": (32.847, -96.852),
    "KDEN": (39.847, -104.656), "ZGGG": (23.392, 113.299), "EFHK": (60.317, 24.963),
    "KHOU": (29.645, -95.279), "LTFM": (41.262, 28.742), "OEJN": (21.680, 39.157),
    "OPKC": (24.907, 67.161), "WMKK": (2.746, 101.710), "EGLC": (51.505, 0.055),
    "KLAX": (33.938, -118.387), "VILK": (26.761, 80.889), "LEMD": (40.472, -3.561),
    "RPLL": (14.509, 121.020), "MMMX": (19.436, -99.072), "KMIA": (25.791, -80.316),
    "LIMC": (45.630, 8.723), "UUWW": (55.596, 37.268), "EDDM": (48.354, 11.786),
    "KLGA": (40.777, -73.874), "MPMG": (8.974, -79.556), "LFPB": (48.969, 2.441),
    "ZSQD": (36.362, 120.088), "KSFO": (37.619, -122.375), "SBGR": (-23.432, -46.469),
    "KSEA": (47.449, -122.309), "RKSI": (37.469, 126.451), "ZSPD": (31.143, 121.805),
    "ZGSZ": (22.639, 113.811), "WSSS": (1.359, 103.989), "RCSS": (25.069, 121.552),
    "LLBG": (32.011, 34.887), "RJTT": (35.552, 139.780), "CYYZ": (43.677, -79.631),
    "EPWA": (52.166, 20.967), "NZWN": (-41.327, 174.805), "ZHHH": (30.784, 114.208),
    "HKO": (22.302, 114.174),
}


# ---------------------------------------------------------------- http
def get_json(url, params=None, tries=6):
    if params:
        url += "?" + urllib.parse.urlencode(params, doseq=True)
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "weather-no-paper/1.0",
                                                       "Accept": "application/json", "Accept-Encoding": "gzip"})
            with urllib.request.urlopen(req, timeout=40) as r:
                body = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                return json.loads(body)
        except Exception as e:
            code = getattr(e, "code", None)
            if code and 400 <= code < 500 and code != 429:
                return None
            time.sleep(min(2 ** attempt, 20))
    return None


# ---------------------------------------------------------------- polymarket
def city_of(slug):
    """'nyc' for daily-high markets, 'nyc-low' for daily-low markets."""
    base = slug.split("-on-")[0]
    if base.startswith("lowest-temperature-in-"):
        return base[len("lowest-temperature-in-"):] + "-low"
    return base.replace("highest-temperature-in-", "")


def var_for(city):
    return "temperature_2m_min" if city.endswith("-low") else "temperature_2m_max"


def station_of(event):
    src = event.get("resolutionSource") or ""
    for m in event.get("markets") or []:
        src += " " + (m.get("resolutionSource") or "")
    src += " " + (event.get("description") or "")
    m = re.search(r"ids=([A-Z0-9]{4})", src) or re.search(r"\(([A-Z]{4})\)", src)
    if m:
        return m.group(1)
    if "Hong Kong Observatory" in src:
        return "HKO"
    return None


def event_date(event):
    m = re.search(r"-on-([a-z]+)-(\d{1,2})-(\d{4})$", event["slug"])
    if not m:
        return None
    return datetime.strptime(f"{m.group(1)} {m.group(2)} {m.group(3)}", "%B %d %Y").date()


BUCKET_RE = re.compile(r"(-?\d+)(?:\s*-\s*(-?\d+))?\s*°\s*([CF])(?:\s+or\s+(below|higher|above|less|more))?", re.I)


def parse_bucket(title):
    """'46-47°F' -> (46, 47, 'F'); '-4°C or below' -> (None, -4, 'C'); '15°C or higher' -> (15, None, 'C')."""
    m = BUCKET_RE.search(title or "")
    if not m:
        return None
    a, b, unit, tail = int(m.group(1)), m.group(2), m.group(3).upper(), (m.group(4) or "").lower()
    if b is not None:
        return a, int(b), unit
    if tail in ("below", "less"):
        return None, a, unit
    if tail in ("higher", "above", "more"):
        return a, None, unit
    return a, a, unit


def bucket_value(lo, hi):
    """Representative temperature of a winning bucket (for calibration)."""
    if lo is None:
        return hi
    if hi is None:
        return lo
    return (lo + hi) / 2


def fetch_events(closed, days_back=0, days_ahead=3):
    now = datetime.now(timezone.utc)
    params = {"limit": 100, "closed": "true" if closed else "false"}
    if closed:
        params["end_date_min"] = (now - timedelta(days=days_back)).strftime("%Y-%m-%dT%H:%M:%SZ")
    else:
        params["end_date_min"] = (now - timedelta(hours=12)).strftime("%Y-%m-%dT%H:%M:%SZ")
        params["end_date_max"] = (now + timedelta(days=days_ahead)).strftime("%Y-%m-%dT%H:%M:%SZ")
    out = []
    for tag in ("highest-temperature", "lowest-temperature"):
        offset = 0
        while offset < 5000:
            page = get_json(f"{GAMMA}/events", {**params, "tag_slug": tag, "offset": offset})
            if not page:
                break
            out += [e for e in page if e.get("slug", "").startswith(("highest-temperature-in-",
                                                                     "lowest-temperature-in-"))]
            if len(page) < 100:
                break
            offset += 100
    return out


def winner_value(event):
    for m in event.get("markets") or []:
        try:
            prices = [float(x) for x in json.loads(m.get("outcomePrices") or "[]")]
        except ValueError:
            continue
        if len(prices) == 2 and prices[0] >= 0.99:
            b = parse_bucket(m.get("groupItemTitle") or m.get("question"))
            if b:
                return bucket_value(b[0], b[1]), b[2]
    return None


# ---------------------------------------------------------------- forecasts
def model_highs(lat, lon, start, end, unit, var="temperature_2m_max"):
    """{model: {date_iso: daily max (or min)}} in the station's local calendar day."""
    params = {"latitude": lat, "longitude": lon, "daily": var, "timezone": "auto",
              "start_date": start.isoformat(), "end_date": end.isoformat(), "models": ",".join(MODELS),
              "temperature_unit": "fahrenheit" if unit == "F" else "celsius"}
    out, tz = {}, None
    for base in (ARCHIVE, FORECAST):
        d = get_json(base, params)
        if not d or "daily" not in d:
            continue
        tz = tz or d.get("timezone")
        days = d["daily"].get("time", [])
        for model in MODELS:
            vals = d["daily"].get(f"{var}_{model}") or (d["daily"].get(var) if len(MODELS) == 1 else None)
            if not vals:
                continue
            for day, v in zip(days, vals):
                if v is not None:
                    out.setdefault(model, {}).setdefault(day, v)
        if all(end.isoformat() in v for v in out.values()) and out:
            break
    return out, tz


def calibrate(history):
    """history: list of (forecasts{model: value}, actual). Returns
    (bias per model, weight per model, sigma) or None."""
    models = {m for f, _ in history for m in f}
    bias, weight = {}, {}
    for m in models:
        res = [a - f[m] for f, a in history if m in f]
        if len(res) < MIN_CALIB_DAYS:
            continue
        b = statistics.median(res)
        mae = statistics.mean(abs(r - b) for r in res)
        bias[m], weight[m] = b, 1 / max(mae, 0.3) ** 2
    if not bias:
        return None
    errs = []
    for f, a in history:
        mu = blend(f, bias, weight)
        if mu is not None:
            errs.append(a - mu)
    if len(errs) < MIN_CALIB_DAYS:
        return None
    sigma = 1.25 * statistics.mean(abs(e - statistics.median(errs)) for e in errs)
    return bias, weight, sigma


def blend(forecasts, bias, weight):
    ms = [m for m in forecasts if m in bias]
    if not ms:
        return None
    w = sum(weight[m] for m in ms)
    return sum(weight[m] * (forecasts[m] + bias[m]) for m in ms) / w


def phi(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def p_bucket(mu, sigma, lo, hi):
    up = 1.0 if hi is None else phi((hi + 0.5 - mu) / sigma)
    dn = 0.0 if lo is None else phi((lo - 0.5 - mu) / sigma)
    return max(0.0, up - dn)


def distance(mu, lo, hi):
    """0 if the rounded forecast is inside the bucket; else degrees to the
    bucket middle (closed buckets) or edge (open-ended)."""
    k = math.floor(mu + 0.5)
    if (lo is None or k >= lo) and (hi is None or k <= hi):
        return 0.0
    if lo is not None and hi is not None:
        return abs((lo + hi) / 2 - mu)
    return (lo - mu) if hi is None else (mu - hi)


def fee_per_share(price, schedule):
    if not schedule:
        return 0.0
    rate, exp = float(schedule.get("rate", 0)), float(schedule.get("exponent", 1))
    return rate * (price * (1 - price)) ** exp


# ---------------------------------------------------------------- calibration
def load_calibration():
    try:
        with open(CAL_CACHE) as f:
            c = json.load(f)
        if c.get("day") == date.today().isoformat():
            return c["cities"]
    except (OSError, ValueError, KeyError):
        pass
    print("Calibrating on the last ~35 days of results (once a day, takes a few minutes)...", flush=True)
    closed = fetch_events(closed=True, days_back=CALIB_DAYS + 2)
    actual = {}
    for e in closed:
        st, d, w = station_of(e), event_date(e), winner_value(e)
        if st and d and w:
            actual.setdefault(city_of(e["slug"]), {"station": st, "unit": w[1], "days": {}})["days"][d.isoformat()] = w[0]
    cities = {}
    for city, info in sorted(actual.items()):
        if info["station"] not in STATIONS or len(info["days"]) < MIN_CALIB_DAYS:
            continue
        lat, lon = STATIONS[info["station"]]
        days = sorted(info["days"])
        fc, tz = model_highs(lat, lon, date.fromisoformat(days[0]), date.fromisoformat(days[-1]), info["unit"],
                             var_for(city))
        hist = [({m: v[d] for m, v in fc.items() if d in v}, a) for d, a in info["days"].items()]
        hist = [(f, a) for f, a in hist if f]
        cal = calibrate(hist)
        if cal:
            bias, weight, sigma = cal
            cities[city] = {"station": info["station"], "unit": info["unit"], "tz": tz, "bias": bias,
                            "weight": weight, "sigma": sigma, "n": len(hist)}
            print(f"  {city:18s} {info['station']} n={len(hist):2d} sigma {sigma:.1f}°{info['unit']}", flush=True)
    os.makedirs(HOME, exist_ok=True)
    if not cities:
        print("Calibration failed (network?). Try again later.")
        return cities
    with open(CAL_CACHE, "w") as f:
        json.dump({"day": date.today().isoformat(), "cities": cities}, f)
    return cities


# ---------------------------------------------------------------- scan
def local_now(tz_name):
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo(tz_name))
    except Exception:
        return None


def no_token(market):
    try:
        toks = json.loads(market.get("clobTokenIds") or "[]")
        outs = json.loads(market.get("outcomes") or '["Yes", "No"]')
        return toks[outs.index("No")]
    except (ValueError, IndexError):
        return None


def scan(show_all=False, paper=True):
    cal = load_calibration()
    events = fetch_events(closed=False)
    picks, near_misses, skipped = [], [], set()
    fc_cache = {}
    for e in events:
        city, d = city_of(e["slug"]), event_date(e)
        c = cal.get(city)
        if not c or not d:
            skipped.add(city)
            continue
        now_local = local_now(c["tz"]) if c.get("tz") else None
        today = now_local.date() if now_local else date.today()
        if not now_local:
            continue
        if d == today:
            if not city.endswith("-low") or now_local.hour >= TODAY_LOW_CUTOFF_HOUR:
                continue
            inflate, floor_f = SIGMA_INFLATE_TODAY, SIGMA_FLOOR_TODAY_F
        elif d == today + timedelta(days=1):
            if now_local.hour >= TOMORROW_CUTOFF_HOUR:
                continue
            inflate, floor_f = SIGMA_INFLATE_TOMORROW, SIGMA_FLOOR_TOMORROW_F
        else:
            continue
        key = (city, d)
        if key not in fc_cache:
            lat, lon = STATIONS[c["station"]]
            fc, _ = model_highs(lat, lon, d, d, c["unit"], var_for(city))
            fc_cache[key] = {m: v[d.isoformat()] for m, v in fc.items() if d.isoformat() in v}
        mu = blend(fc_cache[key], c["bias"], c["weight"])
        if mu is None:
            continue
        unit = c["unit"]
        to_f = 1.8 if unit == "C" else 1.0
        sigma = max(c["sigma"] * inflate, floor_f / to_f)
        for m in e.get("markets") or []:
            b = parse_bucket(m.get("groupItemTitle") or m.get("question"))
            if not b or not m.get("acceptingOrders", True) or m.get("closed"):
                continue
            lo, hi, _ = b
            bid = m.get("bestBid")
            if bid is None:
                continue  # no YES bid = no NO seller
            no_price = round(1 - float(bid), 4)
            p_yes = p_bucket(mu, sigma, lo, hi)
            dist_f = distance(mu, lo, hi) * to_f
            edge = (1 - p_yes) - no_price - fee_per_share(no_price, m.get("feeSchedule"))
            label = m.get("groupItemTitle")
            row = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "market_id": m["id"],
                   "city": city, "date": d.isoformat(), "bucket": label, "unit": unit,
                   "forecast": round(mu, 1), "sigma": round(sigma, 2), "p_yes": round(p_yes, 4),
                   "no_price": no_price, "edge": round(edge, 4), "dist_f": round(dist_f, 1),
                   "p_no": round(1 - p_yes, 4), "no_token": no_token(m), "neg_risk": bool(m.get("negRisk")),
                   "tick": m.get("orderPriceMinTickSize"), "min_size": m.get("orderMinSize"),
                   "fee": m.get("feeSchedule")}
            ok = (dist_f >= MIN_DIST_F and p_yes <= MAX_YES_PROB and edge >= MIN_EDGE
                  and MIN_NO_PRICE <= no_price <= MAX_NO_PRICE)
            (picks if ok else near_misses).append(row)
    picks.sort(key=lambda r: r["edge"], reverse=True)
    if paper:
        log(picks)
    print(f"\n{len(events)} open events, {len(cal)} calibrated cities.\n")
    if not picks:
        print("No NO picks right now.")
    for r in picks:
        print(f"BUY NO  {r['city'][:17]:17s} {r['date']} {r['bucket']:>14s} @ {r['no_price']:.2f}  "
              f"forecast {r['forecast']:5.1f}°{r['unit']}  P(yes) {r['p_yes']:4.0%}  edge {r['edge']:+.1%}")
    if show_all:
        near = sorted((r for r in near_misses if r["dist_f"] >= MIN_DIST_F), key=lambda r: -r["edge"])[:15]
        print("\nClosest rejected (far from forecast but price/edge not good enough):")
        for r in near:
            print(f"   no   {r['city'][:17]:17s} {r['date']} {r['bucket']:>14s} @ {r['no_price']:.2f}  "
                  f"P(yes) {r['p_yes']:4.0%}  edge {r['edge']:+.1%}")
    if skipped:
        print(f"\nNot calibrated yet (skipped): {', '.join(sorted(skipped))}")
    return picks


def log(rows):
    os.makedirs(HOME, exist_ok=True)
    with open(LOG, "a") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


# ---------------------------------------------------------------- report
def report():
    if not os.path.exists(LOG):
        print("No paper trades yet. Run: python weather_no.py")
        return
    first = {}
    with open(LOG) as f:
        for line in f:
            r = json.loads(line)
            first.setdefault(r["market_id"], r)  # first sighting = the paper trade
    wins = losses = 0
    pnl = cost = 0.0
    open_n = 0
    by_city = {}
    for mid, r in first.items():
        m = get_json(f"{GAMMA}/markets/{mid}")
        try:
            prices = [float(x) for x in json.loads((m or {}).get("outcomePrices") or "[]")]
        except ValueError:
            prices = []
        if not m or not m.get("closed") or len(prices) != 2 or max(prices) < 0.99:
            open_n += 1
            continue
        no_won = prices[1] > 0.5
        shares = STAKE / r["no_price"]
        p = (shares if no_won else 0) - STAKE
        wins += no_won
        losses += not no_won
        pnl += p
        cost += STAKE
        by_city.setdefault(r["city"], []).append(p)
        time.sleep(0.1)
    n = wins + losses
    print(f"Paper trades: {len(first)}  settled: {n}  open: {open_n}")
    if not n:
        return
    print(f"Win rate {100 * wins / n:.1f}%  P&L ${pnl:+.2f}  ROI {100 * pnl / cost:+.1f}%  (fees ignored, tiny)")
    for city, v in sorted(by_city.items(), key=lambda kv: sum(kv[1])):
        print(f"  {city:14s} {len(v):4d} trades  ${sum(v):+8.2f}")
    if n < 100:
        print("Under 100 settled trades: too few to tell skill from luck.")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "scan"
    if cmd == "report":
        report()
    elif cmd == "loop":
        while True:
            print(datetime.now().strftime("\n=== %Y-%m-%d %H:%M"), flush=True)
            try:
                scan()
            except Exception as e:
                print("scan failed:", e)
            time.sleep(LOOP_MINUTES * 60)
    else:
        scan(show_all=(cmd == "all"))
