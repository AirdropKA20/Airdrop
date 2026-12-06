"""Same-day ("intraday") model using live METAR observations.

On the settlement day the final high can't be below the highest reading so
far (and the final low can't be above the lowest so far). The rest of the day
is forecast by the hourly model blend, shifted by how wrong the models are
right now versus the latest observation.

Used by weather_no.py for today's markets, and backtested by
    python intraday.py collect     # ~15 days (METAR archive limit)
    python intraday.py run
"""
from __future__ import annotations

import json
import math
import os
import re
import statistics
import sys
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
    """{station: [(epoch, temp_c)]} sorted. Routine METARs only (no SPECI)."""
    out = defaultdict(list)
    sts = [s for s in stations if s != "HKO"]
    for i in range(0, len(sts), 10):
        params = {"ids": ",".join(sts[i:i + 10]), "format": "json"}
        if hours:
            params["hours"] = hours
        if date_utc:
            params["date"] = date_utc
        d = w.get_json(METAR, params) or []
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
    (collect if sys.argv[1:] == ["collect"] else run)()
