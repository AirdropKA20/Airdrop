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
import math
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
STOP_FILE = DATA / "STOP"  # create this file to stop new entries (kill switch)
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
def _env_file():
    """Load KEY=VALUE lines from .env (repo root) without overriding the real environment."""
    f = Path(__file__).resolve().parents[2] / ".env"
    if f.exists():
        for line in f.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def geoblock() -> dict:
    """Polymarket's own check of whether this machine's IP may trade."""
    return get_json("https://polymarket.com/api/geoblock") or {}


class Exec:
    """Order execution. Paper mode never touches the network for orders."""

    def __init__(self, live: bool):
        self.live = live
        self.client = None
        if live:
            from py_clob_client.client import ClobClient  # pip install py-clob-client
            key = os.environ.get("PM_PRIVATE_KEY")
            if not key:
                raise SystemExit("PM_PRIVATE_KEY is not set (put it in .env, see scripts/pm_weather/DEPLOY.md)")
            self.client = ClobClient(CLOB, chain_id=137, key=key,
                                     signature_type=int(os.environ.get("PM_SIGNATURE_TYPE", "1")),
                                     funder=os.environ.get("PM_FUNDER") or None)
            self.client.set_api_creds(self.client.create_or_derive_api_creds())

    def usdc_balance(self) -> float | None:
        if not self.live:
            return None
        from py_clob_client.clob_types import AssetType, BalanceAllowanceParams
        r = self.client.get_balance_allowance(BalanceAllowanceParams(asset_type=AssetType.COLLATERAL))
        return int(r.get("balance", 0)) / 1e6  # USDC has 6 decimals

    def tick(self, token: str) -> float:
        if not self.live:
            return 0.001
        return float(self.client.get_tick_size(token))

    def buy(self, token: str, price: float, usd: float) -> tuple[float, float] | None:
        """Fill-and-kill BUY at <= price for ~usd. Returns (shares, usdc_spent) actually filled."""
        shares = int(usd / price * 100) / 100
        if not self.live:
            return shares, round(shares * price, 4)
        from py_clob_client.clob_types import OrderArgs, OrderType
        o = self.client.create_order(OrderArgs(token_id=token, price=price, size=shares, side="BUY"))
        r = self.client.post_order(o, OrderType.FAK) or {}
        log({"event": "order_resp", "side": "BUY", "resp": r})
        if not r.get("success"):
            return None
        got, spent = float(r.get("takingAmount") or 0), float(r.get("makingAmount") or 0)
        if got <= 0:
            return None
        return got, spent

    def sell_limit(self, token: str, price: float, shares: float) -> str | None:
        if not self.live:
            return None
        from py_clob_client.clob_types import OrderArgs, OrderType
        size = int(shares * 100) / 100
        o = self.client.create_order(OrderArgs(token_id=token, price=price, size=size, side="SELL"))
        r = self.client.post_order(o, OrderType.GTC) or {}
        log({"event": "order_resp", "side": "SELL", "resp": r})
        return r.get("orderID") if r.get("success") else None

    def sell_now(self, token: str, price: float, shares: float):
        if self.live:
            from py_clob_client.clob_types import OrderArgs, OrderType
            o = self.client.create_order(OrderArgs(token_id=token, price=price, size=int(shares * 100) / 100,
                                                   side="SELL"))
            log({"event": "order_resp", "side": "SELL_NOW", "resp": self.client.post_order(o, OrderType.FAK)})

    def order_filled(self, order_id: str | None) -> bool | None:
        """True if the resting order fully matched, False if live/partial, None if unknown."""
        if not self.live or not order_id:
            return None
        o = self.client.get_order(order_id) or {}
        st = str(o.get("status", "")).upper()
        if st == "MATCHED":
            return True
        try:
            return float(o.get("size_matched", 0)) >= float(o.get("original_size", 1)) - 1e-6
        except (TypeError, ValueError):
            return False

    def cancel(self, order_id: str | None):
        if self.live and order_id:
            self.client.cancel(order_id)


def load_state():
    return json.loads(STATE.read_text()) if STATE.exists() else {"positions": {}, "closed": []}


def save_state(s):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(s, indent=1))
    tmp.replace(STATE)


