"""Polymarket Weather Bot V1 (Android / Termux).

    python main.py --check     # test every data source, Telegram and (live) the wallet
    python main.py --once      # one scan, print signals, no trades
    python main.py             # run 24/7 in MODE from .env (paper by default)
    python main.py --report    # paper/live results and shadow threshold books
"""
from __future__ import annotations

import argparse
import json
import threading
import time
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import config
from execution import (LiveBroker, PaperBroker, geoblock, live_gate, load_state, manage, now_iso,
                       open_position, performance, save_state, shadow_report, tp_price_for)
from probability import bucket_prob, edge, sigma_for, taker_fee, tier
from risk import Risk
from scanner import book, gamma_event, open_events, price_moves
from telegram_bot import Telegram
from weather import CITIES, latest_nbm, model_check, nbm_for, observed_high_today, station_bias

LOG_FILE = config.LOGS / "bot.jsonl"


def log(rec: dict):
    rec = {"ts": now_iso(), **rec}
    line = json.dumps(rec, default=str)
    print(line, flush=True)
    with LOG_FILE.open("a") as f:
        f.write(line + "\n")


def fmt_sig(s: dict) -> str:
    return (f"{s['city']} {s['day']} {s['bucket']} -> BUY {s['side'].upper()} @ {s['ask']:.2f}\n"
            f"model {s['p_model']:.0%} | edge {s['edge']:+.1%} ({s['tier']}) | forecast {s['mu']:.1f}F ±{s['sigma']:.1f}"
            f" | {s['lead_h']:.0f}h left\n{s.get('models', '')}")


