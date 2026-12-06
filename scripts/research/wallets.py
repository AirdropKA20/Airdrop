"""Download daily-temperature positions of top Polymarket weather wallets.

    python -m scripts.research.wallets collect     # -> data/research/wallets/*.json
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import httpx

D = "https://data-api.polymarket.com/v2"
OUT = Path(__file__).resolve().parents[2] / "data" / "research" / "wallets"
KEEP = ("highest-temperature-in-", "lowest-temperature-in-")
FIELDS = ("token_id", "condition_id", "avg_price", "total_size", "total_cost_usdc", "current_price",
          "realized_pnl", "unrealized_pnl", "total_pnl", "status", "title", "event_slug",
          "group_item_title", "outcome", "outcome_index", "end_date", "first_entry_at", "last_event_at")


def get(c: httpx.Client, path: str, params: dict) -> dict:
    for attempt in range(8):
        try:
            r = c.get(D + path, params=params)
        except httpx.HTTPError:
            time.sleep(2 ** attempt)
            continue
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(min(2 ** attempt, 30))
            continue
        r.raise_for_status()
        time.sleep(0.25)
        return r.json()
    raise RuntimeError(path)


def leaderboard(c, period: str, n: int) -> list[dict]:
    rows, cur = [], None
    while len(rows) < n:
        p = {"category": "WEATHER", "timePeriod": period, "orderBy": "PNL", "limit": 50}
        if cur:
            p["cursor"] = cur
        d = get(c, "/leaderboard", p)
        rows += d["data"]
        cur = d["pagination"].get("next_cursor")
        if not d["pagination"].get("has_more"):
            break
    return rows[:n]


def positions(c, user: str, status: str | None, max_pages: int = 40) -> list[dict]:
    out, cur = [], None
    for _ in range(max_pages):
        p = {"user": user, "limit": 500}
        if status:
            p["status"] = status
        if cur:
            p["cursor"] = cur
        d = get(c, "/positions", p)
        for r in d["data"]:
            if (r.get("event_slug") or "").startswith(KEEP):
                out.append({k: r.get(k) for k in FIELDS})
        cur = d["pagination"].get("next_cursor")
        if not d["pagination"].get("has_more"):
            break
    return out


def collect() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    with httpx.Client(timeout=60) as c:
        boards = {p: leaderboard(c, p, n) for p, n in (("ALL", 60), ("MONTH", 50), ("WEEK", 30))}
        (OUT.parent / "leaderboard.json").write_text(json.dumps(boards))
        users = {}
        for p, rows in boards.items():
            for r in rows:
                users.setdefault(r["user_id"], r["user_name"])
        print(f"{len(users)} wallets", flush=True)
        for i, (u, name) in enumerate(users.items(), 1):
            f = OUT / f"{u}.json"
            if f.exists():
                continue
            pos = positions(c, u, "CLOSED") + positions(c, u, None)
            f.write_text(json.dumps({"user": u, "name": name, "positions": pos}))
            print(f"{i}/{len(users)} {name[:20]:20s} {len(pos)} temperature positions", flush=True)


if __name__ == "__main__":
    if sys.argv[1:] == ["collect"]:
        collect()


# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------
import re
from collections import Counter, defaultdict
from datetime import date, datetime, timezone

MONTHS = {m: i for i, m in enumerate(["january", "february", "march", "april", "may", "june", "july",
                                      "august", "september", "october", "november", "december"], 1)}
SLUG_RE = re.compile(r"^(highest|lowest)-temperature-in-(.+?)-on-([a-z]+)-(\d{1,2})(?:-(\d{4}))?")


def parse_slug(slug: str):
    m = SLUG_RE.match(slug or "")
    if not m:
        return None
    kind, city, mon, day, year = m.groups()
    return kind, city, mon, int(day), int(year) if year else None


def price_band(p: float) -> str:
    for hi, lbl in ((0.02, "<2c"), (0.10, "2-10c"), (0.30, "10-30c"), (0.50, "30-50c"),
                    (0.70, "50-70c"), (0.90, "70-90c"), (0.97, "90-97c"), (1.01, "97c+")):
        if p < hi:
            return lbl
    return "97c+"


def summarize_wallet(doc: dict) -> dict:
    rows = [p for p in doc["positions"] if (p.get("total_cost_usdc") or 0) > 0]
    seen, uniq = set(), []
    for p in rows:  # CLOSED and default listings can overlap
        k = (p["token_id"], p["status"])
        if p["token_id"] in seen:
            continue
        seen.add(p["token_id"])
        uniq.append(p)
    rows = uniq
    if not rows:
        return {}
    cost = sum(p["total_cost_usdc"] for p in rows)
    pnl = sum(p["total_pnl"] or 0 for p in rows)
    by_band = defaultdict(lambda: [0, 0.0, 0.0, 0])
    for p in rows:
        k = f"{p['outcome']:3s} {price_band(p['avg_price'] or 0)}"
        b = by_band[k]
        b[0] += 1; b[1] += p["total_pnl"] or 0; b[2] += p["total_cost_usdc"]; b[3] += (p["total_pnl"] or 0) > 0
    # timing: hours from first entry to the market's end_date (noon UTC of event day)
    leads = []
    for p in rows:
        if p.get("first_entry_at") and p.get("end_date"):
            try:
                end = datetime.fromisoformat(p["end_date"][:10]).replace(hour=12, tzinfo=timezone.utc)
            except ValueError:
                continue
            leads.append((end.timestamp() - p["first_entry_at"]) / 3600)
    leads.sort()
    traded_out = sum(1 for p in rows if (p.get("realized_pnl") or 0) != 0 and p["status"] == "OPEN")
    cities = Counter(parse_slug(p["event_slug"])[1] for p in rows if parse_slug(p["event_slug"]))
    yes_share = sum(p["total_cost_usdc"] for p in rows if p["outcome"] == "Yes") / cost
    sizes = sorted(p["total_cost_usdc"] for p in rows)
    return {
        "name": doc["name"], "user": doc["user"], "n": len(rows), "cost": cost, "pnl": pnl,
        "roi": pnl / cost, "win": sum((p["total_pnl"] or 0) > 0 for p in rows) / len(rows),
        "yes_share": yes_share, "median_lead_h": leads[len(leads) // 2] if leads else None,
        "median_size": sizes[len(sizes) // 2], "cities": cities.most_common(6),
        "bands": dict(by_band), "lows": sum(1 for p in rows if p["event_slug"].startswith("lowest")),
    }


def analyze() -> None:
    out = []
    for f in sorted(OUT.glob("0x*.json")):
        s = summarize_wallet(json.loads(f.read_text()))
        if s and s["n"] >= 30:
            out.append(s)
    out.sort(key=lambda s: s["pnl"], reverse=True)
    (OUT.parent / "summary.json").write_text(json.dumps(out, default=str))
    print(f"{'wallet':20s} {'pos':>6s} {'staked':>11s} {'P&L':>10s} {'ROI':>6s} {'win':>5s} {'YES$':>5s} "
          f"{'lead_h':>6s} {'med$':>6s}  top cities")
    for s in out:
        print(f"{s['name'][:20]:20s} {s['n']:6d} {s['cost']:11,.0f} {s['pnl']:+10,.0f} {100*s['roi']:+5.1f}% "
              f"{100*s['win']:4.0f}% {100*s['yes_share']:4.0f}% {s['median_lead_h'] or 0:6.0f} {s['median_size']:6.0f}  "
              + ", ".join(c for c, _ in s["cities"][:4]))


if __name__ == "__main__" and sys.argv[1:] == ["analyze"]:
    analyze()
