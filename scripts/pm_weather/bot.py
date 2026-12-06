"""Polymarket daily-high weather bot (paper by default, --live to place real orders).

Every --interval seconds:
  1. load the two latest NBM NBE bulletins (forecast + previous run for the revision signal)
  2. for each US city and the next 3 target days, read every bucket's live order book
  3. score each YES/NO entry whose best ask is inside the entry band with the setup in
     best_setup.json (edge, lead time, NBM spread, 3h momentum, top pick, revision)
  4. buy $STAKE on the first qualifying entry per event; immediately rest a limit SELL
     at the take-profit price ($2-3 profit); optional stop-loss; else hold to resolution

    python -m scripts.pm_weather.bot                 # paper trading, loop
    python -m scripts.pm_weather.bot --once          # one scan, print signals
    python -m scripts.pm_weather.bot --live          # REAL orders (needs env, see README)

State: data/pm_weather/bot_state.json   Log: data/pm_weather/bot_log.jsonl
"""
from __future__ import annotations

import argparse
import json
import os
import time
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from .collect_nbm import CYCLES, parse_nbe
from .common import CITIES, CLOB, DATA, GAMMA, NBM_S3, event_slug, get_json, parse_bucket, taker_fee
from .model import bias_from_residuals, bucket_prob, sigma_for

SETUP_FILE = Path(__file__).with_name("best_setup.json")
STATE = DATA / "bot_state.json"
LOG = DATA / "bot_log.jsonl"
LEADS = {"0-12h": (0, 12), "12-24h": (12, 24), "24-48h": (24, 48), "0-24h": (0, 24),
         "12h+": (12, 99), "24h+": (24, 99), "any": (0, 99)}


def log(rec: dict):
    rec = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), **rec}
    print(json.dumps(rec), flush=True)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a") as f:
        f.write(json.dumps(rec) + "\n")


# ------------------------------------------------------------------ NBM
_nbm_cache: dict[datetime, dict] = {}


def nbm_run(init: datetime) -> dict | None:
    if init in _nbm_cache:
        return _nbm_cache[init]
    p = DATA / "nbm" / f"{init:%Y%m%d%H}.json"
    if p.exists():
        res = json.loads(p.read_text())
    else:
        url = f"{NBM_S3}/blend.{init:%Y%m%d}/{init:%H}/text/blend_nbetx.t{init:%H}z"
        try:
            with urllib.request.urlopen(url, timeout=120) as r:
                res = parse_nbe((b.decode("ascii", "replace") for b in r), {s for s, _ in CITIES.values()}, init)
        except Exception:
            return None
        if not res:
            return None
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(res))
    _nbm_cache[init] = res
    return res


def latest_runs(now: datetime, n: int = 2) -> list[tuple[datetime, dict]]:
    """Newest n NBE runs that are published (newest first)."""
    out, t = [], now.replace(minute=0, second=0, microsecond=0)
    for _ in range(48):
        if t.hour in CYCLES and now - t >= timedelta(minutes=80):
            r = nbm_run(t)
            if r:
                out.append((t, r))
                if len(out) == n:
                    break
        t -= timedelta(hours=1)
    return out


def fc(run: dict, station: str, day: str):
    for d, txn, xnd, _ in run.get(station, []):
        if d == day:
            return txn, xnd
    return None


def station_bias(station: str, city: str, today: date, window: int) -> float:
    """Walk-forward bias = mean(actual - NBM) over recent settled days (closed buckets only)."""
    cache = DATA / "bias_cache.json"
    data = json.loads(cache.read_text()) if cache.exists() else {}
    res = []
    for k in range(2, window + 1):
        d = today - timedelta(days=k)
        key = f"{city}:{d.isoformat()}"
        if key not in data:
            data[key] = None
            evs = get_json(f"{GAMMA}/events?slug={event_slug(city, d)}")
            init = datetime(d.year, d.month, d.day, tzinfo=timezone.utc) - timedelta(hours=5)  # 19Z of D-1
            run = nbm_run(init)
            if evs and evs[0].get("closed") and run:
                for m in evs[0]["markets"]:
                    pr = json.loads(m.get("outcomePrices") or "[]")
                    iv = parse_bucket(m.get("groupItemTitle") or "")
                    f = fc(run, station, d.isoformat())
                    if pr and float(pr[0]) > 0.5 and iv and None not in iv and f:
                        data[key] = max(-10.0, min(10.0, (iv[0] + iv[1]) / 2 - f[0]))
        if data[key] is not None:
            res.append(data[key])
    cache.write_text(json.dumps(data))
    return bias_from_residuals(res)


# ------------------------------------------------------------------ market data
def book(token: str):
    b = get_json(f"{CLOB}/book?token_id={token}") or {}
    bids = [float(x["price"]) for x in b.get("bids", []) if float(x["size"]) > 0]
    asks = [float(x["price"]) for x in b.get("asks", []) if float(x["size"]) > 0]
    return (max(bids) if bids else None), (min(asks) if asks else None)


