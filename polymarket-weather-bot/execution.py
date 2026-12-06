"""Execution engine: paper wallet ($40 virtual) or live Polymarket orders, plus position management.

Every entry rests a limit SELL at the take-profit price; otherwise the position is held
to settlement. Shadow books record what each edge threshold would have done (no money).
"""
from __future__ import annotations

import json
import math
import os
import time
from datetime import datetime, timezone

from config import DATA
from net import get_json
from probability import taker_fee
from scanner import CLOB, book, market_result

STATE_FILE = DATA / "state.json"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_state(cfg) -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {"paper_balance": cfg.PAPER_BALANCE, "positions": {}, "closed": [], "shadow": {},
            "shadow_closed": [], "paused": False, "alerted": {}, "last_summary": ""}


def save_state(state: dict):
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1))
    tmp.replace(STATE_FILE)


def geoblock() -> dict:
    return get_json("https://polymarket.com/api/geoblock", tries=2) or {}


class PaperBroker:
    live = False

    def __init__(self, state):
        self.state = state

    def balance(self) -> float:
        return self.state["paper_balance"]

    def buy(self, token, ask, shares):
        cost = shares * ask + taker_fee(shares, ask)
        self.state["paper_balance"] -= cost
        return shares, shares * ask

    def place_take_profit(self, token, price, shares):
        return None

    def tp_filled(self, pos) -> bool:
        b = book(pos["token"])
        return pos.get("tp_price") is not None and b.bid is not None and b.bid >= pos["tp_price"]

    def credit(self, amount):
        self.state["paper_balance"] += amount

    def cancel(self, order_id):
        pass


class LiveBroker:
    live = True

    def __init__(self, cfg):
        from py_clob_client.client import ClobClient  # pip install py-clob-client
        if not cfg.PM_PRIVATE_KEY:
            raise SystemExit("PM_PRIVATE_KEY missing in .env")
        self.c = ClobClient(CLOB, chain_id=137, key=cfg.PM_PRIVATE_KEY,
                            signature_type=int(cfg.PM_SIGNATURE_TYPE), funder=cfg.PM_FUNDER or None)
        self.c.set_api_creds(self.c.create_or_derive_api_creds())

    def balance(self) -> float:
        from py_clob_client.clob_types import AssetType, BalanceAllowanceParams
        r = self.c.get_balance_allowance(BalanceAllowanceParams(asset_type=AssetType.COLLATERAL))
        return int(r.get("balance", 0)) / 1e6

    def buy(self, token, ask, shares):
        from py_clob_client.clob_types import OrderArgs, OrderType
        r = self.c.post_order(self.c.create_order(OrderArgs(token_id=token, price=ask, size=shares, side="BUY")),
                              OrderType.FAK) or {}
        if not r.get("success") or float(r.get("takingAmount") or 0) <= 0:
            return None
        return float(r["takingAmount"]), float(r["makingAmount"])

    def place_take_profit(self, token, price, shares):
        from py_clob_client.clob_types import OrderArgs, OrderType
        time.sleep(2)
        r = self.c.post_order(self.c.create_order(OrderArgs(token_id=token, price=price,
                                                            size=math.floor(shares * 100) / 100, side="SELL")),
                              OrderType.GTC) or {}
        return r.get("orderID") if r.get("success") else None

    def tp_filled(self, pos) -> bool:
        if not pos.get("tp_order"):
            return False
        o = self.c.get_order(pos["tp_order"]) or {}
        if str(o.get("status", "")).upper() == "MATCHED":
            return True
        try:
            return float(o.get("size_matched", 0)) >= float(o.get("original_size", 1)) - 1e-6
        except (TypeError, ValueError):
            return False

    def credit(self, amount):
        pass  # real money moves on-chain; winnings are claimed on polymarket.com

    def cancel(self, order_id):
        if order_id:
            self.c.cancel(order_id)


def tp_price_for(cost: float, shares: float, pct: float, tick: float) -> float | None:
    if pct <= 0:
        return None
    raw = cost * (1 + pct) / shares
    p = math.ceil(raw / tick - 1e-9) * tick
    return round(p, 4) if p < 1 else None  # unreachable target: just hold to settlement