class App:
    def __init__(self, cfg, mode: str):
        self.cfg, self.mode = cfg, mode
        self.lock = threading.RLock()
        self.state = load_state(cfg)
        self.risk = Risk(cfg, self.state)
        self.broker = LiveBroker(cfg) if mode == "live" else PaperBroker(self.state)
        self.tg = Telegram(cfg.TELEGRAM_BOT_TOKEN, cfg.TELEGRAM_CHAT_ID, log)
        self.scan_now = threading.Event()
        self._bias: dict[tuple[str, str], float] = {}
        for name in ("status", "positions", "pnl", "tiers", "pause", "resume", "scan", "help"):
            self.tg.on(name, getattr(self, f"cmd_{name}"))
        self.tg.on("start", self.cmd_help)

    # ------------------------------------------------------------ telegram commands
    def cmd_help(self):
        return ("Polymarket Weather Bot V1\n/status /positions /pnl /tiers\n/pause /resume /scan")

    def cmd_status(self):
        with self.lock:
            opened, pnl = self.risk.today()
            bal = self.broker.balance()
            return (f"mode: {self.mode.upper()}{' (PAUSED)' if self.state.get('paused') else ''}\n"
                    f"balance: ${bal:.2f}\nopen: {len(self.state['positions'])}/{self.cfg.MAX_POSITIONS} "
                    f"exposure ${self.risk.exposure():.2f}/{self.cfg.MAX_EXPOSURE_USD:.2f}\n"
                    f"today: {opened}/{self.cfg.MAX_TRADES_PER_DAY} trades, realised ${pnl:+.2f}")

    def cmd_positions(self):
        with self.lock:
            ps = self.state["positions"].values()
            if not ps:
                return "no open positions"
            return "\n\n".join(f"{p['city']} {p['day']} {p['bucket']} {p['side'].upper()}\n"
                               f"{p['shares']:g} sh @ {p['entry']:.2f} (cost ${p['cost']:.2f}) TP {p['tp_price']}"
                               for p in ps)

    def cmd_pnl(self):
        with self.lock:
            out = []
            for mode in ("paper", "live"):
                perf = performance([c for c in self.state["closed"] if c.get("mode") == mode])
                if perf["trades"]:
                    out.append(f"{mode}: {perf['trades']} trades, win {perf['win_rate']:.0%}, "
                               f"P&L ${perf['pnl']:+.2f}, ROI {perf['roi']:+.1%}")
            return "\n".join(out) or "no settled trades yet"

    def cmd_tiers(self):
        with self.lock:
            rows = shadow_report(self.state)
            open_n = len(self.state["shadow"])
        if not rows:
            return f"shadow books: no settled trades yet ({open_n} open)"
        return "Shadow books ($3 per trade, no money):\n" + "\n".join(
            f"edge >= {t:.2f}: {p['trades']} trades, win {p['win_rate']:.0%}, P&L ${p['pnl']:+.2f}, ROI {p['roi']:+.1%}"
            for t, p in rows) + f"\n({open_n} open)"

    def cmd_pause(self):
        with self.lock:
            self.state["paused"] = True
            save_state(self.state)
        return "paused: no new positions (open ones are still managed)"

    def cmd_resume(self):
        with self.lock:
            self.state["paused"] = False
            save_state(self.state)
        return "resumed"

    def cmd_scan(self):
        self.scan_now.set()
        return "scanning now"

    # ------------------------------------------------------------ core
    def bias(self, city: str) -> float:
        k = (city, date.today().isoformat())
        if k not in self._bias:
            self._bias[k] = station_bias(city, self.cfg.BIAS_DAYS, gamma_event)
        return self._bias[k]

    def find_signals(self) -> list[dict]:
        c = self.cfg
        nbm = latest_nbm()
        if not nbm:
            log({"event": "no_nbm"})
            return []
        init, run = nbm
        sigs = []
        min_edge = min([c.WATCH_EDGE] + c.shadow_edges)
        for ev in open_events(2):
            if not (c.MIN_LEAD_H <= ev.lead_h <= c.MAX_LEAD_H):
                continue
            if not ev.settlement[0]:
                log({"event": "skip_event", "slug": ev.slug, "reason": ev.settlement[1]})
                continue
            f = nbm_for(run, ev.station, ev.day)
            if not f:
                continue
            tz = CITIES[ev.city][1]
            floor = observed_high_today(ev.city) if ev.day == datetime.now(ZoneInfo(tz)).date() else None
            mu, sig = f[0] + self.bias(ev.city), sigma_for(f[1], c.SIGMA_A, c.SIGMA_B)
            agree = None
            for b in ev.buckets:
                if b.closed:
                    continue
                p_yes = bucket_prob(b.lo, b.hi, mu, sig, floor)
                for side in c.sides:
                    approx = b.approx_ask(side)
                    p_side = p_yes if side == "yes" else 1 - p_yes
                    if approx is None or not (c.PRICE_MIN - 0.02 <= approx <= c.PRICE_MAX + 0.02) \
                            or edge(p_side, approx, c.UNCERTAINTY_MARGIN) < min_edge - 0.03:
                        continue
                    token = b.yes_token if side == "yes" else b.no_token
                    bk = book(token)
                    if bk.ask is None or not (c.PRICE_MIN <= bk.ask <= c.PRICE_MAX):
                        continue
                    if bk.spread is None or bk.spread > c.MAX_SPREAD + 1e-9:
                        continue  # poor liquidity
                    e = edge(p_side, bk.ask, c.UNCERTAINTY_MARGIN)
                    if e < min_edge:
                        continue
                    if price_moves(b.yes_token) < c.MIN_PRICE_MOVES_6H:
                        continue  # stale quote
                    if agree is None:
                        agree = model_check(ev.city, ev.day, f[0], c.DISAGREE_F)
                    if c.REQUIRE_MODEL_AGREEMENT and agree[0] is not True:
                        log({"event": "skip_disagree", "slug": ev.slug, "detail": agree[1]})
                        continue
                    sigs.append({"key": f"{ev.slug}|{b.label}|{side}", "slug": ev.slug, "city": ev.city,
                                 "day": ev.day.isoformat(), "bucket": b.label, "side": side, "token": token,
                                 "ask": bk.ask, "bid": bk.bid, "p_model": round(p_side, 4), "edge": round(e, 4),
                                 "tier": tier(e, c), "mu": round(mu, 1), "sigma": round(sig, 2),
                                 "lead_h": round(ev.lead_h, 1), "nbm": f"{init:%Y-%m-%d %HZ}",
                                 "models": agree[1] if agree else "", "tick": bk.tick, "min_size": bk.min_size,
                                 "ask_size": bk.ask_size})
        return sorted(sigs, key=lambda s: -s["edge"])

    def act(self, sigs: list[dict], trade: bool = True):
        c = self.cfg
        held_events = {p["slug"] for p in self.state["positions"].values()} | \
                      {p["slug"] for p in self.state["closed"]}
        for s in sigs:
            log({"event": "signal", **{k: v for k, v in s.items() if k not in ("token",)}})
            if s["edge"] >= c.CONSIDER_EDGE and self.state["alerted"].get(s["key"]) != date.today().isoformat():
                self.state["alerted"][s["key"]] = date.today().isoformat()
                if s["edge"] < c.ENTRY_EDGE:
                    self.tg.send(f"👀 {s['tier'].upper()} signal (below entry edge {c.ENTRY_EDGE:.2f})\n{fmt_sig(s)}")
            if not trade:
                continue
            # shadow books: one hypothetical $ position per event per threshold
            for t in c.shadow_edges:
                skey = f"{s['slug']}@{t}"
                if s["edge"] >= t and skey not in self.state["shadow"] and \
                        not any(x["skey"] == skey for x in self.state["shadow_closed"]):
                    sized, _ = self.risk.size(s["ask"], s["min_size"], 1e9)
                    if sized:
                        sh, cost = sized
                        cost += taker_fee(sh, s["ask"])
                        self.state["shadow"][skey] = {**s, "skey": skey, "threshold": t, "shares": sh,
                                                      "cost": round(cost, 4), "entry": s["ask"], "opened": now_iso(),
                                                      "tp_price": tp_price_for(cost, sh, c.TAKE_PROFIT_PCT, s["tick"])}
            # real entry
            if s["edge"] < c.ENTRY_EDGE or s["slug"] in held_events:
                continue
            sized, why = self.risk.size(s["ask"], s["min_size"], s["ask_size"])
            if not sized:
                log({"event": "skip_size", "key": s["key"], "reason": why})
                continue
            shares, cost = sized
            ok, why = self.risk.can_open(cost, self.broker.balance())
            if not ok:
                log({"event": "skip_risk", "key": s["key"], "reason": why})
                continue
            pos = open_position(self.state, self.broker, s, shares, s["tick"], c)
            save_state(self.state)
            if not pos:
                log({"event": "no_fill", "key": s["key"]})
                continue
            held_events.add(s["slug"])
            log({"event": "entry", "key": s["key"], "shares": pos["shares"], "entry": pos["entry"],
                 "cost": pos["cost"], "tp": pos["tp_price"], "mode": pos["mode"]})
            self.tg.send(f"✅ {pos['mode'].upper()} ENTRY\n{fmt_sig(s)}\n{pos['shares']:g} shares, cost ${pos['cost']:.2f}, "
                         f"take-profit {pos['tp_price']}")

    def manage_all(self):
        for rec in manage(self.state, self.broker):
            log({"event": "exit", "key": rec["key"], "exit": rec["exit"], "pnl": rec["pnl"]})
            icon = "💰" if rec["pnl"] > 0 else "❌"
            self.tg.send(f"{icon} {rec['mode'].upper()} {rec['exit'].upper()}: {rec['city']} {rec['day']} {rec['bucket']} "
                         f"{rec['side'].upper()}  P&L ${rec['pnl']:+.2f}\n{rec.get('note', '')}")
        manage(self.state, self.broker, shadow=True)

    def daily_summary(self):
        today = datetime.now().date().isoformat()
        if datetime.now().hour >= self.cfg.DAILY_SUMMARY_HOUR and self.state.get("last_summary") != today:
            self.state["last_summary"] = today
            self.tg.send("📊 Daily summary\n" + self.cmd_status() + "\n\n" + self.cmd_pnl() + "\n\n" + self.cmd_tiers())

    def cycle(self, trade: bool = True):
        with self.lock:
            if trade:
                self.manage_all()
            sigs = self.find_signals()
            self.act(sigs, trade)
            if trade:
                self.daily_summary()
            save_state(self.state)
        return sigs

    def run(self):
        self.tg.start()
        log({"event": "start", "mode": self.mode, "balance": self.broker.balance()})
        self.tg.send(f"🤖 Weather bot started in {self.mode.upper()} mode. Balance ${self.broker.balance():.2f}. /help")
        while True:
            try:
                self.cycle()
            except Exception as e:
                log({"event": "error", "error": repr(e)})
                self.tg.send(f"⚠️ error: {e!r}")
            self.scan_now.wait(self.cfg.SCAN_MINUTES * 60)
            self.scan_now.clear()


