"""Backtest the weather NO strategy on real, settled Polymarket markets.

    python backtest_no.py collect [--days 45]   # download (10-30 min, cached)
    python backtest_no.py run                   # test rule settings

For each settled daily high/low market:
  * forecast = the same bias-corrected model blend as weather_no.py, calibrated
    only on days BEFORE the market (walk-forward, no peeking at the result);
  * entry price = Polymarket's recorded price at the entry time, plus 1c for
    the spread, plus the fee;
  * win/loss = how the market actually settled.
Caveat: archived forecasts were made only hours before the day, so they are a
bit better than a real next-day forecast. `run` therefore also re-tests with
extra random forecast error (--noise).
"""
from __future__ import annotations

import argparse
import json
import math
import os
import random
import statistics
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time as dtime, timedelta, timezone

import weather_no as w

CACHE = os.path.join(w.HOME, "backtest.json")
CLOB = "https://clob.polymarket.com"
ENTRIES = {"D-1 08h": (-1, 8), "D-1 14h": (-1, 14), "D-1 20h": (-1, 20), "D 06h": (0, 6)}


def local_ts(d, day_off, hour, tz):
    from zoneinfo import ZoneInfo
    dt = datetime.combine(d + timedelta(days=day_off), dtime(hour), tzinfo=ZoneInfo(tz))
    return int(dt.timestamp())


def price_at(hist, ts):
    best = None
    for pt in hist:
        if pt["t"] <= ts:
            best = pt["p"]
        else:
            break
    return best


def collect(days, price_days):
    events = w.fetch_events(closed=True, days_back=days)
    print(f"{len(events)} settled events", flush=True)
    by_city = defaultdict(list)
    for e in events:
        city, d, st, win = w.city_of(e["slug"]), w.event_date(e), w.station_of(e), w.winner_value(e)
        if city and d and st in w.STATIONS and win:
            by_city[city].append((d, st, win, e))
    out = {}
    jobs = []
    cutoff_prices = date.today() - timedelta(days=price_days)
    for city, rows in sorted(by_city.items()):
        rows.sort(key=lambda r: r[0])
        st, unit = rows[0][1], rows[0][2][1]
        lat, lon = w.STATIONS[st]
        fc, tz = w.model_highs(lat, lon, rows[0][0] - timedelta(days=1), rows[-1][0], unit, w.var_for(city))
        if not fc or not tz:
            continue
        days_out = {}
        for d, _, win, e in rows:
            f = {m: v[d.isoformat()] for m, v in fc.items() if d.isoformat() in v}
            if not f:
                continue
            markets = []
            if d >= cutoff_prices:
                raw = statistics.mean(f.values())
                for m in e.get("markets") or []:
                    b = w.parse_bucket(m.get("groupItemTitle") or m.get("question"))
                    try:
                        prices = [float(x) for x in json.loads(m.get("outcomePrices") or "[]")]
                        tok = json.loads(m.get("clobTokenIds") or "[]")[0]
                    except (ValueError, IndexError):
                        continue
                    if not b or len(prices) != 2:
                        continue
                    # only buckets plausibly far from the forecast need prices
                    if w.distance(raw, b[0], b[1]) * (1.8 if unit == "C" else 1) < 2.0:
                        continue
                    rec = {"lo": b[0], "hi": b[1], "yes_won": prices[0] > 0.5, "token": tok,
                           "fee": m.get("feeSchedule"), "prices": {}}
                    markets.append(rec)
                    jobs.append((rec, d, tz))
            days_out[d.isoformat()] = {"actual": win[0], "forecasts": f, "markets": markets}
        out[city] = {"station": st, "unit": unit, "tz": tz, "days": days_out}
        print(f"  {city:18s} {len(days_out)} days", flush=True)

    print(f"fetching price history for {len(jobs)} markets...", flush=True)

    def fetch(job):
        rec, d, tz = job
        start = local_ts(d, -2, 0, tz)
        end = local_ts(d, 0, 12, tz)
        h = w.get_json(f"{CLOB}/prices-history", {"market": rec["token"], "fidelity": 60,
                                                    "startTs": start, "endTs": end})
        hist = sorted((h or {}).get("history", []), key=lambda p: p["t"])
        for name, (off, hr) in ENTRIES.items():
            p = price_at(hist, local_ts(d, off, hr, tz))
            if p is not None:
                rec["prices"][name] = p
        del rec["token"]

    with ThreadPoolExecutor(12) as ex:
        for i, _ in enumerate(ex.map(fetch, jobs), 1):
            if i % 1000 == 0:
                print(f"  {i}/{len(jobs)}", flush=True)
    os.makedirs(w.HOME, exist_ok=True)
    with open(CACHE, "w") as f:
        json.dump(out, f)
    print("saved", CACHE)


def real_price(m, entry):
    """Recorded price, or None if it looks like an empty order book: the
    history is a midpoint, and with no real orders it sits frozen all day."""
    p = m["prices"]
    v = p.get(entry)
    if v is None:
        return None
    snaps = [p.get(k) for k in ENTRIES if p.get(k) is not None]
    if len(snaps) >= 3 and len({round(x, 3) for x in snaps[:3]}) == 1 and v > 0.02:
        return None
    return v


