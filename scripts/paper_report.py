"""Score the paper-trading log against settled results (leak-free test).

    python -m scripts.paper_report                        # both platforms
    python -m scripts.paper_report --platform polymarket
    python -m scripts.paper_report --min-edge 0.12

For each market the FIRST logged actionable signal is treated as a $10 paper
trade at the logged ask (plus the Kalshi fee on Kalshi). Forecast error (MAE)
uses Kalshi's exact settled high; Polymarket only says which bucket won.
"""
from __future__ import annotations

import argparse
import json
import math
import time
from collections import defaultdict
from pathlib import Path

import httpx

LOG = Path(__file__).resolve().parents[1] / "data" / "paper_log.jsonl"
KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
GAMMA = "https://gamma-api.polymarket.com"


def _get(c, url):
    for attempt in range(5):
        try:
            resp = c.get(url)
        except httpx.HTTPError:
            time.sleep(2 ** attempt)
            continue
        if resp.status_code == 429 or resp.status_code >= 500:
            time.sleep(2 ** attempt)
            continue
        return resp.json() if resp.status_code == 200 else {}
    return {}


def kalshi_result(c, ticker):
    """(yes_won, exact settled value) or None while unsettled."""
    m = _get(c, f"{KALSHI}/markets/{ticker}").get("market", {})
    if m.get("result") not in ("yes", "no"):
        return None
    try:
        ev = float(m.get("expiration_value"))
    except (TypeError, ValueError):
        ev = None
    return m["result"] == "yes", ev


def polymarket_result(c, market_id):
    """(yes_won, None) once the market has resolved, else None."""
    m = _get(c, f"{GAMMA}/markets/{market_id}")
    try:
        prices = [float(x) for x in json.loads(m.get("outcomePrices") or "[]")]
    except (TypeError, ValueError):
        return None
    if not m.get("closed") or len(prices) != 2 or max(prices) < 0.99:
        return None
    return prices[0] > 0.5, None


def fee(contracts: float, price: float) -> float:
    return math.ceil(100 * 0.07 * contracts * price * (1 - price) - 1e-9) / 100


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--platform", choices=["kalshi", "polymarket", "both"], default="both")
    ap.add_argument("--min-edge", type=float, default=None, help="default: the logged 'actionable' flag")
    args = ap.parse_args()
    if not LOG.exists():
        print("No paper log yet. Run `python -m scripts.signals` a few times a day first.")
        return

    rows = [json.loads(l) for l in LOG.read_text().splitlines() if l.strip()]
    rows = [r for r in rows if args.platform in ("both", r["platform"])]
    first: dict[str, dict] = {}
    mus: dict[tuple, float] = {}
    for r in sorted(rows, key=lambda r: r["ts"]):
        mus.setdefault((r["city"], r["date"]), r["mu"])
        take = r["edge"] >= args.min_edge if args.min_edge is not None else r["actionable"]
        if take and r["market_id"] not in first:
            first[r["market_id"]] = r

    markets = sorted({(r["platform"], r["market_id"]) for r in rows})
    results: dict[str, tuple] = {}
    with httpx.Client(timeout=20) as c:
        for platform, mid in markets:
            res = kalshi_result(c, mid) if platform == "kalshi" else polymarket_result(c, mid)
            if res:
                results[mid] = res
            time.sleep(0.15)

    errs = []
    actual_by_day = {}
    for r in rows:
        res = results.get(r["market_id"])
        if res and res[1] is not None:
            actual_by_day[(r["city"], r["date"])] = res[1]
    for k, mu in mus.items():
        if k in actual_by_day:
            errs.append(abs(mu - actual_by_day[k]))

    trades = []
    by_city = defaultdict(list)
    for t, r in first.items():
        if t not in results:
            continue
        won_yes = results[t][0]
        px = r["yes_ask"] if r["direction"] == "yes" else r["no_ask"]
        if not (0 < px < 1):
            continue
        n = 10 / px
        cost = 10 + (fee(n, px) if r["platform"] == "kalshi" else 0.0)
        win = won_yes if r["direction"] == "yes" else not won_yes
        pnl = (n if win else 0) - cost
        trades.append((win, pnl, cost))
        by_city[f'{r["platform"]} {r["city"]}'].append(pnl)

    print(f"Logged signals: {len(rows)}  markets: {len(markets)}  settled: {len(results)}")
    if errs:
        print(f"Model forecast error (first logged forecast per day): MAE {sum(errs) / len(errs):.2f}F "
              f"over {len(errs)} city-days")
    if not trades:
        print("No settled paper trades yet.")
        return
    pnl = sum(t[1] for t in trades)
    cost = sum(t[2] for t in trades)
    wins = sum(t[0] for t in trades)
    print(f"Paper trades: {len(trades)}  win {100 * wins / len(trades):.1f}%  "
          f"P&L ${pnl:+.2f}  ROI {100 * pnl / cost:+.1f}%")
    for city, v in sorted(by_city.items()):
        print(f"  {city:22s} {len(v):4d} trades  P&L ${sum(v):+.2f}")
    if len(trades) < 100:
        print("Fewer than 100 trades: too few to tell skill from luck yet.")


if __name__ == "__main__":
    main()
