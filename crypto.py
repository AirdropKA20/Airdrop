"""Crypto up/down bot for Polymarket: BTC, ETH, SOL, XRP, HYPE, 5- and 15-minute windows.

    python crypto.py check     # clock, model, one look at the markets right now (never trades)
    python crypto.py           # every minute: log what the model sees; real orders only with CRYPTO_LIVE=yes
    python crypto.py report    # how every logged decision turned out, and whether the indicators add anything

WATCH MODE is the default (CRYPTO_LIVE=no): no keys, no orders. Every decision point is written to
~/weather_no_data/crypto_log.jsonl together with the real order books, so `report` can score the rule on
real prices (paper trading). Real orders need CRYPTO_LIVE=yes in .env. Read README ("Crypto up/down")
first: in my tests the indicators did NOT beat Polymarket's own prices, so this is a measuring tool until
`report` says otherwise.

What it does, once a minute, for each coin:
  1. Builds the 1-minute candle that just closed from Coinbase's trade tape (the candle service lags).
  2. Feeds it to cryptofeat.Engine: EMA 9/21/55, VWAP (day and rolling hour), order flow (volume delta),
     fair value gaps and liquidity sweeps on 1/5/15-minute bars - all in "1-minute sigma" units.
  3. Where a 5-minute window is 0-1 minutes old, or a 15-minute window 0-3 minutes old, the fitted model
     (crypto_model.json) turns price distance + indicators into P(price at the end >= price at the start).
     The current price is the newest trade seen (FRESH_PRICE): stale prices make a model look wrong.
  4. Takes the market's own mid price and moves it by CRYPTO_SHRINK of what the indicators changed (rule 'adjust';
     the model's own price level is not traded, because the market's price is fresher than a phone can be).
     Compares that with the real asking price, minus Polymarket's taker fee, and applies the filters below.
Polymarket resolves from Chainlink's 60-second average price; Coinbase's OHLC4 candle is the stand-in.

Settings (.env, all optional):
    CRYPTO_LIVE=no          yes = real fill-or-kill orders at the asking price
    CRYPTO_LIVE_TFS=5       live orders only on these window lengths (15 is logged and scored, not traded, until report says so)
    CRYPTO_COINS=btc,eth,sol,xrp,hype
    CRYPTO_TFS=5,15         minutes watched (Polymarket has no 10-minute market; 1 hour had no signal and wide spreads)
    CRYPTO_RULE=adjust      adjust = market price + the indicators' correction; model = the model's own price (first version)
    CRYPTO_SHARES=5         shares per bet (Polymarket's minimum is 5)
    CRYPTO_EDGE=0.02        chance minus ask minus fee must be at least this (0.05 when CRYPTO_RULE=model)
    CRYPTO_SHRINK=0.7       share of the indicators' correction that is used (the walk-forward slope was 0.6-0.9)
    CRYPTO_MAX_SPREAD=0.03  skip books whose spread is wider
    CRYPTO_ASK_MIN=0.25     only buy asks inside this band
    CRYPTO_ASK_MAX=0.75
    CRYPTO_MAX_GAP=0.12     skip when the base model and the market mid differ by more than this (something is off)
    CRYPTO_DAILY_MAX=6      live: bets per UTC day
    CRYPTO_LOSS_STOP=3      live: stop for the day when settled bets are down this many dollars
    CRYPTO_MAX_OPEN=3       live: bets whose window has not settled yet
    CRYPTO_PER_ROUND=1      live: new bets per minute (coins move together, so more is one big bet)
    CRYPTO_DELAY=3          seconds after the minute to wait (the trade tape runs 0-4 s behind)
Create a file named STOP in ~/weather_no_data/ to block all new orders (same file as the weather bot).
Winners are NOT paid out by themselves: claim them on polymarket.com (Portfolio -> Claim).
"""
from __future__ import annotations

import copy
import gzip
import json
import math
import os
import signal
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from types import SimpleNamespace

import cryptofeat as cf

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.join(os.path.expanduser("~"), "weather_no_data")
LOG = os.path.join(HOME, "crypto_log.jsonl")
LEDGER = os.path.join(HOME, "crypto_orders.jsonl")
OUTCOMES = os.path.join(HOME, "crypto_outcomes.json")
STOP = os.path.join(HOME, "STOP")
MODEL = os.path.join(HERE, "crypto_model.json")
CB = "https://api.exchange.coinbase.com"
GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
WARM_MIN = 3000      # candles to warm the indicators up with (the day's VWAP and yesterday's high/low need ~2 days)
REWARM_MIN = 10      # Coinbase's candle service is only trustworthy for candles older than this; newer ones come from trades
READY_N = 300        # the model was fitted on rows with at least this much history
FRESH_PRICE = True   # "current price" = the newest trade seen (a few seconds after the minute), not the candle's close:
                     # on recorded quotes each second of stale price adds noise between model and market (5m: rms 5.3c fresh, 7.5c at 4 s)


# ----------------------------------------------------------------------------- settings
def load_env():
    env = {}
    path = os.path.join(HERE, ".env")
    if os.path.exists(path):
        for line in open(path):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.split("#")[0].strip().strip('"').strip("'")
    return env


def make_cfg(env):
    f = lambda k, d: float(env.get(k, d))
    rule = "model" if str(env.get("CRYPTO_RULE", "adjust")).strip().lower() == "model" else "adjust"
    return SimpleNamespace(
        rule=rule,
        live=str(env.get("CRYPTO_LIVE", "no")).lower() in ("yes", "y", "true", "1"),
        coins=[c.strip().lower() for c in str(env.get("CRYPTO_COINS", "btc,eth,sol,xrp,hype")).split(",") if c.strip()],
        tfs=[int(x) for x in str(env.get("CRYPTO_TFS", "5,15")).split(",") if x.strip()],
        live_tfs=[int(x) for x in str(env.get("CRYPTO_LIVE_TFS", "5")).split(",") if x.strip()],
        shares=int(f("CRYPTO_SHARES", 5)), min_edge=f("CRYPTO_EDGE", 0.02 if rule == "adjust" else 0.05), shrink=f("CRYPTO_SHRINK", 0.7),
        max_spread=f("CRYPTO_MAX_SPREAD", 0.03), ask_min=f("CRYPTO_ASK_MIN", 0.25), ask_max=f("CRYPTO_ASK_MAX", 0.75),
        max_gap=f("CRYPTO_MAX_GAP", 0.12), daily_max=int(f("CRYPTO_DAILY_MAX", 6)), loss_stop=f("CRYPTO_LOSS_STOP", 3),
        max_open=int(f("CRYPTO_MAX_OPEN", 3)), per_round=int(f("CRYPTO_PER_ROUND", 1)), delay=f("CRYPTO_DELAY", 3))


