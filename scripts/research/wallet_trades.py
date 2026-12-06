"""Exact P&L and behaviour of top Polymarket weather wallets from raw trades.

    python -m scripts.research.wallet_trades collect [--days 45]
    python -m scripts.research.wallet_trades analyze

Trades (BUY/SELL, price, size, time) for daily-temperature markets are
settled against each market's resolution (gamma API). P&L = sell proceeds +
shares held at resolution * payout - buy cost. Ignores neg-risk conversions
and fees (small on these markets).
"""
from __future__ import annotations

import argparse
import json
import re
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

D = "https://data-api.polymarket.com/v2"
G = "https://gamma-api.polymarket.com"
OUT = Path(__file__).resolve().parents[2] / "data" / "research" / "trades"
KEEP = ("highest-temperature-in-", "lowest-temperature-in-")


def get(c, url, params):
    for attempt in range(8):
        try:
            r = c.get(url, params=params)
        except httpx.HTTPError:
            time.sleep(2 ** attempt)
            continue
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(min(2 ** attempt, 30))
            continue
        r.raise_for_status()
        time.sleep(0.2)
        return r.json()
    raise RuntimeError(url)


def wallets(c) -> dict:
    users = {}
    for period, n in (("MONTH", 50), ("WEEK", 30), ("ALL", 30)):
        rows, cur = [], None
        while len(rows) < n:
            p = {"category": "WEATHER", "timePeriod": period, "orderBy": "PNL", "limit": 50}
            if cur:
                p["cursor"] = cur
            d = get(c, f"{D}/leaderboard", p)
            rows += d["data"]
            cur = d["pagination"].get("next_cursor")
            if not d["pagination"].get("has_more"):
                break
        for r in rows[:n]:
            users.setdefault(r["user_id"], {"name": r["user_name"], "boards": {}})["boards"][period] = {
                "rank": r["rank"], "pnl": r["pnl"], "volume": r["volume"]}
    return users


def collect(days: int) -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    cutoff = time.time() - days * 86400
    with httpx.Client(timeout=60) as c:
        users = wallets(c)
        (OUT / "wallets.json").write_text(json.dumps(users))
        print(f"{len(users)} wallets", flush=True)
        for i, (u, info) in enumerate(users.items(), 1):
            f = OUT / f"{u}.json"
            if f.exists():
                continue
            keep, cur, pages = [], None, 0
            while pages < 60:
                p = {"user": u, "limit": 500}
                if cur:
                    p["cursor"] = cur
                d = get(c, f"{D}/trades", p)
                pages += 1
                rows = d["data"]
                keep += [{k: r.get(k) for k in ("side", "token_id", "condition_id", "size", "price", "timestamp",
                                                 "event_slug", "slug", "title", "outcome", "outcome_index")}
                         for r in rows if (r.get("event_slug") or "").startswith(KEEP)]
                cur = d["pagination"].get("next_cursor")
                if not rows or rows[-1]["timestamp"] < cutoff or not d["pagination"].get("has_more"):
                    break
            keep = [t for t in keep if t["timestamp"] >= cutoff]
            f.write_text(json.dumps({"user": u, **info, "trades": keep, "pages": pages}))
            print(f"{i}/{len(users)} {info['name'][:20]:20s} {len(keep):6d} temperature trades ({pages} pages)", flush=True)

        # resolutions for every traded market
        conds = sorted({t["condition_id"] for f in OUT.glob("0x*.json")
                        for t in json.loads(f.read_text())["trades"]})
        res_f = OUT / "resolutions.json"
        res = json.loads(res_f.read_text()) if res_f.exists() else {}
        todo = [x for x in conds if x not in res]
        print(f"resolving {len(todo)} markets", flush=True)
        for i in range(0, len(todo), 50):
            batch = todo[i:i + 50]
            ms = get(c, f"{G}/markets", [("condition_ids", x) for x in batch] + [("limit", 100), ("closed", "true")])
            for m in ms:
                try:
                    prices = [float(x) for x in json.loads(m.get("outcomePrices") or "[]")]
                    toks = json.loads(m.get("clobTokenIds") or "[]")
                except ValueError:
                    continue
                if m.get("closed") and prices and max(prices) >= 0.99:
                    res[m["conditionId"]] = {"payout": dict(zip(toks, prices)), "question": m.get("question"),
                                             "end": m.get("endDate")}
            res_f.write_text(json.dumps(res))
        print(f"resolved {len(res)} markets", flush=True)


SLUG_RE = re.compile(r"^(highest|lowest)-temperature-in-(.+?)-on-([a-z]+)-(\d{1,2})")