def recent_moves(token: str, hours: float = 6):
    """Number of price changes in the last `hours` (liquidity check, as in the backtest)."""
    now = int(time.time())
    h = get_json(f"{CLOB}/prices-history?market={token}&startTs={now - int(hours * 3600)}&endTs={now}&fidelity=10") or {}
    ps = [x["p"] for x in h.get("history", [])]
    return sum(1 for a, b in zip(ps, ps[1:]) if a != b)


def price_ago(token: str, hours: float):
    now = int(time.time())
    h = get_json(f"{CLOB}/prices-history?market={token}&startTs={now - int(hours * 3600) - 3600}"
                 f"&endTs={now - int(hours * 3600)}&fidelity=10") or {}
    pts = h.get("history", [])
    return pts[-1]["p"] if pts else None


# ------------------------------------------------------------------ trading
class Exec:
    def __init__(self, live: bool):
        self.live = live
        self.client = None
        if live:
            from py_clob_client.client import ClobClient  # pip install py-clob-client
            self.client = ClobClient(CLOB, chain_id=137, key=os.environ["PM_PRIVATE_KEY"],
                                     signature_type=int(os.environ.get("PM_SIGNATURE_TYPE", "1")),
                                     funder=os.environ.get("PM_FUNDER"))
            self.client.set_api_creds(self.client.create_or_derive_api_creds())

    def order(self, token: str, side: str, price: float, size: float, kind: str = "GTC"):
        if not self.live:
            return {"paper": True}
        from py_clob_client.clob_types import OrderArgs, OrderType
        o = self.client.create_order(OrderArgs(token_id=token, price=round(price, 3), size=round(size, 2), side=side))
        return self.client.post_order(o, getattr(OrderType, kind))

    def cancel(self, order_id: str | None):
        if self.live and order_id:
            self.client.cancel(order_id)


def load_state():
    return json.loads(STATE.read_text()) if STATE.exists() else {"positions": {}, "closed": []}


def save_state(s):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(s, indent=1))


def manage(state, ex: Exec, setup):
    """Take-profit / stop-loss / resolution for open positions."""
    for key, p in list(state["positions"].items()):
        bid, _ = book(p["token"])
        evs = get_json(f"{GAMMA}/events?slug={p['slug']}")
        m = next((m for m in (evs[0]["markets"] if evs else []) if p["token"] in m["clobTokenIds"]), None)
        if m and m.get("closed"):
            prices = json.loads(m["outcomePrices"])
            won = float(prices[0 if p["side"] == "yes" else 1]) > 0.5
            pnl = (p["shares"] if won else 0) - p["cost_total"]
            state["closed"].append({**p, "exit": "resolution", "pnl": pnl})
            del state["positions"][key]
            log({"event": "resolved", "key": key, "won": won, "pnl": round(pnl, 2)})
            continue
        if bid is None:
            continue
        value = bid * p["shares"] - p["cost_total"] - taker_fee(p["shares"], bid)
        tp_hit = p.get("tp_price") and bid >= p["tp_price"]
        sl = setup.get("sl")
        if tp_hit or (sl and value <= -sl):
            reason = "take_profit" if tp_hit else "stop_loss"
            if ex.live and reason == "stop_loss":
                ex.cancel(p.get("tp_order"))
                ex.order(p["token"], "SELL", bid, p["shares"], "FAK")
            pnl = (p["tp_price"] * p["shares"] - p["cost_total"]) if tp_hit else value
            state["closed"].append({**p, "exit": reason, "pnl": pnl})
            del state["positions"][key]
            log({"event": reason, "key": key, "bid": bid, "pnl": round(pnl, 2)})