def today_stats(state) -> tuple[int, float]:
    """(entries opened today UTC, realised P&L of positions closed today UTC)."""
    d = datetime.now(timezone.utc).date().isoformat()
    opened = sum(1 for p in list(state["positions"].values()) + state["closed"] if p.get("opened", "")[:10] == d)
    pnl = sum(p.get("pnl", 0) for p in state["closed"] if p.get("closed_at", "")[:10] == d)
    return opened, pnl


def _close(state, key, reason, pnl, **extra):
    p = state["positions"].pop(key)
    state["closed"].append({**p, "exit": reason, "pnl": pnl,
                            "closed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), **extra})
    log({"event": reason, "key": key, "pnl": round(pnl, 2), **extra})


def manage(state, ex: Exec, setup):
    """Take-profit / stop-loss / resolution for open positions."""
    for key, p in list(state["positions"].items()):
        evs = get_json(f"{GAMMA}/events?slug={p['slug']}")
        m = next((m for m in (evs[0]["markets"] if evs else []) if p["token"] in m["clobTokenIds"]), None)
        # 1) take-profit order filled?
        if ex.live:
            if ex.order_filled(p.get("tp_order")):
                _close(state, key, "take_profit", p["tp_price"] * p["shares"] - p["cost_total"])
                continue
        # 2) market resolved?
        if m and m.get("closed"):
            prices = json.loads(m["outcomePrices"])
            won = float(prices[0 if p["side"] == "yes" else 1]) > 0.5
            ex.cancel(p.get("tp_order"))
            _close(state, key, "resolved", (p["shares"] if won else 0) - p["cost_total"], won=won,
                   note="winning shares: redeem/claim on polymarket.com" if won and ex.live else "")
            continue
        bid, _ = book(p["token"])
        if bid is None:
            continue
        # 3) paper take-profit: someone would have bought at our resting price
        if not ex.live and p.get("tp_price") and bid >= p["tp_price"]:
            _close(state, key, "take_profit", p["tp_price"] * p["shares"] - p["cost_total"])
            continue
        # 4) stop-loss
        sl = setup.get("sl")
        value = bid * p["shares"] - p["cost_total"] - taker_fee(p["shares"], bid)
        if sl and value <= -sl:
            ex.cancel(p.get("tp_order"))
            ex.sell_now(p["token"], bid, p["shares"])
            _close(state, key, "stop_loss", value, bid=bid)


def scan(state, ex: Exec, setup, stake: float, band, limits: dict, dry: bool = False):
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
    for s in sorted(best.values(), key=lambda x: -x["edge"]):
        log({"event": "signal", **s})
        if dry:
            continue
        if STOP_FILE.exists():
            log({"event": "skip", "reason": f"kill switch {STOP_FILE} exists"})
            return
        opened, pnl_today = today_stats(state)
        if len(state["positions"]) >= setup.get("max_open", 20):
            log({"event": "skip", "reason": "max_open"}); return
        if opened >= limits["max_trades_per_day"]:
            log({"event": "skip", "reason": "max_trades_per_day"}); return
        if pnl_today <= -limits["max_daily_loss"]:
            log({"event": "skip", "reason": "max_daily_loss", "pnl_today": round(pnl_today, 2)}); return
        if ex.live:
            bal = ex.usdc_balance()
            if bal is None or bal < stake * 1.02:
                log({"event": "skip", "reason": "low_balance", "usdc": bal}); return
        fill = ex.buy(s["token"], s["ask"], stake)
        if not fill:
            log({"event": "no_fill", "slug": s["slug"], "ask": s["ask"]})
            continue
        shares, spent = fill
        cost_total = spent + taker_fee(shares, spent / shares)
        tp, tp_price, tp_order = setup.get("tp"), None, None
        if tp:
            t = ex.tick(s["token"])
            raw = (cost_total + tp) / shares
            tp_price = min(1 - t, math.ceil(raw / t - 1e-9) * t)
            tp_price = round(tp_price, 4)
            if ex.live:
                time.sleep(2)  # let the fill settle before listing the shares
                tp_order = ex.sell_limit(s["token"], tp_price, shares)
                if not tp_order:
                    log({"event": "warn", "msg": "take-profit order not placed; will retry next loop", "slug": s["slug"]})
        key = f"{s['slug']}|{s['bucket']}|{s['side']}"
        state["positions"][key] = {**s, "shares": shares, "cost_total": round(cost_total, 4),
                                   "tp_price": tp_price, "tp_order": tp_order,
                                   "opened": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        save_state(state)
        log({"event": "entry", "key": key, "price": round(spent / shares, 4), "shares": shares,
             "usdc": round(spent, 2), "tp_price": tp_price, "live": ex.live})


def retry_missing_tp(state, ex: Exec):
    for key, p in state["positions"].items():
        if ex.live and p.get("tp_price") and not p.get("tp_order"):
            p["tp_order"] = ex.sell_limit(p["token"], p["tp_price"], p["shares"])


def check(live: bool):
    """Preflight: network, location, forecasts, markets, and (live) wallet + balance."""
    ok = True
    g = geoblock()
    print(f"geoblock: {g or 'no answer (could not reach polymarket.com; orders will fail if this region is blocked)'}")
    if g.get("blocked"):
        print("  !! Polymarket blocks trading from this IP/region. Live orders will be rejected.")
        ok = False
    runs = latest_runs(datetime.now(timezone.utc), 1)
    print(f"NBM forecast: {'latest run ' + runs[0][0].strftime('%Y-%m-%d %HZ') if runs else 'NOT reachable'}")
    ok &= bool(runs)
    ev = get_json(f"{GAMMA}/events?slug={event_slug('nyc', date.today() + timedelta(days=1))}")
    print(f"Polymarket markets: {'ok' if ev else 'NOT reachable'}")
    ok &= bool(ev)
    if live:
        try:
            ex = Exec(True)
            print(f"wallet: API key derived; funder {os.environ.get('PM_FUNDER') or '(signer address)'}; "
                  f"signature type {os.environ.get('PM_SIGNATURE_TYPE', '1')}")
            bal = ex.usdc_balance()
            print(f"USDC available to trade: ${bal:.2f}")
            if bal < 5:
                print("  !! Deposit at least $5 USDC (recommended $60+: ~12 open positions at $5)")
                ok = False
        except SystemExit as e:
            print(f"wallet: {e}"); ok = False
        except Exception as e:
            print(f"wallet: FAILED {e!r}"); ok = False
    print("READY" if ok else "NOT READY")
    return ok


def main():
    _env_file()
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="place REAL orders (default: paper)")
    ap.add_argument("--once", action="store_true", help="one scan, print signals, no trades")
    ap.add_argument("--check", action="store_true", help="preflight check only (add --live to test the wallet)")
    ap.add_argument("--interval", type=int, default=600)
    ap.add_argument("--stake", type=float, default=float(os.environ.get("PM_STAKE", 5.0)))
    ap.add_argument("--band", default="0.46,0.56")
    ap.add_argument("--max-trades-per-day", type=int, default=int(os.environ.get("PM_MAX_TRADES_PER_DAY", 5)))
    ap.add_argument("--max-daily-loss", type=float, default=float(os.environ.get("PM_MAX_DAILY_LOSS", 15)))
    a = ap.parse_args()
    if a.check:
        raise SystemExit(0 if check(a.live) else 1)
    setup = json.loads(SETUP_FILE.read_text())
    band = tuple(float(x) for x in a.band.split(","))
    limits = {"max_trades_per_day": a.max_trades_per_day, "max_daily_loss": a.max_daily_loss}
    if a.live and not a.once:
        g = geoblock()
        if g.get("blocked"):
            raise SystemExit(f"Polymarket blocks trading from this location: {g}")
    ex = Exec(a.live and not a.once)
    log({"event": "start", "live": ex.live, "stake": a.stake, "limits": limits, "setup": setup})
    while True:
        state = load_state()
        try:
            manage(state, ex, setup)
            retry_missing_tp(state, ex)
            scan(state, ex, setup, a.stake, band, limits, dry=a.once)
        except Exception as e:  # keep the loop alive
            log({"event": "error", "error": repr(e)})
        save_state(state)
        if a.once:
            return
        time.sleep(a.interval)


if __name__ == "__main__":
    main()