def simulate(data, entry, noise_f, rules, seed=1, spread=0.03):
    """Returns list of (day, pnl, cost, won) per trade."""
    rnd = random.Random(seed)
    trades = []
    for city, c in data.items():
        to_f = 1.8 if c["unit"] == "C" else 1.0
        days = sorted(c["days"])
        for d in days:
            rec = c["days"][d]
            if not any(real_price(m, entry) is not None for m in rec["markets"]):
                continue
            # an empty market shows many far-away buckets at fake 15-50c midpoints
            if sum(1 for m in rec["markets"] if 0.15 <= (m["prices"].get(entry) or 0) <= 0.5) >= 3:
                continue
            dd = date.fromisoformat(d)
            hist = [(c["days"][x]["forecasts"], c["days"][x]["actual"]) for x in days
                    if dd - timedelta(days=w.CALIB_DAYS) <= date.fromisoformat(x) < dd]
            cal = w.calibrate(hist)
            if not cal:
                continue
            bias, weight, sig = cal
            mu = w.blend(rec["forecasts"], bias, weight)
            if mu is None:
                continue
            mu += rnd.gauss(0, noise_f) / to_f
            today = entry.startswith("D ")
            sigma = max(sig * (w.SIGMA_INFLATE_TODAY if today else w.SIGMA_INFLATE_TOMORROW),
                        (w.SIGMA_FLOOR_TODAY_F if today else w.SIGMA_FLOOR_TOMORROW_F) / to_f)
            taken = 0
            cands = []
            for m in rec["markets"]:
                p_mkt = real_price(m, entry)
                if p_mkt is None:
                    continue
                no_px = round(min(0.999, 1 - p_mkt + spread), 3)
                p_yes = w.p_bucket(mu, sigma, m["lo"], m["hi"])
                dist_f = w.distance(mu, m["lo"], m["hi"]) * to_f
                edge = (1 - p_yes) - no_px - w.fee_per_share(no_px, m.get("fee"))
                if (dist_f >= rules["dist"] and p_yes <= rules["max_yes"] and edge >= rules["edge"]
                        and rules["min_px"] <= no_px <= rules["max_px"]):
                    cands.append((edge, no_px, m))
            for edge, no_px, m in sorted(cands, key=lambda x: -x[0])[: rules["per_city"]]:
                won = not m["yes_won"]
                fee = w.fee_per_share(no_px, m.get("fee"))
                trades.append((d, (1 - no_px - fee) if won else (-no_px - fee), no_px + fee, won, edge))
                taken += 1
    return trades


def summary(trades):
    if not trades:
        return "no trades"
    days = sorted({t[0] for t in trades})
    n = len(trades)
    pnl, cost = sum(t[1] for t in trades), sum(t[2] for t in trades)
    half = days[len(days) // 2]
    h1 = [t for t in trades if t[0] < half]
    h2 = [t for t in trades if t[0] >= half]
    roi = lambda ts: 100 * sum(t[1] for t in ts) / max(sum(t[2] for t in ts), 1e-9)
    return (f"{n:5d} tr ({n / len(days):4.1f}/day) win {100 * sum(t[3] for t in trades) / n:5.1f}% "
            f"ROI {100 * pnl / cost:+6.2f}%  [1st half {roi(h1):+6.2f}% | 2nd half {roi(h2):+6.2f}%]")


BASE = dict(dist=3.0, max_yes=0.15, edge=0.05, min_px=0.50, max_px=0.97, per_city=3)  # = weather_no.py


def run(noises, spread=0.03):
    with open(CACHE) as f:
        data = json.load(f)
    n_mk = sum(len(d["markets"]) for c in data.values() for d in c["days"].values())
    print(f"{len(data)} city markets, {n_mk} priced buckets\n")
    for noise in noises:
        print(f"===== extra forecast error {noise}F =====")
        for entry in ENTRIES:
            print(f"{entry:8s} current rules: {summary(simulate(data, entry, noise, BASE, spread=spread))}")
        entry = "D-1 20h"
        print(f"\n-- rule variations (entry {entry}) --")
        variants = []
        for dist in (2.0, 3.0, 4.0, 5.0):
            for edge in (0.0, 0.02, 0.05, 0.10):
                for max_px in (0.90, 0.95, 0.97):
                    variants.append(dict(BASE, dist=dist, edge=edge, max_px=max_px))
        for v in variants:
            print(f"dist>={v['dist']:.0f}F edge>={v['edge']:.2f} NO<={v['max_px']:.2f}: "
                  f"{summary(simulate(data, entry, noise, v, spread=spread))}")
        print()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["collect", "run"])
    ap.add_argument("--days", type=int, default=45)
    ap.add_argument("--price-days", type=int, default=32)
    ap.add_argument("--noise", default="0,1.5,2.5")
    ap.add_argument("--spread", type=float, default=0.03, help="extra cost vs the recorded midpoint")
    a = ap.parse_args()
    if a.cmd == "collect":
        collect(a.days, a.price_days)
    else:
        run([float(x) for x in a.noise.split(",")], a.spread)