def band(p):
    for hi, lbl in ((0.03, "a <3c"), (0.10, "b 3-10c"), (0.30, "c 10-30c"), (0.50, "d 30-50c"),
                    (0.70, "e 50-70c"), (0.90, "f 70-90c"), (0.97, "g 90-97c"), (2, "h 97c+")):
        if p < hi:
            return lbl


def wallet_stats(doc, res):
    per_market = defaultdict(lambda: {"cash": 0.0, "shares": defaultdict(float), "buys": [], "sold": 0.0,
                                      "bought": 0.0, "slug": "", "end": None})
    for t in doc["trades"]:
        m = per_market[t["condition_id"]]
        m["slug"] = t["event_slug"]
        amt = t["size"] * t["price"]
        if t["side"] == "BUY":
            m["cash"] -= amt; m["shares"][t["token_id"]] += t["size"]; m["bought"] += amt
            m["buys"].append(t)
        else:
            m["cash"] += amt; m["shares"][t["token_id"]] -= t["size"]; m["sold"] += amt
    markets = []
    for cid, m in per_market.items():
        r = res.get(cid)
        if not r or m["bought"] <= 0:
            continue
        payout = sum(sh * r["payout"].get(tok, 0.0) for tok, sh in m["shares"].items())
        pnl = m["cash"] + payout
        markets.append((cid, m, pnl, r))
    if not markets:
        return None
    bought = sum(m["bought"] for _, m, _, _ in markets)
    pnl = sum(p for _, _, p, _ in markets)
    sold = sum(m["sold"] for _, m, _, _ in markets)
    # per-buy attribution by side/price band, valued at resolution (hold-to-expiry view)
    bands = defaultdict(lambda: [0, 0.0, 0.0, 0])
    leads = []
    for cid, m, _, r in markets:
        end = datetime.fromisoformat(r["end"].replace("Z", "+00:00")) if r.get("end") else None
        for b in m["buys"]:
            val = r["payout"].get(b["token_id"], 0.0)
            k = f"{b['outcome']:3s} {band(b['price'])}"
            x = bands[k]
            x[0] += 1; x[1] += b["size"] * (val - b["price"]); x[2] += b["size"] * b["price"]; x[3] += val > 0.5
            if end:
                leads.append((end.timestamp() - b["timestamp"]) / 3600)
    leads.sort()
    cities = Counter((SLUG_RE.match(m["slug"]) or [None, None, "?"])[2] for _, m, _, _ in markets)
    yes_cost = sum(b["size"] * b["price"] for _, m, _, _ in markets for b in m["buys"] if b["outcome"] == "Yes")
    return {"name": doc["name"], "user": doc["user"], "boards": doc["boards"], "markets": len(markets),
            "bought": bought, "sold": sold, "pnl": pnl, "roi": pnl / bought,
            "win_markets": sum(p > 0 for _, _, p, _ in markets) / len(markets),
            "yes_share": yes_cost / bought, "sell_ratio": sold / bought,
            "lead_p25": leads[len(leads) // 4] if leads else None,
            "lead_med": leads[len(leads) // 2] if leads else None,
            "cities": cities.most_common(5), "n_cities": len(cities),
            "lows": sum(m["slug"].startswith("lowest") for _, m, _, _ in markets),
            "bands": {k: v for k, v in sorted(bands.items())}}


def analyze() -> None:
    res = json.loads((OUT / "resolutions.json").read_text())
    stats = []
    for f in sorted(OUT.glob("0x*.json")):
        s = wallet_stats(json.loads(f.read_text()), res)
        if s and s["markets"] >= 20:
            stats.append(s)
    stats.sort(key=lambda s: s["pnl"], reverse=True)
    (OUT / "analysis.json").write_text(json.dumps(stats))
    print(f"{'wallet':18s} {'mkts':>5s} {'bought$':>9s} {'P&L$':>9s} {'ROI':>6s} {'win':>4s} {'YES':>4s} "
          f"{'sell':>5s} {'lead_h':>6s} {'cities':>6s}")
    for s in stats:
        print(f"{s['name'][:18]:18s} {s['markets']:5d} {s['bought']:9,.0f} {s['pnl']:+9,.0f} {100*s['roi']:+5.1f}% "
              f"{100*s['win_markets']:3.0f}% {100*s['yes_share']:3.0f}% {s['sell_ratio']:5.2f} "
              f"{s['lead_med'] or 0:6.0f} {s['n_cities']:6d}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["collect", "analyze"])
    ap.add_argument("--days", type=int, default=45)
    a = ap.parse_args()
    collect(a.days) if a.cmd == "collect" else analyze()
