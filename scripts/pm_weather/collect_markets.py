"""Cache settled Polymarket daily-high events and their YES price histories.

    python -m scripts.pm_weather.collect_markets --start 2026-02-01 --end 2026-12-04

Writes data/pm_weather/markets/<city>/<YYYY-MM-DD>.json (resumable).
"""
from __future__ import annotations

import argparse
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta

from .common import CITIES, CLOB, DATA, GAMMA, event_slug, get_json, parse_bucket


def _ts(s: str) -> int:
    return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())


def collect(city: str, d: date) -> str:
    out = DATA / "markets" / city / f"{d.isoformat()}.json"
    if out.exists():
        return "cached"
    evs = get_json(f"{GAMMA}/events?slug={event_slug(city, d)}")
    if not evs:
        return "none"
    ev = evs[0]
    if not ev.get("closed"):
        return "open"
    start = _ts(ev.get("startDate") or ev["markets"][0]["startDate"]) - 3600
    end = _ts(ev["endDate"]) + 36 * 3600
    buckets = []
    for m in ev["markets"]:
        iv = parse_bucket(m.get("groupItemTitle") or m["question"])
        prices = json.loads(m.get("outcomePrices") or "[]")
        if iv is None or len(prices) != 2:
            continue
        tok = json.loads(m["clobTokenIds"])[0]
        h = get_json(f"{CLOB}/prices-history?market={tok}&startTs={start}&endTs={end}&fidelity=10") or {}
        buckets.append({
            "label": m.get("groupItemTitle"), "lo": iv[0], "hi": iv[1],
            "won": float(prices[0]) > 0.5, "token": tok,
            "volume": float(m.get("volumeNum") or m.get("volume") or 0),
            "hist": [[p["t"], p["p"]] for p in h.get("history", [])],
        })
    if not any(b["won"] for b in buckets):
        return "unresolved"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"city": city, "date": d.isoformat(), "start": start,
                               "end_date": ev["endDate"], "buckets": buckets}))
    return "ok"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2026-02-01")
    ap.add_argument("--end", default=(date.today() - timedelta(days=2)).isoformat())
    ap.add_argument("--workers", type=int, default=12)
    a = ap.parse_args()
    s, e = date.fromisoformat(a.start), date.fromisoformat(a.end)
    jobs = [(c, s + timedelta(days=i)) for i in range((e - s).days + 1) for c in CITIES]
    stats: dict[str, int] = {}
    with ThreadPoolExecutor(a.workers) as ex:
        for n, r in enumerate(ex.map(lambda j: collect(*j), jobs)):
            stats[r] = stats.get(r, 0) + 1
            if n % 200 == 0:
                print(n, len(jobs), stats, flush=True)
    print("done", stats)


if __name__ == "__main__":
    main()