def open_position(state, broker, sig, shares, tick, cfg) -> dict | None:
    fill = broker.buy(sig["token"], sig["ask"], shares)
    if not fill:
        return None
    got, spent = fill
    cost = spent + taker_fee(got, spent / got)
    tp = tp_price_for(cost, got, cfg.TAKE_PROFIT_PCT, tick)
    pos = {**sig, "shares": got, "cost": round(cost, 4), "entry": round(spent / got, 4), "tp_price": tp,
           "tp_order": broker.place_take_profit(sig["token"], tp, got) if tp else None,
           "opened": now_iso(), "mode": "live" if broker.live else "paper"}
    state["positions"][sig["key"]] = pos
    return pos


def _close(book_name, closed_name, state, key, reason, pnl):
    p = state[book_name].pop(key)
    rec = {**p, "exit": reason, "pnl": round(pnl, 4), "closed_at": now_iso()}
    state[closed_name].append(rec)
    return rec


def manage(state, broker, shadow: bool = False) -> list[dict]:
    """Settle take-profits and resolutions. Returns the closed records (for alerts)."""
    book_name, closed_name = ("shadow", "shadow_closed") if shadow else ("positions", "closed")
    events = []
    for key, p in list(state[book_name].items()):
        won = market_result(p["slug"], p["token"])
        if won is None:
            filled = (not shadow and broker.tp_filled(p)) or \
                     (shadow and p.get("tp_price") and (book(p["token"]).bid or 0) >= p["tp_price"])
            if filled:
                proceeds = p["tp_price"] * p["shares"]
                if not shadow:
                    broker.credit(proceeds)
                events.append(_close(book_name, closed_name, state, key, "take_profit", proceeds - p["cost"]))
            elif not shadow and broker.live and p.get("tp_price") and not p.get("tp_order"):
                p["tp_order"] = broker.place_take_profit(p["token"], p["tp_price"], p["shares"])
            continue
        payout = p["shares"] if won else 0.0
        if not shadow:
            broker.cancel(p.get("tp_order"))
            broker.credit(payout)
        rec = _close(book_name, closed_name, state, key, "won" if won else "lost", payout - p["cost"])
        if won and broker.live and not shadow:
            rec["note"] = "claim winnings on polymarket.com (Portfolio -> Claim)"
        events.append(rec)
    return events


def performance(closed: list[dict]) -> dict:
    n = len(closed)
    pnl = sum(c["pnl"] for c in closed)
    cost = sum(c["cost"] for c in closed) or 1
    wins = sum(1 for c in closed if c["pnl"] > 0)
    return {"trades": n, "wins": wins, "win_rate": wins / n if n else 0.0, "pnl": pnl, "roi": pnl / cost}


def shadow_report(state) -> list[tuple[float, dict]]:
    by = {}
    for c in state["shadow_closed"]:
        by.setdefault(c["threshold"], []).append(c)
    return sorted((t, performance(v)) for t, v in by.items())


def live_gate(cfg, state) -> tuple[bool, str]:
    """Live trading only after the strategy passed paper testing, from an allowed location."""
    g = geoblock()
    if g.get("blocked"):
        return False, f"Polymarket blocks trading from this location ({g.get('country', '?')}). Not going live."
    if not g:
        return False, "Could not confirm location with polymarket.com/api/geoblock. Not going live."
    if cfg.LIVE_OVERRIDE == "I_ACCEPT_THE_RISK":
        return True, "paper gate overridden by LIVE_OVERRIDE"
    paper = [c for c in state["closed"] if c.get("mode") == "paper"]
    perf = performance(paper)
    if perf["trades"] < cfg.LIVE_MIN_PAPER_TRADES:
        return False, f"paper test incomplete: {perf['trades']}/{cfg.LIVE_MIN_PAPER_TRADES} settled trades"
    if perf["pnl"] <= 0:
        return False, f"paper test failed: P&L ${perf['pnl']:.2f} over {perf['trades']} trades"
    return True, f"paper test passed: {perf['trades']} trades, P&L ${perf['pnl']:+.2f}"