def check(cfg):
    from weather import open_meteo_highs
    ok = True

    def line(name, good, detail=""):
        nonlocal ok
        ok &= bool(good) or good is None
        print(f"{'OK  ' if good else ('WARN' if good is None else 'FAIL')} {name} {detail}")

    nbm = latest_nbm()
    line("NBM forecasts", nbm, nbm and f"run {nbm[0]:%Y-%m-%d %HZ}")
    evs = gamma_event("nyc", date.today())
    line("Polymarket markets", evs)
    om = open_meteo_highs("nyc")
    line("Open-Meteo (ECMWF/GFS/ICON)", om, om and ", ".join(om))
    line("NWS observations", observed_high_today("nyc") is not None)
    if cfg.TELEGRAM_BOT_TOKEN:
        t = Telegram(cfg.TELEGRAM_BOT_TOKEN, cfg.TELEGRAM_CHAT_ID, log)
        try:
            me = t._call("getMe", {}, timeout=15)
            line("Telegram bot", me.get("ok"), "@" + me["result"]["username"])
            line("Telegram chat id", bool(cfg.TELEGRAM_CHAT_ID) or None,
                 "" if cfg.TELEGRAM_CHAT_ID else "not set: send /start to your bot while it runs")
        except Exception as e:
            line("Telegram bot", False, repr(e))
    else:
        line("Telegram", None, "TELEGRAM_BOT_TOKEN not set (alerts off)")
    g = geoblock()
    line("Polymarket location check", None if not g else not g.get("blocked"), json.dumps(g) if g else "no answer")
    state = load_state(cfg)
    allowed, why = live_gate(cfg, state)
    print(f"INFO live trading: {'ALLOWED' if allowed else 'NOT YET'} - {why}")
    if cfg.MODE == "live":
        try:
            b = LiveBroker(cfg)
            line("wallet", True, f"USDC ${b.balance():.2f}")
        except BaseException as e:
            line("wallet", False, repr(e))
    print("READY" if ok else "NOT READY")
    return ok


def report(cfg):
    app = App(cfg, "paper")
    print(app.cmd_status(), "\n", app.cmd_pnl(), "\n", app.cmd_tiers(), sep="")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--once", action="store_true", help="scan once and print signals, no trades")
    ap.add_argument("--report", action="store_true")
    a = ap.parse_args()
    cfg = config.load()
    if a.check:
        raise SystemExit(0 if check(cfg) else 1)
    if a.report:
        return report(cfg)
    mode = cfg.MODE
    if mode == "live":
        allowed, why = live_gate(cfg, load_state(cfg))
        log({"event": "live_gate", "allowed": allowed, "reason": why})
        if not allowed:
            raise SystemExit(f"Live mode refused: {why}")
    app = App(cfg, "paper" if a.once else mode)
    if a.once:
        sigs = app.cycle(trade=False)
        print(f"\n{len(sigs)} signal(s)" + ("" if sigs else " - nothing has an edge right now"))
        for s in sigs:
            print("\n" + fmt_sig(s))
        return
    app.run()


if __name__ == "__main__":
    main()