# ----------------------------------------------------------------------------- small helpers
CLOCK = 0.0          # seconds to add to this device's clock so it matches the exchanges


def now():
    return time.time() + CLOCK


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def parse_iso(s):
    s = s.rstrip("Z")
    if "." in s:                                   # older Pythons only accept 3 or 6 fraction digits
        a, b = s.split(".", 1)
        s = a + "." + (b + "000000")[:6]
    return datetime.fromisoformat(s).replace(tzinfo=timezone.utc).timestamp()


def sig(x):
    return 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, x))))


def logit(p):
    p = min(max(p, 1e-6), 1 - 1e-6)
    return math.log(p / (1 - p))


def fee_of(rate, price):
    """Polymarket's taker fee per share (BTC 5/15-minute: rate 0.05, other crypto 0.01)."""
    return rate * price * (1.0 - price)


def slug_of(coin, tf, start):
    return f"{coin}-updown-{tf}m-{start}"


def parse_slug(slug):
    coin, _, tf, start = slug.split("-")
    return coin, int(tf.rstrip("m")), int(start)


def _read(req, timeout):
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        if r.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
        return json.loads(raw)


UA = {"User-Agent": "Mozilla/5.0", "Accept-Encoding": "gzip"}


def http_get(url, timeout=12, tries=3):
    err = None
    for k in range(tries):
        try:
            return _read(urllib.request.Request(url, headers=UA), timeout)
        except Exception as e:
            err = e
            time.sleep(0.4 * (k + 1))
    raise err


def http_post(url, body, timeout=12, tries=2):
    err = None
    for k in range(tries):
        try:
            req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                         headers={**UA, "Content-Type": "application/json"})
            return _read(req, timeout)
        except Exception as e:
            err = e
            time.sleep(0.4 * (k + 1))
    raise err


def sync_clock():
    """Offset between this device's clock and Coinbase's (a phone clock that is a few seconds off would misplace every decision)."""
    global CLOCK
    t0 = time.time()
    r = http_get(CB + "/time", tries=2)
    t1 = time.time()
    CLOCK = float(r["epoch"]) - (t0 + t1) / 2
    return CLOCK


# ----------------------------------------------------------------------------- candles
def rest_candles(coin, start, end):
    """Coinbase's final 1-minute candles with start time in [start, end]: (t, o, h, l, c, v), oldest first.
    Only trustworthy for candles older than REWARM_MIN minutes."""
    rows, s = {}, start
    while s <= end:
        e = min(s + 299 * 60, end)
        for x in http_get(f"{CB}/products/{coin.upper()}-USD/candles?granularity=60&start={iso(s)}&end={iso(e)}"):
            rows[int(x[0])] = x
        s = e + 60
        time.sleep(0.1)
    return [(t, rows[t][3], rows[t][2], rows[t][1], rows[t][4], rows[t][5]) for t in sorted(rows)]


def tape(coin, since, deadline=None, max_pages=40):
    """Coinbase trades at or after epoch `since`: (time, id, price, size), oldest first. Pages go backwards in time."""
    out, after, reached = [], None, False
    for _ in range(max_pages):
        if deadline and time.time() > deadline:
            raise TimeoutError(f"{coin}: trade tape too slow")
        page = http_get(f"{CB}/products/{coin.upper()}-USD/trades?limit=1000" + (f"&after={after}" if after else ""), tries=2)
        if not page:
            reached = True
            break
        out += [(parse_iso(x["time"]), int(x["trade_id"]), float(x["price"]), float(x["size"])) for x in page]
        if parse_iso(page[-1]["time"]) < since or len(page) < 1000:
            reached = True
            break
        after = min(int(x["trade_id"]) for x in page)
    if not reached:
        raise RuntimeError(f"{coin}: trade tape reaches back less than it must ({max_pages} pages)")
    out = [x for x in out if x[0] >= since]
    out.sort(key=lambda x: (x[0], x[1]))
    return out