def scan(state, ex: Exec, setup, stake: float, band, dry: bool = False):
    now = datetime.now(timezone.utc)
    runs = latest_runs(now)
    if not runs:
        log({"event": "no_nbm"})
        return
    (init, run), prev = runs[0], (runs[1][1] if len(runs) > 1 else None)
    a, b = setup.get("sigma_a"), setup.get("sigma_b")
    lead_lo, lead_hi = LEADS[setup["lead"]]
    signals = []
    for city, (st, tzname) in CITIES.items():
        tz = ZoneInfo(tzname)
        today = now.astimezone(tz).date()
        bias = station_bias(st, city, today, setup.get("bias_window", 30)) if setup.get("use_bias", True) else 0.0
        for k in range(3):
            d = today + timedelta(days=k)
            day_end = datetime(d.year, d.month, d.day, tzinfo=tz) + timedelta(days=1)
            lead_h = (day_end - now).total_seconds() / 3600
            if not (lead_lo <= lead_h < lead_hi):
                continue
            f = fc(run, st, d.isoformat())
            if not f:
                continue
            slug = event_slug(city, d)
            if any(p["slug"] == slug for p in state["positions"].values()):
                continue  # one position per event
            evs = get_json(f"{GAMMA}/events?slug={slug}")
            if not evs or evs[0].get("closed"):
                continue
            xnd = f[1]
            if xnd > setup["max_xnd"]:
                continue
            sg = (lambda x: sigma_for(x, a, b)) if a is not None else sigma_for
            mu, sig = f[0] + bias, sg(xnd)
            fp = fc(prev, st, d.isoformat()) if prev else None
            mkts = [(m, parse_bucket(m.get("groupItemTitle") or "")) for m in evs[0]["markets"] if not m.get("closed")]
            mkts = [(m, iv) for m, iv in mkts if iv]
            probs = [bucket_prob(iv[0], iv[1], mu, sig) for _, iv in mkts]
            top = max(range(len(probs)), key=probs.__getitem__) if probs else -1
            for i, (m, iv) in enumerate(mkts):
                toks = json.loads(m["clobTokenIds"])
                for side in ("yes", "no"):
                    if setup["side"] != "both" and side != setup["side"]:
                        continue
                    token = toks[0] if side == "yes" else toks[1]
                    bid, ask = book(token)
                    if ask is None or not (band[0] <= ask <= band[1]):
                        continue
                    if bid is None or ask - bid > setup.get("max_spread", 0.03):
                        continue  # thin book: the backtest edge assumed ~1-2c from mid
                    pm = probs[i] if side == "yes" else 1 - probs[i]
                    shares = stake / ask
                    edge = pm - ask - taker_fee(shares, ask) / shares
                    if edge < setup["min_edge"]:
                        continue
                    if setup.get("top_only") and side == "yes" and i != top:
                        continue
                    if setup.get("revision") == "with":
                        pprev = bucket_prob(iv[0], iv[1], fp[0] + bias, sg(fp[1])) if fp else probs[i]
                        dp = (probs[i] - pprev) * (1 if side == "yes" else -1)
                        if dp < 0.03:
                            continue
                    if setup.get("momentum") == "with":
                        p3 = price_ago(toks[0], 3)
                        if p3 is not None:
                            q3 = p3 if side == "yes" else 1 - p3
                            if (ask - 0.01) - q3 < 0:  # ask ~ mid + 1c
                                continue
                    if recent_moves(toks[0]) < setup.get("min_moves_6h", 3):
                        continue  # stale / placeholder quote
                    signals.append(dict(city=city, slug=slug, day=d.isoformat(), bucket=m.get("groupItemTitle"),
                                        side=side, token=token, ask=ask, model_p=round(pm, 3), edge=round(edge, 3),
                                        mu=round(mu, 1), sigma=round(sig, 2), lead_h=round(lead_h, 1),
                                        nbm=f"{init:%Y-%m-%d %HZ}"))
    # best edge per event
    best: dict[str, dict] = {}
    for s in signals:
        if s["slug"] not in best or s["edge"] > best[s["slug"]]["edge"]:
            best[s["slug"]] = s
    for s in best.values():
        log({"event": "signal", **s})
        if dry or len(state["positions"]) >= setup.get("max_open", 20):
            continue
        shares = round(stake / s["ask"], 2)
        r = ex.order(s["token"], "BUY", s["ask"], shares, "FAK")
        tp = setup.get("tp")
        tp_price = round(min(0.99, (stake + tp) / shares + 0.0005), 3) if tp else None
        tp_order = None
        if tp_price and ex.live:
            tp_order = (ex.order(s["token"], "SELL", tp_price, shares, "GTC") or {}).get("orderID")
        key = f"{s['slug']}|{s['bucket']}|{s['side']}"
        state["positions"][key] = {**s, "shares": shares, "cost_total": stake + taker_fee(shares, s["ask"]),
                                   "tp_price": tp_price, "tp_order": tp_order, "entry_resp": str(r)[:200]}
        log({"event": "entry", "key": key, "ask": s["ask"], "shares": shares, "tp_price": tp_price,
             "live": ex.live})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="place REAL orders (default: paper)")
    ap.add_argument("--once", action="store_true", help="one scan, print signals, no trades")
    ap.add_argument("--interval", type=int, default=600)
    ap.add_argument("--stake", type=float, default=5.0)
    ap.add_argument("--band", default="0.46,0.56")
    a = ap.parse_args()
    setup = json.loads(SETUP_FILE.read_text())
    band = tuple(float(x) for x in a.band.split(","))
    ex = Exec(a.live)
    log({"event": "start", "live": a.live, "setup": setup})
    while True:
        state = load_state()
        try:
            manage(state, ex, setup)
            scan(state, ex, setup, a.stake, band, dry=a.once)
        except Exception as e:  # keep the loop alive
            log({"event": "error", "error": repr(e)})
        save_state(state)
        if a.once:
            return
        time.sleep(a.interval)


if __name__ == "__main__":
    main()