def build_candles(trades, first, last, prev_close):
    """1-minute candles (t, o, h, l, c, v) for minute starts first..last from sorted trades. A minute without trades
    is flat at the previous close (the same rule the model was fitted with)."""
    by = {}
    for t, _id, p, s in trades:
        m = int(t // 60 * 60)
        c = by.get(m)
        if c is None:
            by[m] = [p, p, p, p, s]
        else:
            if p > c[1]:
                c[1] = p
            if p < c[2]:
                c[2] = p
            c[3] = p
            c[4] += s
    out, pc = [], prev_close
    for m in range(first, last + 1, 60):
        c = by.get(m) or [pc, pc, pc, pc, 0.0]
        out.append((m, c[0], c[1], c[2], c[3], c[4]))
        pc = c[3]
    return out


class Feed:
    """One cryptofeat.Engine per coin, kept up to date from Coinbase.

    Committed candles are final. The candle that closed a moment ago may still miss its last trades (the tape
    runs up to ~4 s behind), so it is only used on a throw-away copy for the decision and committed a round later."""

    def __init__(self, coins):
        self.eng = {c: cf.Engine() for c in coins}
        self.tw = {c: {} for c in coins}      # minute start -> OHLC4 (the stand-in for Chainlink's 60 s average)
        self.last_trade = {c: None for c in coins}   # time and price of the newest trade seen (how far behind the tape is)
        self.last_px = {c: None for c in coins}

    def commit(self, coin, cd):
        t, o, h, l, c, v = cd
        self.eng[coin].add(int(t), o, h, l, c, v)
        tw = self.tw[coin]
        tw[int(t)] = (o + h + l + c) / 4.0
        if len(tw) > 600:
            for k in sorted(tw)[:-400]:
                del tw[k]

    def warm(self, coin, T):
        """Final candles from the candle service, up to REWARM_MIN minutes ago."""
        e = self.eng[coin]
        a = T - WARM_MIN * 60 if e.n == 0 else e.t + 60
        b = T - REWARM_MIN * 60
        if a > b:
            return
        rows = rest_candles(coin, a, b)
        if not rows:
            raise RuntimeError(f"{coin}: no candles from Coinbase")
        have = {r[0]: r for r in rows}
        t0 = rows[0][0] if e.n == 0 else a
        pc = rows[0][1] if e.n == 0 else e.c
        for t in range(t0, rows[-1][0] + 1, 60):
            r = have.get(t)
            if r is None:
                r = (t, pc, pc, pc, pc, 0.0)
            self.commit(coin, r)
            pc = r[4]

    def sync(self, coin, T, deadline=None):
        """Bring `coin` up to the minute that ended at T. Returns the candle (t, o, h, l, c, v) of minute T-60 (not yet committed)."""
        e = self.eng[coin]
        if e.n == 0 or e.t < T - (REWARM_MIN + 1) * 60:
            self.warm(coin, T)
        since = e.t + 60
        tr = tape(coin, since, deadline)
        self.last_trade[coin] = tr[-1][0] if tr else None
        self.last_px[coin] = tr[-1][2] if tr else None
        cds = build_candles(tr, since, T - 60, e.c)
        tent = None
        for cd in cds:
            if cd[0] <= T - 120:
                self.commit(coin, cd)
            else:
                tent = cd
        return tent


# ----------------------------------------------------------------------------- model
class Model:
    """The fitted model (crypto_model.json): a plain digital-option baseline and the same plus the indicators."""

    def __init__(self, path=MODEL):
        d = json.load(open(path))
        self.d, self.grid = d, d["grid"]
        self.idx = [cf.IDX[n] for n in d["features"]]
        self.names = d["features"]

    def has(self, tf, off):
        return f"{tf}:{off}" in self.grid

    def p(self, tf, off, z, f):
        """(baseline P(up), indicator model P(up), standardized indicator values)."""
        g = self.grid[f"{tf}:{off}"]
        q = sig(g["base"][0] + g["base"][1] * z)
        x = [max(-5.0, min(5.0, (f[i] - m) / s)) for i, m, s in zip(self.idx, g["mu"], g["sd"])]
        b = g["b"]
        return q, sig(b[0] + b[1] * z + sum(w * v for w, v in zip(b[2:], x))), x

    def why(self, tf, off, x, k=3):
        """The k indicators that pushed the model furthest from the baseline: [(name, logit points)]."""
        w = self.grid[f"{tf}:{off}"]["b"][2:]
        c = sorted(((n, wi * xi) for n, wi, xi in zip(self.names, w, x)), key=lambda t: -abs(t[1]))
        return [(n, round(v, 2)) for n, v in c[:k]]


def used_p(q, p, shrink):
    """Baseline plus `shrink` of what the indicators changed (in logit space)."""
    return sig(logit(q) + shrink * (logit(p) - logit(q)))


# ----------------------------------------------------------------------------- markets
def top(book):
    """[best bid, size, best ask, size] of an order book (Polymarket lists levels in no particular order)."""
    bids = [(float(x["price"]), float(x["size"])) for x in book.get("bids") or []]
    asks = [(float(x["price"]), float(x["size"])) for x in book.get("asks") or []]
    bb = max(bids, key=lambda x: x[0]) if bids else (None, 0.0)
    ba = min(asks, key=lambda x: x[0]) if asks else (None, 0.0)
    return [bb[0], bb[1], ba[0], ba[1]]


def market_info(slugs, cache):
    """Token ids, fee and order rules of the up/down markets (Gamma), cached by slug."""
    need = [s for s in dict.fromkeys(slugs) if s not in cache]
    for i in range(0, len(need), 15):
        for e in http_get(GAMMA + "/events?" + "&".join("slug=" + s for s in need[i:i + 15])):
            m = (e.get("markets") or [None])[0]
            if not m:
                continue
            try:
                toks = json.loads(m["clobTokenIds"])
                names = [str(x).lower() for x in json.loads(m.get("outcomes") or '["Up","Down"]')]
            except (KeyError, ValueError):
                continue
            if len(toks) != 2:
                continue
            if names[0] != "up":                       # tokens in the order of the outcomes list
                toks = toks[::-1]
            fs = m.get("feeSchedule") or {}
            cache[e["slug"]] = dict(up=toks[0], dn=toks[1], rate=float(fs.get("rate", 0.05)),
                                    min_size=float(m.get("orderMinSize") or 5), tick=float(m.get("orderPriceMinTickSize") or 0.01),
                                    neg=bool(m.get("negRisk")), accepting=bool(m.get("acceptingOrders", True)) and not m.get("closed"))
    for s in [s for s in cache if int(s.rsplit("-", 1)[1]) < now() - 4000]:
        cache.pop(s, None)
    return cache


def books(tokens):
    out = {}
    tokens = list(dict.fromkeys(tokens))
    for i in range(0, len(tokens), 80):
        for b in http_post(CLOB + "/books", [{"token_id": t} for t in tokens[i:i + 80]]):
            out[b["asset_id"]] = top(b)
    return out


def outcomes(slugs, path=None):
    """{slug: 1 (Up won) / 0 (Down won)} for finished windows; cached in crypto_outcomes.json."""
    path = path or OUTCOMES
    try:
        cache = json.load(open(path))
    except (OSError, ValueError):
        cache = {}
    t = now()
    need = [s for s in dict.fromkeys(slugs) if s not in cache and parse_slug(s)[2] + parse_slug(s)[1] * 60 < t - 60]
    failed = 0
    for i in range(0, len(need), 15):
        try:
            evs = http_get(GAMMA + "/events?" + "&".join("slug=" + s for s in need[i:i + 15]))
        except Exception as e:                          # a flaky phone connection: skip this batch, try the next ones
            if not failed:
                print("outcomes:", str(e)[:80])
            failed += len(need[i:i + 15])
            continue
        for e in evs:
            m = (e.get("markets") or [None])[0]
            try:
                pr = [float(x) for x in json.loads(m.get("outcomePrices") or "[]")]
            except (AttributeError, ValueError):
                continue
            # a market still trading can show 0.99+ in its last seconds: only a closed one is settled
            if m and m.get("closed") and len(pr) == 2 and max(pr) > 0.99:
                cache[e["slug"]] = 1 if pr[0] > 0.5 else 0
    if failed:
        print(f"outcomes: {failed} windows could not be checked just now (network); run it again to fill them in")
    if need:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump(cache, f)
    return cache


# ----------------------------------------------------------------------------- the rule
def mid_of(up, dn):
    """The market's chance of Up: the Up token's mid price, averaged with 1 - the Down token's mid (None without a book)."""
    mids = []
    if up and up[0] is not None and up[2] is not None:
        mids.append((up[0] + up[2]) / 2)
    if dn and dn[0] is not None and dn[2] is not None:
        mids.append(1.0 - (dn[0] + dn[2]) / 2)
    return sum(mids) / len(mids) if mids else None


def chance(q, p, mid, cfg):
    """Our chance that Up wins.
    rule 'adjust' (default): the MARKET's own price plus only what the indicators changed (shrunk, in logit space).
        The model's price level is not used, so a price that is a few seconds old cannot fake an edge.
    rule 'model': the baseline model's level plus what the indicators changed (the first version of this bot)."""
    if cfg.rule == "adjust" and mid is not None:
        return sig(logit(min(max(mid, 0.02), 0.98)) + cfg.shrink * (logit(p) - logit(q)))
    return used_p(q, p, cfg.shrink)


def evaluate(pu, up, dn, rate, cfg, min_size=5.0, accepting=True, q=None):
    """Pure decision rule. pu: our chance that Up wins. up/dn: [bid, bid size, ask, ask size] of each token.
    q: baseline chance, when given the 'far from the market' check uses it instead of pu.
    Returns dict(act 'buy-up'/'buy-dn'/'skip', why, edge, ...). Edge = chance - ask - taker fee, per share."""
    best = None
    for side, p_s, bk in (("up", pu, up), ("dn", 1.0 - pu, dn)):
        if bk is None or bk[2] is None:
            continue
        e = p_s - bk[2] - fee_of(rate, bk[2])
        if best is None or e > best["edge"]:
            best = dict(side=side, p=p_s, bid=bk[0], ask=bk[2], asz=bk[3], edge=e)
    if best is None:
        return dict(act="skip", why="no book", edge=None)
    mid = mid_of(up, dn)
    ref = pu if q is None else q
    spread = best["ask"] - best["bid"] if best["bid"] is not None else 1.0
    need = max(cfg.shares, math.ceil(min_size))
    if not accepting:
        why = "market closed"
    elif spread > cfg.max_spread + 1e-9:
        why = f"spread {spread:.2f}"
    elif not cfg.ask_min - 1e-9 <= best["ask"] <= cfg.ask_max + 1e-9:
        why = f"ask {best['ask']:.2f} outside band"
    elif best["asz"] < need:
        why = f"only {best['asz']:g} shares at the ask"
    elif best["edge"] < cfg.min_edge:
        why = "edge too small"
    elif mid is not None and abs(ref - mid) > cfg.max_gap:
        why = f"model {ref:.2f} far from market {mid:.2f}"
    else:
        why = ""
    return dict(act="skip" if why else "buy-" + best["side"], why=why, edge=round(best["edge"], 4), side=best["side"],
                ask=best["ask"], p_side=round(best["p"], 4), mid=None if mid is None else round(mid, 4))


def decide(q, p, up, dn, rate, cfg, min_size=5.0, accepting=True):
    """The whole rule from the model outputs (q baseline, p with indicators) and the two books. Used by the bot and by `report`."""
    mid = mid_of(up, dn)
    pu = chance(q, p, mid, cfg)
    ev = evaluate(pu, up, dn, rate, cfg, min_size, accepting, q=q if cfg.rule == "adjust" else None)
    ev["pu"] = round(pu, 4)
    return ev


def fill_of(resp, size, limit):
    """(shares, dollars paid) of a fill-or-kill buy from the exchange's answer (same as live.fill_of)."""
    try:
        got, paid = float(resp.get("takingAmount")), float(resp.get("makingAmount"))
        if size * 0.99 <= got <= size * 1.6 and 0 < paid <= size * limit + 0.01 and 0 < paid / got <= limit + 0.005:
            return round(got, 4), round(paid, 4)
    except (TypeError, ValueError):
        pass
    return size, round(size * limit, 4)


class Broker:
    """Real orders through live.py's tested helpers (py-clob-client-v2). Only built when CRYPTO_LIVE=yes."""

    def __init__(self):
        import live as L
        self.L = L
        self.c = L.client()

    def balance(self):
        return self.L.balance(self.c)

    def buy(self, token, limit, size, neg_risk):
        L = self.L
        order = self.c.create_order(L.buy_args(token, limit, size), L.PartialCreateOrderOptions(neg_risk=neg_risk))
        return self.c.post_order(L.fix_signature(order), L.OrderType.FOK)


# ----------------------------------------------------------------------------- ledger and log
def read_jsonl(path):
    rows = []
    if os.path.exists(path):
        for line in open(path):
            line = line.strip()
            if line:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    pass
    return rows


def append_jsonl(path, rows):
    if not rows:
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a") as f:
        for r in rows:
            f.write(json.dumps(r, separators=(",", ":")) + "\n")


def r5(x):
    return None if x is None else float(f"{x:.5g}")


# ----------------------------------------------------------------------------- the bot
class Bot:
    def __init__(self, model, cfg, broker=None):
        self.model, self.cfg, self.broker = model, cfg, broker
        self.feed = Feed(cfg.coins)
        self.meta = {}
        self.rounds = self.logged = self.bets = 0

    def candidates(self, T):
        """(coin, minutes, offset, window start) that have a fitted model at the minute that ended at T."""
        out = []
        for tf in self.cfg.tfs:
            s0 = T // (tf * 60) * (tf * 60)
            off = (T - s0) // 60
            if self.model.has(tf, off):
                out += [(c, tf, off, s0) for c in self.cfg.coins]
        return out

    def snapshot(self, coin, T, deadline):
        """Indicators of `coin` at T, with the just-closed candle added on a copy."""
        tent = self.feed.sync(coin, T, deadline)
        e = self.feed.eng[coin]
        if tent is None or e.n < READY_N:
            raise RuntimeError(f"{coin}: not enough history ({e.n} candles)")
        tmp = copy.deepcopy(e)
        tmp.add(int(tent[0]), *tent[1:])
        f, sg = tmp.features()
        tw = dict(self.feed.tw[coin])
        tw[int(tent[0])] = (tent[1] + tent[2] + tent[3] + tent[4]) / 4.0
        lt, px = self.feed.last_trade[coin], self.feed.last_px[coin]
        return dict(f=f, sg=sg, c=px if (FRESH_PRICE and px) else tent[4], tw=tw, lag=None if lt is None else max(0.0, now() - lt))

    def round(self, T, trade=True):
        """One decision minute. Returns the logged rows."""
        cand = self.candidates(T)
        if not cand:
            return []
        self.rounds += 1
        deadline = time.time() + 40
        coins = sorted({c for c, _, _, _ in cand})
        snaps, errs = {}, []
        with ThreadPoolExecutor(max_workers=len(coins)) as ex:
            futs = {c: ex.submit(self.snapshot, c, T, deadline) for c in coins}
            for c, fu in futs.items():
                try:
                    snaps[c] = fu.result()
                except Exception as e:
                    errs.append(f"{c}: {str(e)[:70]}")
        if errs:
            print(f"{time.strftime('%H:%M', time.gmtime(T))} no data: {'; '.join(errs)}", flush=True)
        cand = [x for x in cand if x[0] in snaps]
        if not cand:
            return []
        slugs = [slug_of(c, tf, s0) for c, tf, _, s0 in cand]
        info = market_info(slugs, self.meta)
        bk = books([info[s][k] for s in slugs if s in info for k in ("up", "dn")])
        rows = []
        for (coin, tf, off, s0), slug in zip(cand, slugs):
            mi, sn = info.get(slug), snaps[coin]
            ref = sn["tw"].get(s0 - 60)
            if mi is None or ref is None:
                continue
            tau = max(tf - off - 2.0 / 3.0, 1.0 / 3.0)
            z = math.log(sn["c"] / ref) / (sn["sg"] * math.sqrt(tau))
            q, p, x = self.model.p(tf, off, z, sn["f"])
            up, dn = bk.get(mi["up"]), bk.get(mi["dn"])
            ev = decide(q, p, up, dn, mi["rate"], self.cfg, mi["min_size"], mi["accepting"])
            rows.append(dict(ts=T, slug=slug, coin=coin, tf=tf, off=off, start=s0, S=r5(sn["c"]), ref=r5(ref), z=r5(z),
                             sg=r5(sn["sg"] * 1e4), lag=r5(sn["lag"]), q=r5(q), p=r5(p), up=up, dn=dn, rate=mi["rate"], mid=ev.get("mid"),
                             pu=ev.get("pu"), act=ev["act"],
                             why=ev["why"], edge=ev["edge"], side=ev.get("side"), cand=ev["act"] != "skip",
                             live=bool(trade and self.cfg.live),
                             why_x=self.model.why(tf, off, x) if ev["act"] != "skip" else None))
        if trade and self.cfg.live and self.broker:
            self.place(T, rows, info)
        append_jsonl(LOG, rows)
        self.logged += len(rows)
        for r in rows:
            if r["cand"]:
                self.say_row(r)
        return rows

    def say_row(self, r):
        k = r["up"] if r["side"] == "up" else r["dn"]
        tag = r.get("status") or (f"blocked: {r['why']}" if r["act"] == "skip" else "LIVE" if r["live"] else "watch only: NO ORDER SENT")
        why = ", ".join(f"{n} {v:+.2f}" for n, v in (r.get("why_x") or []))
        mk = f"market {r['mid']:.2f}, " if r.get("mid") is not None else ""
        print(f"{time.strftime('%H:%M', time.gmtime(r['ts']))} {r['coin']} {r['tf']}m+{r['off']} {r['side'].upper()} ask {k[2]:.2f} "
              f"edge {r['edge']:+.3f} ({mk}base {r['q']:.2f}, indicators {r['p']:.2f}) [{tag}] {why}", flush=True)

    # --- live orders
    def blocked(self, r, led, outc, T):
        c = self.cfg
        if os.path.exists(STOP):
            return "STOP file"
        today = iso(T)[:10]
        todays = [x for x in led if x["ts"][:10] == today]
        if len(todays) >= c.daily_max:
            return f"{c.daily_max} bets today"
        pnl = sum(self.pnl_of(x, outc) for x in todays if x["slug"] in outc)
        if pnl <= -c.loss_stop:
            return f"daily loss stop ({pnl:+.2f})"
        if sum(1 for x in led if x["slug"] not in outc and x["end"] > T - 600) >= c.max_open:
            return f"{c.max_open} bets still open"
        if any(x["slug"] == r["slug"] for x in led):
            return "already bought in this window"
        return ""

    @staticmethod
    def pnl_of(x, outc):
        up_won = outc.get(x["slug"])
        if up_won is None:
            return 0.0
        won = (up_won == 1) == (x["side"] == "up")
        return (x["shares"] - x["cost"]) if won else -x["cost"]

    def place(self, T, rows, info):
        c = self.cfg
        led = [x for x in read_jsonl(LEDGER) if x.get("status") == "filled"]
        outc = outcomes([x["slug"] for x in led if x["end"] < T - 60]) if led else {}
        placed = 0
        for r in sorted((r for r in rows if r["act"].startswith("buy")), key=lambda r: -r["edge"]):
            why = "" if placed < c.per_round else "one new bet per minute"
            why = why or ("" if r["tf"] in c.live_tfs else f"{r['tf']}-minute windows are watch-only (CRYPTO_LIVE_TFS)")
            why = why or self.blocked(r, led, outc, T)
            if why:
                r["act"], r["why"] = "skip", why
                continue
            mi, side = info[r["slug"]], r["side"]
            k = r[side]
            tick = mi["tick"]
            limit = round(math.ceil(k[2] / tick - 1e-9) * tick, 2)
            size = int(max(c.shares, math.ceil(mi["min_size"])))
            cost = round(size * limit, 2)
            try:
                bal = self.broker.balance()
            except Exception as e:
                r["act"], r["why"] = "skip", f"balance unknown: {str(e)[:50]}"
                continue
            if cost > bal:
                r["act"], r["why"] = "skip", f"balance ${bal:.2f} < ${cost:.2f}"
                continue
            token = mi[side]
            try:
                resp = self.broker.buy(token, limit, size, mi["neg"])
            except Exception as e:
                r["act"], r["why"], r["status"] = "skip", f"order failed: {str(e)[:80]}", "NOT FILLED"
                continue
            resp = resp if isinstance(resp, dict) else {"raw": str(resp)}
            if not (resp.get("success") and str(resp.get("status") or "").lower() == "matched"):
                r["act"], r["why"], r["status"] = "skip", f"not filled: {str(resp)[:80]}", "NOT FILLED"
                continue
            shares, paid = fill_of(resp, size, limit)
            try:
                after = self.broker.balance()
            except Exception:
                after = None
            row = dict(ts=iso(now()), slug=r["slug"], coin=r["coin"], tf=r["tf"], off=r["off"], start=r["start"],
                       end=r["start"] + r["tf"] * 60, side=side, price=round(paid / shares, 4), shares=shares, cost=paid,
                       cash=None if after is None else round(bal - after, 4), rate=r["rate"], q=r["q"], p=r["p"],
                       edge=r["edge"], order_id=resp.get("orderID"), status="filled")
            append_jsonl(LEDGER, [row])
            led.append(row)
            placed += 1
            self.bets += 1
            r["status"], r["placed"] = "FILLED", True
            r["why"] = f"{shares:g} sh @ {paid / shares:.3f} = ${paid:.2f}"


# ----------------------------------------------------------------------------- report
def solve(A, b):
    """Gauss-Jordan for small systems: returns (x, inverse of A)."""
    n = len(A)
    M = [list(A[i]) + [1.0 if i == j else 0.0 for j in range(n)] for i in range(n)]
    for i in range(n):
        piv = max(range(i, n), key=lambda r: abs(M[r][i]))
        M[i], M[piv] = M[piv], M[i]
        d = M[i][i] or 1e-12
        M[i] = [v / d for v in M[i]]
        for r in range(n):
            if r != i and M[r][i]:
                f = M[r][i]
                M[r] = [a - f * c for a, c in zip(M[r], M[i])]
    inv = [row[n:] for row in M]
    return [sum(inv[i][j] * b[j] for j in range(n)) for i in range(n)], inv


def offset_logit(X, y, off, groups, iters=30):
    """Logistic regression y ~ sigmoid(off + X b) with cluster-robust standard errors (one cluster per window).
    Returns (b, se)."""
    k = len(X[0])
    b = [0.0] * k
    for _ in range(iters):
        g, H = [0.0] * k, [[0.0] * k for _ in range(k)]
        for x, yy, o in zip(X, y, off):
            p = sig(o + sum(bi * xi for bi, xi in zip(b, x)))
            w = p * (1 - p)
            for i in range(k):
                g[i] += (yy - p) * x[i]
                for j in range(k):
                    H[i][j] += w * x[i] * x[j]
        for i in range(k):
            H[i][i] += 1e-9
        step, inv = solve(H, g)
        b = [bi + si for bi, si in zip(b, step)]
        if max(abs(s) for s in step) < 1e-9:
            break
    S = {}
    for x, yy, o, gr in zip(X, y, off, groups):
        p = sig(o + sum(bi * xi for bi, xi in zip(b, x)))
        s = S.setdefault(gr, [0.0] * k)
        for i in range(k):
            s[i] += (yy - p) * x[i]
    M = [[sum(s[i] * s[j] for s in S.values()) for j in range(k)] for i in range(k)]
    G = len(S)
    adj = G / (G - 1.0) if G > 1 else 1.0
    V = [[adj * sum(inv[i][a] * M[a][c] * inv[c][j] for a in range(k) for c in range(k)) for j in range(k)] for i in range(k)]
    return b, [math.sqrt(max(V[i][i], 0.0)) for i in range(k)]


def paper_trades(rows, outc, cfg):
    """Re-run the rule on the logged rows (with today's settings): first qualifying decision per window.
    Returns [(row, side, ask, fee, won)] for settled windows."""
    seen, out = set(), []
    for r in sorted(rows, key=lambda r: r["ts"]):
        if r["slug"] in seen or r["slug"] not in outc or r.get("up") is None:
            continue
        ev = decide(r["q"], r["p"], r["up"], r["dn"], r["rate"], cfg)
        if ev["act"] == "skip":
            continue
        seen.add(r["slug"])
        side = ev["side"]
        won = (outc[r["slug"]] == 1) == (side == "up")
        out.append((r, side, ev["ask"], fee_of(r["rate"], ev["ask"]), won))
    return out


def mean_se(v, groups=None):
    """(mean, standard error). With `groups`, bets of the same group (here: the same 15 minutes, when all coins move
    together) count as one, which is the honest error bar."""
    n = len(v)
    if n < 2:
        return (v[0] if v else 0.0), float("nan")
    m = sum(v) / n
    if groups is None:
        return m, math.sqrt(sum((x - m) ** 2 for x in v) / (n - 1) / n)
    S = {}
    for x, g in zip(v, groups):
        S[g] = S.get(g, 0.0) + (x - m)
    G = len(S)
    if G < 2:
        return m, float("nan")
    return m, math.sqrt(G / (G - 1.0) * sum(t * t for t in S.values())) / n


def report(cfg, days=None):
    rows = [r for r in read_jsonl(LOG) if r.get("up") and r.get("dn")]
    if days:
        rows = [r for r in rows if r["ts"] > now() - days * 86400]
    if not rows:
        print("No log yet. Run  python crypto.py  for a while first.")
        return
    outc = outcomes([r["slug"] for r in rows])
    done = [r for r in rows if r["slug"] in outc]
    print(f"{len(rows)} decision points logged ({iso(rows[0]['ts'])[:16]} .. {iso(rows[-1]['ts'])[:16]} UTC), "
          f"{len({r['slug'] for r in rows})} windows, {len({r['slug'] for r in done})} settled.")
    lags = sorted(r["lag"] for r in rows if r.get("lag") is not None)
    if lags:
        print(f"Price data was {lags[len(lags) // 2]:.1f} s old at the median decision ({lags[int(len(lags) * 0.9)]:.1f} s at the 90th percentile).")
    if not done:
        print("Nothing has settled yet (a window settles a few minutes after it ends). Try again later.")
    else:
        # A) do the indicators add anything to the market's own price?
        print("\nA) Do the indicators add anything on top of the real price?")
        print("   Logistic regression of the real result on the market's mid price plus two signals. 0 = nothing")
        print("   beyond the price, +1 = the market ignores it. +-2*se is the noise level. Needs hundreds of windows.")
        print("   (error bars treat each quarter-hour as one observation, because all coins move together)")
        print(f"   {'':9s}{'rows':>6s}{'windows':>9s}   {'plain-model vs market':>22s}   {'indicators on top':>20s}")
        sels = [("5-minute", lambda r: r["tf"] == 5), ("15-minute", lambda r: r["tf"] == 15), ("all", lambda r: True)]
        sels += [(c, (lambda r, c=c: r["coin"] == c)) for c in cfg.coins]
        for name, sel in sels:
            X, y, off, grp, wins = [], [], [], [], set()
            for r in done:
                if not sel(r) or r["up"][0] is None or r["up"][2] is None or r["up"][2] - r["up"][0] > 0.05:
                    continue
                mid = (r["up"][0] + r["up"][2]) / 2
                if not 0.05 <= mid <= 0.95:
                    continue
                X.append([1.0, logit(r["q"]) - logit(mid), logit(r["p"]) - logit(r["q"])])
                y.append(float(outc[r["slug"]]))
                off.append(logit(mid))
                grp.append(r["start"] // 900)          # coins and neighbouring windows move together: one cluster per 15 minutes
                wins.add(r["slug"])
            if len(set(grp)) < 40:
                print(f"   {name:9s}{len(y):6d}{len(wins):9d}   not enough settled windows yet (need 40+ quarter-hours)")
                continue
            b, se = offset_logit(X, y, off, grp)
            print(f"   {name:9s}{len(y):6d}{len(wins):9d}   {b[1]:+8.2f} +- {se[1]:4.2f}          {b[2]:+8.2f} +- {se[2]:4.2f}")
        # B) paper trades
        if cfg.rule == "adjust":
            rule_txt = f"the market's price plus the indicators' correction x{cfg.shrink:g}"
        else:
            rule_txt = f"the model's own price (indicator correction x{cfg.shrink:g})"
        print(f"\nB) PAPER trades (no real money moved), rule '{cfg.rule}': {rule_txt}; buy when chance - ask - fee >= {cfg.min_edge * 100:g}c,")
        print(f"   spread <= {cfg.max_spread * 100:g}c, ask {cfg.ask_min:.2f}-{cfg.ask_max:.2f}, baseline within {cfg.max_gap * 100:g}c of the market. "
              f"One bet per window (the first decision minute that qualifies)")
        print(f"   at the logged asking price, {cfg.shares} shares, taker fee included.")
        trades = paper_trades(done, outc, cfg)
        if not trades:
            print("   no qualifying decision has settled yet")
        else:
            def line(name, t):
                ev = [(1.0 if w else 0.0) - a - f for _, _, a, f, w in t]
                m, se = mean_se(ev, [x[0]["start"] // 900 for x in t])
                print(f"   {name:12s} bets {len(t):4d}  win {100 * sum(w for *_, w in t) / len(t):3.0f}%  avg ask {sum(a for _, _, a, _, _ in t) / len(t):.2f}  "
                      f"EV/share {m * 100:+5.1f}c +- {se * 100:4.1f}  P&L at {cfg.shares} sh {m * len(t) * cfg.shares:+8.2f}$")
            for coin in cfg.coins:
                t = [x for x in trades if x[0]["coin"] == coin]
                if t:
                    line(coin, t)
            for tf in cfg.tfs:
                t = [x for x in trades if x[0]["tf"] == tf]
                if t:
                    line(f"all {tf}-min", t)
            for tf in cfg.tfs:
                for off in sorted({x[0]["off"] for x in trades if x[0]["tf"] == tf}):
                    line(f"{tf}m+{off}", [x for x in trades if x[0]["tf"] == tf and x[0]["off"] == off])
            line("ALL", trades)
            if len(trades) >= 20:
                ordered = sorted(trades, key=lambda x: x[0]["start"])
                k = int(len(ordered) * 0.6)
                line("first 60%", ordered[:k])
                line("last 40%", ordered[k:])
            for rule, ths in (("adjust", (0.01, 0.02, 0.03, 0.05)), ("model", (0.03, 0.05, 0.08, 0.12))):
                print(f"   Rule '{rule}' at other edge thresholds (all coins):")
                for th in ths:
                    c2 = SimpleNamespace(**{**vars(cfg), "rule": rule, "min_edge": th})
                    t = paper_trades(done, outc, c2)
                    if t:
                        line(f"edge>={th * 100:g}c", t)
            print("   Trust a line only with 300+ bets, EV above 2 x '+-', and the same sign in 'first 60%' and 'last 40%'.")
    # C) real orders
    led = [x for x in read_jsonl(LEDGER) if x.get("status") == "filled"]
    if led:
        outc2 = outcomes([x["slug"] for x in led])
        print("\nC) Real orders")
        tot = {"n": 0, "w": 0, "pnl": 0.0, "fee": 0.0, "open": 0, "claim": 0.0}
        for x in sorted(led, key=lambda x: x["ts"]):
            res = outc2.get(x["slug"])
            fee = x["shares"] * fee_of(x["rate"], x["price"])
            if res is None:
                tot["open"] += 1
                tag = "open"
                pnl = None
            else:
                won = (res == 1) == (x["side"] == "up")
                pnl = (x["shares"] - x["cost"]) if won else -x["cost"]
                tag = "WON" if won else "LOST"
                tot["n"] += 1
                tot["w"] += won
                tot["pnl"] += pnl
                tot["fee"] += fee
                tot["claim"] += x["shares"] if won else 0
            print(f"   {x['ts'][5:16].replace('T', ' ')} {x['coin']} {x['tf']}m+{x['off']} {x['side'].upper():4s} {x['shares']:g} sh @ {x['price']:.3f}  "
                  f"{tag:4s} {'' if pnl is None else f'{pnl:+.2f}'}  (fee ~{fee:.2f}, cash spent {x['cash'] if x.get('cash') is not None else '?'})")
        print(f"   settled {tot['n']}, won {tot['w']}, P&L before fees {tot['pnl']:+.2f}$, estimated fees {tot['fee']:.2f}$, {tot['open']} open. "
              f"Winners to claim on polymarket.com: up to ${tot['claim']:.2f}")
    else:
        print("\nC) No real orders yet (CRYPTO_LIVE=no).")


# ----------------------------------------------------------------------------- commands
_LOCK = None


def single_instance():
    global _LOCK
    import fcntl
    os.makedirs(HOME, exist_ok=True)
    f = os.fdopen(os.open(os.path.join(HOME, "crypto.lock"), os.O_RDWR | os.O_CREAT, 0o600), "r+")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("Another copy of crypto.py is already running. To restart it:  pkill -f crypto.py   then start it again.")
        sys.exit(1)
    f.seek(0)
    f.truncate()
    f.write(str(os.getpid()))
    f.flush()
    _LOCK = f


def banner(cfg):
    live = f"LIVE: real orders on {','.join(map(str, cfg.live_tfs))}-min windows" if cfg.live else "WATCH mode: no orders"
    return (f"{live} | coins {','.join(cfg.coins)} | windows {','.join(map(str, cfg.tfs))} min | rule '{cfg.rule}' | "
            f"edge >= {cfg.min_edge * 100:g}c, spread <= {cfg.max_spread * 100:g}c, ask {cfg.ask_min:.2f}-{cfg.ask_max:.2f}, {cfg.shares} shares")


def make_bot(cfg):
    model = Model()
    broker = None
    if cfg.live:
        try:
            broker = Broker()
        except SystemExit as e:
            sys.exit(f"CRYPTO_LIVE=yes needs the keys in .env: {e}")
    return Bot(model, cfg, broker)


def warm_all(bot, T):
    def one(c):
        t0 = time.time()
        bot.feed.warm(c, T)
        e = bot.feed.eng[c]
        return f"{c}: {e.n} candles, last close {e.c:g}, 1-min sigma {e.sigma() * 1e4:.1f} bp ({time.time() - t0:.0f}s)"
    with ThreadPoolExecutor(max_workers=len(bot.cfg.coins)) as ex:
        for res in ex.map(one, bot.cfg.coins):
            print("  " + res, flush=True)


def check(cfg):
    print(banner(cfg))
    print(f"Clock: this device is {sync_clock():+.1f} s off Coinbase (corrected automatically)")
    model = Model()
    print(f"Model: made {model.d['made']} from {model.d['days']} days of {len(model.d['coins'])} coins; "
          f"out-of-sample gains over the plain digital model (x1e-4 log-loss) 5m+0 {model.grid['5:0']['oos_gain_e4']}, "
          f"15m+0 {model.grid['15:0']['oos_gain_e4']}")
    bot = Bot(model, SimpleNamespace(**{**vars(cfg), "live": False}))
    print("Warming up the indicators from Coinbase history (about 3000 minutes per coin)...")
    warm_all(bot, int(now()) // 60 * 60 + 60)
    print("Waiting for the next decision minute (a 5-minute window 0-1 minutes old, or a 15-minute one 0-3)...")
    while True:
        T = int(now()) // 60 * 60 + 60
        if bot.candidates(T):
            break
        time.sleep(1)
    time.sleep(max(0.0, T + cfg.delay - now()))
    rows = bot.round(T, trade=False)
    print(f"\nDecision minute {iso(T)[11:16]} UTC (nothing was ordered). Chances are for 'Up'; base = plain price-distance model,")
    print("model = base + indicators, mkt = what the order books say, ours = mkt + the indicators' correction (the rule's chance):")
    print(f"  {'coin':5s}{'win':>5s}{'off':>4s}{'price':>11s}{'z':>7s}{'base':>6s}{'model':>6s}{'mkt':>6s}{'ours':>6s}{'Up bid/ask':>12s}{'Dn bid/ask':>12s}  verdict")
    f2 = lambda b: "-" if b is None or b[0] is None or b[2] is None else f"{b[0]:.2f}/{b[2]:.2f}"
    f1 = lambda v: "-" if v is None else f"{v:.2f}"
    for r in rows:
        print(f"  {r['coin']:5s}{r['tf']:>4d}m{r['off']:>3d}{r['S']:>11g}{r['z']:>+7.2f}{r['q']:>6.2f}{r['p']:>6.2f}{f1(r.get('mid')):>6s}{f1(r.get('pu')):>6s}"
              f"{f2(r['up']):>12s}{f2(r['dn']):>12s}  {r['act'] if r['act'] != 'skip' else r['why']}" + (f" edge {r['edge']:+.3f}" if r["act"] != "skip" else ""))
    if not rows:
        print("  (no market data - are polymarket.com / coinbase reachable?)")


def main_loop(cfg):
    def _term(*_):
        raise KeyboardInterrupt

    def _too_long(*_):
        raise TimeoutError("round took over 55 s (slow network?) - skipped")
    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGHUP, _term)
    signal.signal(signal.SIGALRM, _too_long)
    print(banner(cfg), flush=True)
    if cfg.live:
        print("*** LIVE: real money. In my tests the indicators did not beat Polymarket's prices: expect to lose the fee "
              "and spread (about 1-2c a share) unless `python crypto.py report` shows otherwise. ***", flush=True)
    else:
        print("Watching only: every decision point is logged; `python crypto.py report` scores them on the real prices.", flush=True)
    try:
        print(f"Clock offset {sync_clock():+.1f} s", flush=True)
        bot = make_bot(cfg)
        if cfg.live:
            print(f"Balance ${bot.broker.balance():.2f}", flush=True)
        print("Warming up the indicators...", flush=True)
        try:
            warm_all(bot, int(now()) // 60 * 60 + 60)
        except Exception as e:                      # the first round finishes the job
            print("warm-up incomplete:", str(e)[:100], flush=True)
        last_beat = 0
        while True:
            T = int(now()) // 60 * 60 + 60
            time.sleep(max(0.0, T + cfg.delay - now()))
            late = now() - T
            if late > 25:
                print(f"{iso(T)[11:16]} woke {late:.0f} s late: skipped", flush=True)
                continue
            try:
                signal.alarm(55)
                bot.round(T)
            except KeyboardInterrupt:
                raise
            except BaseException as e:
                print("round failed:", str(e)[:150], flush=True)
            finally:
                signal.alarm(0)
            if T - last_beat >= 600:
                last_beat = T
                print(f"{iso(T)[11:16]} alive: {bot.rounds} rounds, {bot.logged} decision points logged, {bot.bets} real bets", flush=True)
    except (KeyboardInterrupt, BrokenPipeError):
        print("Bot stopped.", flush=True)


if __name__ == "__main__":
    CFG = make_cfg(load_env())
    cmd = sys.argv[1] if len(sys.argv) > 1 else "loop"
    if cmd == "check":
        check(CFG)
    elif cmd == "report":
        report(CFG, int(sys.argv[2]) if len(sys.argv) > 2 else None)
    else:
        single_instance()
        main_loop(CFG)
