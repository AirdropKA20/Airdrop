"""LIVE trading on Polymarket's daily temperature markets. REAL MONEY.

    python live.py check     # test your keys and show your balance (no trading)
    python live.py once      # one round; orders only if LIVE=yes in .env
    python live.py           # a round every 5 minutes (STRATEGY=maker or ask) or 15 (taker)
    python live.py cancel    # cancel this bot's limit orders (when it is not running)
    python live.py report    # every fill scored against how its market settled

STRATEGY=maker (default): limit orders that wait in the order book, 1c above
the best bid, on today's buckets: YES or NO when the same-day model is >= 85%
sure, only at prices 0.20-0.65; highs from 14:00 local, lows from 10:00.
Orders expire by themselves after MAKER_TTL_MIN minutes and are re-priced
every round.
STRATEGY=ask: buys at the asking price (fill or kill, nothing rests in the
book) on today's buckets: YES or NO when the model is >= ASK_P (75%) sure and
the ask is inside ASK_MIN-ASK_MAX (0.45-0.65). More bets than maker, paid at
the ask instead of the bid; meant for CITIES=stable.
STRATEGY=taker: the old rule (buy NO at the asking price, day ahead).

Settings and keys go in a file named .env next to this file (see README).
Trades for real by default. Set LIVE=no in .env to only print what it would buy.

Safety limits (all in .env):
    STAKE             smallest $ per trade (default 5)
    STAKE_MAX         biggest $ per trade (default 15)
    KELLY             share of the Kelly bet to use (default 0.25): bigger edge -> bigger bet
    MAX_RISK_PCT      never risk more than this % of your balance on one trade (default 3)
    DAILY_MAX         max $ of new buys per day (default 100)
    MAX_OPEN          max $ in unsettled positions (default 250)
    MAX_PER_CITY_DAY  max buckets per city per day (default 3; they tend to lose together)
    MAX_ORDERS / LOSS_STOP / MAKER_*  see README (limit-order strategy)
Create a file named STOP in ~/weather_no_data/ to block all new orders.
"""
from __future__ import annotations

import json
import math
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import weather_no as w
import intraday as it

HERE = os.path.dirname(os.path.abspath(__file__))
LEDGER = os.path.join(w.HOME, "live_orders.jsonl")
STOP = os.path.join(w.HOME, "STOP")


def load_env():
    env = {}
    path = os.path.join(HERE, ".env")
    if os.path.exists(path):
        for line in open(path):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.split("#")[0].strip().strip('"').strip("'")
    # a bot started as  BOTX_STRATEGY=maker BOT_TAG=maker python live.py  uses its own settings
    # (start_all.sh does this); everything else comes from .env
    for k, v in os.environ.items():
        if k.startswith("BOTX_"):
            env[k[5:]] = v
    return env


ENV = load_env()
TAG = os.environ.get("BOT_TAG", "").strip()
LIVE = ENV.get("LIVE", "yes").lower() != "no"
STAKE = float(ENV.get("STAKE", 5))
STAKE_MAX = float(ENV.get("STAKE_MAX", 15))
KELLY = float(ENV.get("KELLY", 0.25))
MAX_RISK_PCT = float(ENV.get("MAX_RISK_PCT", 3))
SHARES = float(ENV.get("SHARES", 0))  # >0: buy exactly this many shares per bet (ignores STAKE/KELLY/MAX_RISK_PCT)


def stake_for(p_no, price, balance):
    """Fractional Kelly for buying NO at `price` with model probability
    p_no, between STAKE and STAKE_MAX, and at most MAX_RISK_PCT of balance."""
    k = max(0.0, (p_no - price) / (1 - price)) if price < 1 else 0.0
    stake = min(max(balance * KELLY * k, STAKE), STAKE_MAX, balance * MAX_RISK_PCT / 100)
    return stake
DAILY_MAX = float(ENV.get("DAILY_MAX", 100))
MAX_OPEN = float(ENV.get("MAX_OPEN", 250))
MAX_PER_CITY_DAY = int(ENV.get("MAX_PER_CITY_DAY", 3))

# Strategy. maker (default): limit orders that wait in the order book, on
# today's weather buckets, YES when the model is >= MAKER_YES sure, NO when it
# is >= MAKER_NO sure, price MAKER_MIN-MAKER_MAX. taker: the old rule (buy NO
# at the asking price, 0.70-0.90, model >= 95%).
STRATEGY = ENV.get("STRATEGY", "maker").lower()
MAKER_YES = float(ENV.get("MAKER_YES", 0.85))
MAKER_NO = float(ENV.get("MAKER_NO", 0.85))
MAKER_MIN = float(ENV.get("MAKER_MIN", 0.20))
MAKER_MAX = float(ENV.get("MAKER_MAX", 0.65))
MAKER_IMPROVE = float(ENV.get("MAKER_IMPROVE", 0.01))  # bid this much above the best bid
MAKER_TTL_MIN = float(ENV.get("MAKER_TTL_MIN", 15))     # orders expire by themselves after this
MAKER_LOOP_MIN = float(ENV.get("MAKER_LOOP_MIN", 5))    # check prices and orders this often
MAX_ORDERS = int(ENV.get("MAX_ORDERS", 20))             # resting orders at the same time
# STRATEGY=ask: buy at the asking price (fill or kill, nothing rests in the book)
ASK_P = float(ENV.get("ASK_P", 0.75))        # buy a side when the model is at least this sure
ASK_MIN = float(ENV.get("ASK_MIN", 0.45))    # ... and the asking price is inside this band
ASK_MAX = float(ENV.get("ASK_MAX", 0.65))
ASK_EDGE = float(ENV.get("ASK_EDGE", 0.05))  # ... and the model's chance is at least this far above the price
ASK_SLIP = float(ENV.get("ASK_SLIP", 0.01))  # when the best ask is thin, pay up to this much above it
# local hour from which today's highs / lows are traded (until 23:00)
it.START_HOUR = int(ENV.get("START_HOUR", it.START_HOUR))
# forecast models to blend (comma-separated Open-Meteo names); empty = the default six. e.g. MODELS=icon_seamless,gfs_seamless
_models = [m.strip() for m in ENV.get("MODELS", "").split(",") if m.strip()]
if _models:
    w.MODELS[:] = _models
    print("Forecast models:", ", ".join(_models))
it.LOW_START_HOUR = int(ENV.get("LOW_START_HOUR", it.LOW_START_HOUR))
# trade only these cities / never these, comma-separated as in the market links (london, miami-low ...);
# the word "stable" in CITIES stands for the 32 most steady cities (intraday.STABLE_CITIES)
def city_set(text):
    out = set()
    for c in text.split(","):
        c = c.strip().lower()
        if c == "stable":
            out |= it.STABLE_CITIES
        elif c:
            out.add(c)
    return out


it.CITIES = city_set(ENV.get("CITIES", ""))
it.SKIP_CITIES = city_set(ENV.get("SKIP_CITIES", ""))
it.SKIP_LOWS = ENV.get("SKIP_LOWS", "yes").lower() != "no"   # lowest-temperature markets: the low can still fall in the evening


def cities_line():
    if it.CITIES == it.STABLE_CITIES:
        line = f"Cities: only the {len(it.CITIES)} stable ones (CITIES=stable)"
    elif it.CITIES:
        line = f"Cities: only these {len(it.CITIES)}: {', '.join(sorted(it.CITIES))}"
    else:
        line = "Cities: all"
    if it.SKIP_CITIES:
        line += f"; skipping {len(it.SKIP_CITIES)}: {', '.join(sorted(it.SKIP_CITIES))}"
    if it.SKIP_LOWS:
        line += "; no lowest-temperature (-low) markets"
    return line
LOSS_STOP = float(ENV.get("LOSS_STOP", 10))             # daily loss cap: today's fills down this much -> pause
ORDERS_STATE = os.path.join(w.HOME, f"maker_orders{'_' + TAG if TAG else ''}.json")


try:  # Polymarket's current library (CLOB v2); the old one is rejected now
    import py_clob_client_v2 as clob
    from py_clob_client_v2 import ClobClient, OrderArgs, OrderType, PartialCreateOrderOptions
    from py_clob_client_v2 import AssetType, BalanceAllowanceParams
    from py_clob_client_v2.clob_types import BookParams
    CLOB_V2 = True
except ImportError:
    from py_clob_client.client import ClobClient
    from py_clob_client.clob_types import (OrderArgs, OrderType, PartialCreateOrderOptions,
                                           AssetType, BalanceAllowanceParams, BookParams)
    CLOB_V2 = False

HOST = "https://clob.polymarket.com"


_V2_RESERVED_BITS = ((1 << 64) - 1) << 40


def is_v2_position(token):
    """Newer Polymarket markets (e.g. the weather markets) use "protocol v2"
    position IDs. Their orders must be signed for exchange V3, which
    py-clob-client-v2 only does when the ID is passed as position_id."""
    try:
        return (int(str(token)) & _V2_RESERVED_BITS) == 0
    except ValueError:
        return False


def buy_args(token, price, size, expiration=0):
    if is_v2_position(token):
        return OrderArgs(position_id=str(token), price=price, size=size, side="BUY", expiration=expiration)
    return OrderArgs(token_id=str(token), price=price, size=size, side="BUY", expiration=expiration)


SIG_NAMES = {0: "plain wallet", 1: "email/Magic proxy", 2: "Gnosis Safe", 3: "deposit wallet (POLY_1271)"}


def client(sig_type=None):
    key, funder = ENV.get("POLY_PRIVATE_KEY"), ENV.get("POLY_FUNDER")
    if not key or not funder:
        sys.exit("Missing POLY_PRIVATE_KEY or POLY_FUNDER in .env")
    st = int(ENV.get("POLY_SIGNATURE_TYPE", 1)) if sig_type is None else sig_type
    c = ClobClient(HOST, chain_id=137, key=key, signature_type=st, funder=funder)
    c.set_api_creds(c.create_or_derive_api_key() if CLOB_V2 else c.create_or_derive_api_creds())
    c.sig_type = st
    return c


def is_sig_error(text):
    t = str(text).lower()
    return "signature" in t and ("invalid" in t or "not valid" in t)


def save_sig_type(st):
    """Write the working POLY_SIGNATURE_TYPE into .env so next runs use it."""
    path = os.path.join(HERE, ".env")
    lines = open(path).read().splitlines() if os.path.exists(path) else []
    out, found = [], False
    for line in lines:
        if line.strip().startswith("POLY_SIGNATURE_TYPE"):
            out.append(f"POLY_SIGNATURE_TYPE={st}")
            found = True
        else:
            out.append(line)
    if not found:
        out.append(f"POLY_SIGNATURE_TYPE={st}")
    with open(path, "w") as f:
        f.write("\n".join(out) + "\n")
    os.chmod(path, 0o600)
    ENV["POLY_SIGNATURE_TYPE"] = str(st)
    print(f"Saved POLY_SIGNATURE_TYPE={st} ({SIG_NAMES.get(st)}) in .env")


def send(c, p, price, shares):
    order = c.create_order(buy_args(p["no_token"], price, shares),
                           PartialCreateOrderOptions(neg_risk=p.get("neg_risk")))
    return c.post_order(fix_signature(order), OrderType.FOK)


def send_any_type(c, p, price, shares):
    """Send the order; if Polymarket says the signature type is wrong, try the
    other wallet types once and keep the one that works. Returns (client, resp)."""
    try:
        resp = send(c, p, price, shares)
        err = None if not is_sig_error(resp) else str(resp)
    except Exception as e:
        if not is_sig_error(e):
            raise
        resp, err = None, str(e)
    if err is None:
        return c, resp
    print(f"  signature rejected with type {c.sig_type} ({SIG_NAMES.get(c.sig_type)}); trying other wallet types")
    for st in (3, 2, 1, 0):
        if st == c.sig_type:
            continue
        try:
            c2 = client(st)
            r = send(c2, p, price, shares)
        except Exception as e:
            print(f"  type {st}: {str(e)[:120]}")
            continue
        if is_sig_error(r):
            print(f"  type {st}: {str(r)[:120]}")
            continue
        print(f"  type {st} ({SIG_NAMES.get(st)}) accepted")
        save_sig_type(st)
        return c2, r
    raise RuntimeError(err)


def balance(c):
    r = c.get_balance_allowance(BalanceAllowanceParams(asset_type=AssetType.COLLATERAL))
    return int(r.get("balance", 0)) / 1e6


def ledger():
    rows = []
    if os.path.exists(LEDGER):
        for line in open(LEDGER):
            if line.strip():
                rows.append(json.loads(line))
    return rows


def held_markets(resting=True):
    """Market ids already bought (any bot, from the shared ledger) and, if
    resting, markets with a resting order in any bot's state file. Keeps the
    ask and maker bots from buying the same market twice."""
    import glob
    ids = {str(r["market_id"]) for r in ledger()
           if r.get("status") == "filled" and r.get("market_id") is not None}
    if resting:
        for p in glob.glob(os.path.join(w.HOME, "maker_orders*.json")):
            try:
                for o in json.load(open(p)).get("orders", {}).values():
                    ids.add(str(o["market_id"]))
            except Exception:
                pass
    return ids


def record(row):
    os.makedirs(w.HOME, exist_ok=True)
    with open(LEDGER, "a") as f:
        f.write(json.dumps(row) + "\n")


def best_ask(c, token):
    book = c.get_order_book(token)
    raw = book.get("asks") if isinstance(book, dict) else book.asks
    get = (lambda a, k: a[k]) if raw and isinstance(raw[0], dict) else getattr
    asks = [(float(get(a, "price")), float(get(a, "size"))) for a in (raw or [])]
    return min(asks) if asks else (None, 0.0), asks


def trade_once():
    if LIVE:
        print("*** LIVE MODE: real orders ***")
    else:
        print("Dry run (LIVE=no in .env): showing what it would buy.")
    picks = it.scan_today()  # same-day markets only, using live airport reports
    if not picks:
        return
    if LIVE or ENV.get("POLY_PRIVATE_KEY"):
        c = client()
        bal = balance(c)
    else:  # dry run without keys: public order book only
        c, bal = ClobClient(HOST, chain_id=137), STAKE * 1000
    rows = ledger()
    done = {r["market_id"] for r in rows if r.get("status") in ("filled", "sent")}
    today = datetime.now(timezone.utc).date().isoformat()
    filled = [r for r in rows if r.get("status") == "filled"]
    spent_today = sum(r["cost"] for r in filled if r["ts"][:10] == today)
    cutoff = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
    open_cost = sum(r["cost"] for r in filled if r["date"] >= cutoff)
    per_city = {}
    for r in filled:
        per_city[(r["city"], r["date"])] = per_city.get((r["city"], r["date"]), 0) + 1
    print(f"\nBalance {'n/a (no keys)' if bal == STAKE * 1000 else f'${bal:.2f}'} | spent today ${spent_today:.2f}/{DAILY_MAX:.0f} | "
          f"open ${open_cost:.2f}/{MAX_OPEN:.0f}")

    for p in picks:
        tag = f"{p['city']} {p['date']} {p['bucket']}"
        if os.path.exists(STOP):
            print("STOP file found: no new orders.")
            return
        if p["market_id"] in done or not p.get("no_token"):
            continue
        if per_city.get((p["city"], p["date"]), 0) >= MAX_PER_CITY_DAY:
            print(f"skip {tag}: already have {MAX_PER_CITY_DAY} for this city/day")
            continue
        if spent_today + STAKE > DAILY_MAX or open_cost + STAKE > MAX_OPEN:
            print("Daily or open-position limit reached.")
            return
        if bal < (SHARES * it.MIN_NO if SHARES else STAKE):
            print(f"Balance ${bal:.2f} below stake.")
            return
        (ask, ask_size), asks = best_ask(c, p["no_token"])
        if ask is None:
            print(f"skip {tag}: no sellers")
            continue
        price = min(math.ceil(ask * 100 - 1e-9) / 100, it.MAX_NO)
        edge = p["p_no"] - price - w.fee_per_share(price, p.get("fee"))
        if ask < it.MIN_NO or ask > it.MAX_NO or edge < it.MIN_EDGE:
            print(f"skip {tag}: live ask {ask:.3f} is outside {it.MIN_NO:.2f}-{it.MAX_NO:.2f} or edge {edge:+.1%} too small")
            continue
        available = sum(s for a, s in asks if a <= price + 1e-9)
        if SHARES and SHARES * price > bal:
            print(f"skip {tag}: {SHARES:g} shares x {price:.2f} = ${SHARES * price:.2f} is more than your balance ${bal:.2f}")
            continue
        stake = SHARES * price if SHARES else stake_for(p["p_no"], price, bal)
        if spent_today + stake > DAILY_MAX or open_cost + stake > MAX_OPEN:
            print("Daily or open-position limit reached.")
            return
        min_sh = float(p.get("min_size") or 5)
        if not SHARES and math.floor(stake / price) < min_sh:
            print(f"skip {tag}: bet size ${stake:.2f} is below the {min_sh:.0f}-share minimum "
                  f"(${min_sh * price:.2f}). Balance too small for MAX_RISK_PCT={MAX_RISK_PCT:g}: "
                  f"deposit more or raise MAX_RISK_PCT in .env")
            continue
        shares = min(math.floor(stake / price + 1e-9), math.floor(available))  # buy what is offered
        if SHARES and shares < SHARES:
            print(f"skip {tag}: only {available:.0f} shares offered at <= {price:.2f}")
            continue
        if shares < min_sh:
            print(f"skip {tag}: only {available:.0f} shares offered at <= {price:.2f} (minimum {min_sh:.0f})")
            continue
        cost = round(shares * price, 2)
        line = f"BUY NO {tag} {shares} sh @ {price:.2f} = ${cost:.2f} (model P(no) {p['p_no']:.0%}, edge {edge:+.1%})"
        if not LIVE:
            print("[dry run] " + line)
            spent_today += cost
            open_cost += cost
            per_city[(p["city"], p["date"])] = per_city.get((p["city"], p["date"]), 0) + 1
            continue
        row = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "market_id": p["market_id"],
               "city": p["city"], "date": p["date"], "bucket": p["bucket"], "price": price,
               "shares": shares, "cost": cost, "p_no": p["p_no"], "edge": round(edge, 4)}
        try:
            c, resp = send_any_type(c, p, price, shares)
        except Exception as e:
            row.update(status="error", error=str(e)[:300])
            record(row)
            print(f"ERROR {line}: {e}")
            continue
        resp = resp if isinstance(resp, dict) else {"raw": str(resp)}
        ok = bool(resp.get("success")) and resp.get("status") in ("matched", "MATCHED")
        row.update(status="filled" if ok else "rejected", order_id=resp.get("orderID"),
                   response=str(resp)[:300])
        record(row)
        print(("FILLED " if ok else "NOT FILLED ") + line + ("" if ok else f" -> {resp}"))
        if ok:
            done.add(p["market_id"])
            spent_today += cost
            open_cost += cost
            bal -= cost
            per_city[(p["city"], p["date"])] = per_city.get((p["city"], p["date"]), 0) + 1


# ---------------------------------------------------------------- maker (limit orders)
ACTIVE = ("LIVE", "OPEN", "DELAYED", "UNMATCHED")


def load_state():
    try:
        s = json.load(open(ORDERS_STATE))
    except Exception:
        s = {}
    s.setdefault("orders", {})
    s.setdefault("entered", [])
    return s


def save_state(s):
    os.makedirs(w.HOME, exist_ok=True)
    s["entered"] = sorted(set(s["entered"]))[-2000:]
    tmp = ORDERS_STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(s, f)
    os.replace(tmp, ORDERS_STATE)


def _field(x, name):
    return x.get(name) if isinstance(x, dict) else getattr(x, name, None)


def book_top(book, own_bids=None, own_asks=None):
    """(best bid, best ask) of one token's order book, leaving out this bot's
    own orders ({price: shares}); otherwise the bot would outbid itself."""
    out = []
    for name, own in (("bids", own_bids or {}), ("asks", own_asks or {})):
        px = []
        for a in _field(book, name) or []:
            p, s = float(_field(a, "price")), float(_field(a, "size"))
            if s - own.get(round(p, 4), 0.0) > 1e-6:
                px.append(p)
        out.append((max(px) if px else None) if name == "bids" else (min(px) if px else None))
    return out[0], out[1]


def own_levels(orders, tokens_of):
    """This bot's resting orders as order-book levels. Polymarket shows every
    order in both books: a NO bid at p is also a YES ask at 1-p."""
    bids, asks = {}, {}
    for o in orders:
        toks = (o.get("yes_token"), o.get("no_token")) if o.get("yes_token") else tokens_of.get(str(o["market_id"]))
        left = o["size"] - o.get("matched", 0)
        if not toks or left <= 0:
            continue
        mine, other = toks if o["side"] == "YES" else toks[::-1]
        px = round(o["price"], 4)
        bids.setdefault(mine, {})[px] = bids.get(mine, {}).get(px, 0.0) + left
        asks.setdefault(other, {})[round(1 - px, 4)] = asks.get(other, {}).get(round(1 - px, 4), 0.0) + left
    return bids, asks


def book_tops(c, tokens, own_bids=None, own_asks=None):
    """{token: (best bid, best ask)} for many tokens, without this bot's own
    orders: one request per 50 books (a round took ~50 s one by one)."""
    own_bids, own_asks = own_bids or {}, own_asks or {}
    top = lambda tok, book: book_top(book, own_bids.get(tok), own_asks.get(tok))
    tops, todo = {}, list(dict.fromkeys(t for t in tokens if t))
    for i in range(0, len(todo), 50):
        chunk = todo[i:i + 50]
        try:
            for book in c.get_order_books([BookParams(token_id=t) for t in chunk]) or []:
                tok = str(_field(book, "asset_id") or "")
                if tok in chunk:
                    tops[tok] = top(tok, book)
        except Exception as e:
            print(f"  batch order-book request failed ({str(e)[:80]}); asking one by one")
        for t in chunk:
            if t not in tops:
                try:
                    tops[t] = top(t, c.get_order_book(t))
                except Exception as e:
                    print(f"  no order book for token {t[:10]}...: {str(e)[:80]}")
    return tops


def side_quote(tops, b, side):
    """Best bid and ask for buying `side`, counting orders on both tokens
    (a YES ask at a is a NO bid at 1-a for the matching engine)."""
    yb, ya = tops[b["yes_token"]]
    nb, na = tops[b["no_token"]]
    if side == "YES":
        bids = [x for x in (yb, None if na is None else 1 - na) if x is not None]
        asks = [x for x in (ya, None if nb is None else 1 - nb) if x is not None]
    else:
        bids = [x for x in (nb, None if ya is None else 1 - ya) if x is not None]
        asks = [x for x in (na, None if yb is None else 1 - yb) if x is not None]
    return (max(bids) if bids else 0.0), (min(asks) if asks else 1.0)


def maker_price(bid, ask, tick):
    """1c above the best bid but below the best ask; None unless that price is
    inside MAKER_MIN-MAKER_MAX (a bucket the market already prices above the
    band is skipped, not bid far below the market)."""
    p = min(bid + MAKER_IMPROVE, ask - tick)
    p = round(math.floor(p / tick + 1e-9) * tick, 4)
    return p if MAKER_MIN - 1e-9 <= p <= MAKER_MAX + 1e-9 else None


def order_state(c, oid):
    """(status, shares matched) or (None, None) if Polymarket did not answer."""
    try:
        r = c.get_order(oid)
    except Exception:
        return None, None
    if not isinstance(r, dict) or not r:
        return None, None
    return str(r.get("status") or "").upper(), float(r.get("size_matched") or 0)


_RES = {"t": 0.0, "res": {}}


def settled_results(days_back=5):
    """{market_id: True if NO won}, refreshed at most every 30 minutes."""
    if time.time() - _RES["t"] > 1800:
        res = {}
        for e in w.fetch_events(closed=True, days_back=days_back):
            for m in e.get("markets") or []:
                try:
                    pr = [float(x) for x in json.loads(m.get("outcomePrices") or "[]")]
                except ValueError:
                    continue
                if len(pr) == 2 and max(pr) > 0.99:
                    res[str(m["id"])] = pr[0] < 0.5
        _RES.update(t=time.time(), res=res)
    return _RES["res"]


def won_side(r, no_won):
    return no_won if r.get("side", "NO") == "NO" else not no_won


def day_pnl(rows, state, p_yes_now):
    """P&L of today's (UTC) limit fills, for the daily loss cap. A settled
    market counts at its result; an open one at the model's current chance of
    winning, which comes from the airport readings so far, so late in a
    city's day it is close to the final result."""
    today = datetime.now(timezone.utc).date().isoformat()
    todays = [r for r in rows if r.get("strategy") in ("maker", "ask") and r.get("status") == "filled"
              and r["ts"][:10] == today]
    old = state.get("marks", {})
    marks = {}
    for r in todays:
        mid = str(r["market_id"])
        if mid in p_yes_now:
            marks[mid] = round(p_yes_now[mid], 4)
        elif mid in old:
            marks[mid] = old[mid]  # market left the model (late evening): keep its last value
    state["marks"] = marks
    res = settled_results() if todays else {}
    pnl = 0.0
    for r in todays:
        mid = str(r["market_id"])
        if res.get(mid) is not None:
            pnl += (r["shares"] - r["cost"]) if won_side(r, res[mid]) else -r["cost"]
            continue
        p_side = r.get("p_side", 0.5) if mid not in marks else \
            (marks[mid] if r.get("side") == "YES" else 1 - marks[mid])
        pnl += p_side * r["shares"] - r["cost"]
    return pnl


def finish_order(state, oid, matched):
    """Order is no longer resting: write its fill (if any) to the ledger."""
    o = state["orders"].pop(oid, None)
    if not o:
        return
    if matched and matched > 0:
        state["entered"].append(o["key"])
        cost = round(matched * o["price"], 4)
        record({"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "market_id": o["market_id"],
                "city": o["city"], "date": o["date"], "bucket": o["bucket"], "side": o["side"],
                "price": o["price"], "shares": matched, "cost": cost, "p_side": o["p_side"],
                "p_no": o["p_side"] if o["side"] == "NO" else round(1 - o["p_side"], 4),
                "status": "filled", "strategy": "maker", "order_id": oid})
        print(f"FILLED {o['side']} {o['city']} {o['bucket']} {matched:g} sh @ {o['price']:.3f} = ${cost:.2f} "
              f"(model {o['p_side']:.0%})")


def cancel_orders(c, state, oids):
    if not oids:
        return
    try:
        c.cancel_orders(list(oids))
    except Exception as e:
        print(f"cancel failed ({str(e)[:100]}); orders expire by themselves within {MAKER_TTL_MIN:.0f} min")
        return
    for oid in oids:
        st, matched = order_state(c, oid)
        if st is None:
            continue
        if st not in ACTIVE:
            finish_order(state, oid, matched)


def near_band(b, side):
    """Cheap pre-check with the market's own best bid/ask (no order-book call).
    YES is bid at the YES best bid; NO at 1 - the YES best ask."""
    x = b.get("best_bid") if side == "YES" else b.get("best_ask")
    if x is None:
        return True  # unknown: look at the order book
    bid = float(x) if side == "YES" else 1 - float(x)
    return MAKER_MIN - 0.10 <= bid + MAKER_IMPROVE <= MAKER_MAX + 0.05


def maker_once(verbose=True):
    keys = bool(ENV.get("POLY_PRIVATE_KEY"))
    trading = LIVE and keys
    print("*** LIVE MODE: real limit orders ***" if trading else
          "Dry run (LIVE=no or no keys in .env): showing the orders it would place.")
    c = client() if keys else ClobClient(HOST, chain_id=137)
    state = load_state()

    # 1) what happened to the orders already in the book
    if trading:
        for oid in list(state["orders"]):
            o = state["orders"][oid]
            st, matched = order_state(c, oid)
            if st is None:
                if time.time() > o.get("expires", 0) + 3600:  # unreadable long after expiry
                    state["orders"].pop(oid)
                continue
            o["matched"] = matched
            if st not in ACTIVE or matched >= o["size"] - 1e-9:
                finish_order(state, oid, matched)
    entered = set(state["entered"])
    live_keys = {o["key"] for o in state["orders"].values()}

    # 2) what the model wants now, and at what price
    buckets = it.bucket_models(verbose)
    want = {}
    for b in buckets:
        for side, p in (("YES", b["p_yes"]), ("NO", 1 - b["p_yes"])):
            key = f"{b['market_id']}:{side}"
            if p >= (MAKER_YES if side == "YES" else MAKER_NO) and (key not in entered or key in live_keys):
                want[key] = (b, side, round(p, 4))
    quotes, outside, check = {}, [], []
    for key, (b, side, p) in want.items():
        if key not in live_keys and not near_band(b, side):
            outside.append(f"{side} {b['city']} {b['bucket']}")
        else:
            check.append(key)
    own_bids, own_asks = own_levels(state["orders"].values(),
                                    {str(b["market_id"]): (b["yes_token"], b["no_token"]) for b in buckets})
    tops = book_tops(c, [t for k in check for t in (want[k][0]["yes_token"], want[k][0]["no_token"])],
                     own_bids, own_asks)
    for key in check:
        b, side, p = want[key]
        tick = float(b.get("tick") or 0.01)
        try:
            bid, ask = side_quote(tops, b, side)
        except KeyError:
            continue  # order book did not load (already reported)
        price = maker_price(bid, ask, tick)
        if price is None:
            outside.append(f"{side} {b['city']} {b['bucket']} (bid {bid:.2f})")
            continue
        quotes[key] = (b, side, p, price, bid, ask, tick)
    if verbose:
        print(f"Model is sure enough on {len(want)} bucket-sides (YES >= {MAKER_YES:.0%}, NO >= {MAKER_NO:.0%}); "
              f"{len(quotes)} can be bid inside {MAKER_MIN:.2f}-{MAKER_MAX:.2f}, "
              f"{len(outside)} are priced outside that" + (f" (e.g. {', '.join(outside[:3])})" if outside else ""))

    # daily loss cap and STOP file: no new orders, and resting ones are cancelled
    day = day_pnl(ledger(), state, {str(b["market_id"]): b["p_yes"] for b in buckets})
    halt = ""
    if os.path.exists(STOP):
        halt = "STOP file found: no new orders (resting ones are cancelled)."
    elif day <= -LOSS_STOP:
        halt = (f"DAILY LOSS CAP: today's limit fills are at {day:+.2f}$ (settled results plus the model's "
                f"current odds; LOSS_STOP={LOSS_STOP:g}). No new orders until 00:00 UTC.")

    # 3) keep orders that are still right, cancel the rest
    if trading:
        stale = []
        for oid, o in state["orders"].items():
            k = o["key"]
            if halt:
                keep = False
            elif o.get("matched", 0) > 0:      # partly filled: let the rest fill while the model agrees
                keep = k in want
            else:  # keep while nobody bids above it and it is at most 1c over the next bid
                q = quotes.get(k)  # q[4] = best bid of everyone else, q[3] = what we would bid now
                keep = bool(q) and q[4] - q[6] / 2 <= o["price"] <= q[3] + q[6] / 2 \
                    and time.time() < o.get("expires", 0) - 90
            if keep:
                quotes[k] = None
                o.pop("cancel_requested", None)
            else:
                stale.append(oid)
        if stale and not halt:
            print(f"Cancelling {len(stale)} order(s) whose price moved or the model changed its mind.")
        cancel_orders(c, state, stale)
        for oid in stale:  # not confirmed yet: they expire by themselves
            if oid in state["orders"]:
                state["orders"][oid]["cancel_requested"] = True
        entered = set(state["entered"])

    # 4) limits
    rows = ledger()
    fills = [r for r in rows if r.get("status") == "filled"]
    today = datetime.now(timezone.utc).date().isoformat()
    resting = [o for o in state["orders"].values() if not o.get("cancel_requested")]
    spent_today = sum(r["cost"] for r in fills if r["ts"][:10] == today) + \
        sum(o["price"] * o["size"] for o in resting)
    cutoff = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
    open_cost = sum(r["cost"] for r in fills if r["date"] >= cutoff)
    per_city = {}
    for r in fills:
        per_city[(r["city"], r["date"])] = per_city.get((r["city"], r["date"]), 0) + 1
    for o in resting:
        if o.get("matched", 0) <= 0:
            per_city[(o["city"], o["date"])] = per_city.get((o["city"], o["date"]), 0) + 1
    bal = balance(c) if keys else None
    print(f"Balance {'n/a (no keys)' if bal is None else f'${bal:.2f}'} | resting orders {len(resting)}/{MAX_ORDERS} | "
          f"spent+reserved today ${spent_today:.2f}/{DAILY_MAX:.0f} | today's fills worth {day:+.2f}$ "
          f"(daily loss cap -{LOSS_STOP:g})")
    if halt:
        print(halt)

    # 5) new orders, most confident first
    held_filled = held_markets(resting=False)
    live_keys = {o["key"] for o in state["orders"].values()}
    for key, q in sorted(((k, v) for k, v in quotes.items() if v), key=lambda kv: -kv[1][2]):
        b, side, p, price, bid, ask, tick = q
        if key in entered:
            continue
        if str(b["market_id"]) in held_filled and key not in live_keys:
            continue  # the other bot already bought this market
        tag = f"{side} {b['city']} {b['date']} {b['bucket']}"
        if halt:
            break
        if len(resting) >= MAX_ORDERS:
            print(f"{MAX_ORDERS} orders already resting (MAX_ORDERS).")
            break
        if per_city.get((b["city"], b["date"]), 0) >= MAX_PER_CITY_DAY:
            if verbose:
                print(f"skip {tag}: {MAX_PER_CITY_DAY} already for this city/day")
            continue
        size = max(SHARES or 5, float(b.get("min_size") or 5))
        cost = round(size * price, 2)
        if spent_today + cost > DAILY_MAX or open_cost + cost > MAX_OPEN:
            print("Daily or open-position limit reached.")
            break
        reserved = sum(o["price"] * (o["size"] - o.get("matched", 0)) for o in resting)
        if bal is not None and reserved + cost > bal:
            print(f"Balance ${bal:.2f} too small for another order (${reserved:.2f} already reserved).")
            break
        line = (f"BID {tag} {size:g} sh @ {price:.3f} = ${cost:.2f} (model {p:.0%}; book {bid:.3f}/{ask:.3f}; "
                f"so far {b['observed']}°{b['unit']}, rest of day {b['rest']})")
        if not trading:
            print("[dry run] " + line)
            continue
        expires = int(time.time() + 60 + MAKER_TTL_MIN * 60)
        try:
            token = b["yes_token"] if side == "YES" else b["no_token"]
            order = c.create_order(buy_args(token, price, size, expires),
                                   PartialCreateOrderOptions(neg_risk=b.get("neg_risk")))
            order = fix_signature(order)
            resp = c.post_order(order, OrderType.GTD, post_only=True) if CLOB_V2 else c.post_order(order, OrderType.GTD)
        except Exception as e:
            print(f"ERROR {line}: {str(e)[:200]}")
            if is_sig_error(e):
                print("  signature problem: run  python live.py check")
            continue
        resp = resp if isinstance(resp, dict) else {"raw": str(resp)}
        oid = resp.get("orderID")
        if not resp.get("success") or not oid:
            print(f"NOT PLACED {line} -> {str(resp)[:200]}")
            continue
        o = {"key": key, "market_id": b["market_id"], "city": b["city"], "date": b["date"], "bucket": b["bucket"],
             "side": side, "price": price, "size": size, "p_side": p, "matched": 0.0, "expires": expires,
             "yes_token": b["yes_token"], "no_token": b["no_token"],
             "placed": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        state["orders"][oid] = o
        save_state(state)  # at once: a round cut short (timeout, Ctrl+C) must not lose track of it
        resting.append(o)
        spent_today += cost
        per_city[(b["city"], b["date"])] = per_city.get((b["city"], b["date"]), 0) + 1
        print("PLACED " + line)
    save_state(state)
    if resting:
        print("Resting orders: " + "; ".join(f"{o['side']} {o['city']} {o['bucket']} @ {o['price']:.3f}"
                                             + (f" ({o['matched']:g} filled)" if o.get("matched") else "")
                                             for o in resting))


# ---------------------------------------------------------------- ask (buy at the asking price)
def near_ask_band(b, side):
    """Cheap pre-check with the market's own best bid/ask (no order-book call).
    YES is bought at the YES best ask; NO at 1 - the YES best bid."""
    x = b.get("best_ask") if side == "YES" else b.get("best_bid")
    if x is None:
        return True  # unknown: look at the order book
    price = float(x) if side == "YES" else 1 - float(x)
    return ASK_MIN - 0.05 <= price <= ASK_MAX + 0.05


def fill_of(resp, size, limit):
    """(shares, dollars paid) of a fill-or-kill buy, from the exchange's answer: takingAmount is what we
    got, makingAmount what we paid. The exchange spends the order's whole dollar amount (size x limit), so a
    book cheaper than the limit gives MORE than `size` shares (live: 5.4 shares for $2.55 on a 0.51 limit).
    Without usable numbers: the order's size at its limit price."""
    try:
        got, paid = float(resp.get("takingAmount")), float(resp.get("makingAmount"))
        if size * 0.99 <= got <= size * 1.6 and 0 < paid <= size * limit + 0.01 and 0 < paid / got <= limit + 0.005:
            return round(got, 4), round(paid, 4)
    except (TypeError, ValueError):
        pass
    return size, round(size * limit, 4)


def ask_once(verbose=True):
    """One round of STRATEGY=ask: today's buckets the model is sure about (>= ASK_P), bought at the
    asking price when it is inside ASK_MIN-ASK_MAX. Fill or kill: nothing is left resting in the book."""
    keys = bool(ENV.get("POLY_PRIVATE_KEY"))
    trading = LIVE and keys
    print("*** LIVE MODE: real orders, bought at the asking price ***" if trading else
          "Dry run (LIVE=no or no keys in .env): showing what it would buy.")
    c = client() if keys else ClobClient(HOST, chain_id=137)
    state = load_state()
    if trading and state["orders"]:  # limit orders left over from STRATEGY=maker
        print(f"Cancelling {len(state['orders'])} limit order(s) left over from the maker strategy.")
        oids = list(state["orders"])
        cancel_orders(c, state, oids)
        for oid in oids:
            st, matched = order_state(c, oid)
            if oid in state["orders"] and st is not None and st not in ACTIVE:
                finish_order(state, oid, matched)
        save_state(state)
    entered = set(state["entered"])

    # 1) what the model is sure about, and what the market asks for it
    buckets = it.bucket_models(verbose)
    held = held_markets()
    want = {}
    for b in buckets:
        for side, p in (("YES", b["p_yes"]), ("NO", 1 - b["p_yes"])):
            key = f"{b['market_id']}:{side}"
            if p >= ASK_P and key not in entered and str(b["market_id"]) not in held:
                want[key] = (b, side, round(p, 4))
    quotes, outside, check = {}, [], []
    for key, (b, side, p) in want.items():
        if near_ask_band(b, side):
            check.append(key)
        else:
            outside.append(f"{side} {b['city']} {b['bucket']}")
    tops = book_tops(c, [t for k in check for t in (want[k][0]["yes_token"], want[k][0]["no_token"])])
    for key in check:
        b, side, p = want[key]
        try:
            bid, ask = side_quote(tops, b, side)
        except KeyError:
            continue  # order book did not load (already reported)
        if not ASK_MIN - 1e-9 <= ask <= min(ASK_MAX, p - ASK_EDGE) + 1e-9:
            outside.append(f"{side} {b['city']} {b['bucket']} (ask {ask:.2f})")
            continue
        limit = min(ASK_MAX, p - ASK_EDGE, ask + ASK_SLIP)  # a thin best ask: up to ASK_SLIP more for the rest
        # whole cents: Polymarket rejects a fill-or-kill buy whose dollar amount has more than 2 decimals
        limit = math.floor(limit * 100 + 1e-9) / 100
        if limit < ask - 1e-9:  # the ask sits between two cents (0.001 ticks): round it up
            limit = math.ceil(ask * 100 - 1e-9) / 100
        quotes[key] = (b, side, p, ask, round(limit, 2))
    if verbose:
        print(f"Model is sure enough on {len(want)} bucket-sides (>= {ASK_P:.0%}); {len(quotes)} are on sale inside "
              f"{ASK_MIN:.2f}-{ASK_MAX:.2f}, {len(outside)} are priced outside that"
              + (f" (e.g. {', '.join(outside[:3])})" if outside else ""))

    # 2) limits: STOP file, daily loss cap, daily and open money, per city, balance
    day = day_pnl(ledger(), state, {str(b["market_id"]): b["p_yes"] for b in buckets})
    halt = ""
    if os.path.exists(STOP):
        halt = "STOP file found: no new orders."
    elif day <= -LOSS_STOP:
        halt = (f"DAILY LOSS CAP: today's fills are at {day:+.2f}$ (settled results plus the model's current odds; "
                f"LOSS_STOP={LOSS_STOP:g}). No new orders until 00:00 UTC.")
    fills = [r for r in ledger() if r.get("status") == "filled"]
    today = datetime.now(timezone.utc).date().isoformat()
    spent_today = sum(r["cost"] for r in fills if r["ts"][:10] == today)
    bought_today = sum(1 for r in fills if r["ts"][:10] == today and r.get("strategy") == "ask")
    cutoff = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
    open_cost = sum(r["cost"] for r in fills if r["date"] >= cutoff)
    per_city = {}
    for r in fills:
        per_city[(r["city"], r["date"])] = per_city.get((r["city"], r["date"]), 0) + 1
    bal = balance(c) if keys else None
    print(f"Balance {'n/a (no keys)' if bal is None else f'${bal:.2f}'} | bought today {bought_today}, "
          f"spent today ${spent_today:.2f}/{DAILY_MAX:.0f} | today's fills worth {day:+.2f}$ (daily loss cap -{LOSS_STOP:g})")
    if halt:
        print(halt)

    # 3) buy, most confident first
    for key, (b, side, p, ask, limit) in sorted(quotes.items(), key=lambda kv: -kv[1][2]):
        tag = f"{side} {b['city']} {b['date']} {b['bucket']}"
        if halt:
            break
        if per_city.get((b["city"], b["date"]), 0) >= MAX_PER_CITY_DAY:
            if verbose:
                print(f"skip {tag}: {MAX_PER_CITY_DAY} already for this city/day")
            continue
        size = float(math.ceil(max(SHARES or 5, float(b.get("min_size") or 5)) - 1e-9))  # whole shares, see above
        cost = round(size * limit, 2)
        if spent_today + cost > DAILY_MAX or open_cost + cost > MAX_OPEN:
            print("Daily or open-position limit reached.")
            break
        if bal is not None and cost > bal:
            print(f"skip {tag}: up to ${cost:.2f} is more than the balance ${bal:.2f}")
            continue
        line = (f"BUY {tag} {size:g} sh, ask {ask:.3f}, limit {limit:.3f} = up to ${cost:.2f} (model {p:.0%}; "
                f"so far {b['observed']}°{b['unit']}, rest of day {b['rest']})")
        if not trading:
            print("[dry run] " + line)
            spent_today += cost
            per_city[(b["city"], b["date"])] = per_city.get((b["city"], b["date"]), 0) + 1
            continue
        try:
            token = b["yes_token"] if side == "YES" else b["no_token"]
            order = c.create_order(buy_args(token, limit, size), PartialCreateOrderOptions(neg_risk=b.get("neg_risk")))
            resp = c.post_order(fix_signature(order), OrderType.FOK)
        except Exception as e:  # also what a fill-or-kill that found too few shares at the price looks like
            print(f"NOT FILLED {line}: {str(e)[:200]}")
            if is_sig_error(e):
                print("  signature problem: run  python live.py check")
            continue
        resp = resp if isinstance(resp, dict) else {"raw": str(resp)}
        if not (resp.get("success") and str(resp.get("status") or "").lower() == "matched"):
            print(f"NOT FILLED {line} -> {str(resp)[:200]}")
            continue
        shares, paid = fill_of(resp, size, limit)
        price = round(paid / shares, 4)
        record({"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "market_id": b["market_id"],
                "city": b["city"], "date": b["date"], "bucket": b["bucket"], "side": side, "price": price,
                "shares": shares, "cost": paid, "p_side": p,
                "p_no": p if side == "NO" else round(1 - p, 4),
                "status": "filled", "strategy": "ask", "order_id": resp.get("orderID")})
        state["entered"].append(key)
        save_state(state)  # at once: a round cut short (timeout, Ctrl+C) must not buy it twice
        spent_today += paid
        open_cost += paid
        bought_today += 1
        if bal is not None:
            bal -= paid
        per_city[(b["city"], b["date"])] = per_city.get((b["city"], b["date"]), 0) + 1
        print(f"FILLED {tag} {shares:g} sh @ {price:.3f} = ${paid:.2f} (model {p:.0%}; "
              f"so far {b['observed']}°{b['unit']}, rest of day {b['rest']})")
    save_state(state)


def maker_cancel_all():
    """Cancel every limit order this bot placed (python live.py cancel)."""
    state = load_state()
    if not state["orders"]:
        print("No resting orders from this bot.")
        return
    c = client()
    oids = list(state["orders"])
    cancel_orders(c, state, oids)
    for oid in oids:
        st, matched = order_state(c, oid)
        if oid in state["orders"] and st is not None and st not in ACTIVE:
            finish_order(state, oid, matched)
    save_state(state)
    print(f"Asked Polymarket to cancel {len(oids)} order(s); {len(state['orders'])} still tracked.")


def short(a):
    return f"{a[:6]}...{a[-4:]}" if a and len(a) > 12 else str(a)


def check_addresses(c):
    """Is POLY_FUNDER the Polymarket wallet of this key? (public profile lookup)"""
    signer = c.get_address() if hasattr(c, "get_address") else None
    funder = ENV.get("POLY_FUNDER", "")
    print(f"Key's own address (signer): {short(signer)}")
    print(f"POLY_FUNDER in .env:        {short(funder)}  (type {ENV.get('POLY_SIGNATURE_TYPE', 1)})")
    prof = w.get_json(f"{w.GAMMA}/public-profile", {"address": funder}) if funder else None
    if prof and (prof.get("proxyWallet") or "").lower() == funder.lower():
        print(f"  OK: POLY_FUNDER is the Polymarket wallet of '{prof.get('name') or prof.get('pseudonym')}'")
    else:
        print("  PROBLEM: POLY_FUNDER is not a Polymarket wallet address.")
    if signer:
        sp = w.get_json(f"{w.GAMMA}/public-profile", {"address": signer})
        pw = (sp or {}).get("proxyWallet")
        if pw:
            same = pw.lower() == funder.lower()
            print(f"  Polymarket wallet for this key: {pw}" + ("  (matches)" if same else
                  "  <- put THIS in POLY_FUNDER"))


def fix_signature(order):
    """Old 'hexbytes' packages make the library write '0x0x...' signatures,
    which Polymarket rejects as invalid. Repair that."""
    sig = getattr(order, "signature", None)
    if isinstance(sig, str) and sig.startswith("0x0x"):
        order.signature = sig[2:]
    return order


def check_signing(c):
    import importlib.metadata as md
    vers = {}
    for pkg in ("py-clob-client-v2", "eth-account", "hexbytes", "eth-abi", "py-order-utils"):
        try:
            vers[pkg] = md.version(pkg)
        except Exception:
            vers[pkg] = "missing"
    print("Packages:", ", ".join(f"{k} {v}" for k, v in vers.items()))
    try:
        ev = w.fetch_events(closed=False)
        m = ev[0]["markets"][len(ev[0]["markets"]) // 2]
        order = c.create_order(buy_args(w.no_token(m), 0.5, 5),
                               PartialCreateOrderOptions(neg_risk=bool(m.get("negRisk"))))
        raw = getattr(order, "signature", "")
        fixed = fix_signature(order).signature
        ok = isinstance(fixed, str) and fixed.startswith("0x") and len(fixed) == 132
        print(f"Test order (not sent): signature {'OK' if ok else 'BAD'} "
              f"(starts {raw[:4]!r}, length {len(raw)}{', repaired' if raw != fixed else ''}); "
              f"signer {short(getattr(order, 'signer', ''))}, maker {short(getattr(order, 'maker', ''))}, "
              f"type {getattr(order, 'signatureType', '?')}")
    except Exception as e:
        print("Test order failed:", e)


def find_probe_market():
    """A NO token whose cheapest ask is far above 0.20, so a 5-share FOK buy
    at 0.20 cannot fill: Polymarket checks the signature and then kills it."""
    lev = ClobClient(HOST, chain_id=137)
    for e in w.fetch_events(closed=False)[:15]:
        for m in e.get("markets") or []:
            tok = w.no_token(m)
            if not tok:
                continue
            try:
                (ask, _), _ = best_ask(lev, tok)
            except Exception:
                continue
            if ask and ask >= 0.6:
                return {"no_token": tok, "neg_risk": bool(m.get("negRisk"))}, ask
    return None, None


def probe_types(current):
    p, ask = find_probe_market()
    if not p:
        print("Wallet type test: no suitable market found right now")
        return
    print(f"Wallet type test (5 shares at 0.20 vs ask {ask:.2f}: cannot fill, costs nothing):")
    good = None
    for st in [current] + [t for t in (2, 3, 1, 0) if t != current]:
        bal = None
        try:
            c = client(st)
            bal = balance(c)
            r = send(c, p, 0.20, 5)
            msg = str(r)
        except Exception as e:
            msg = str(e)
        ok = not is_sig_error(msg)
        btxt = "?" if bal is None else f"${bal:.2f}"
        print(f"  type {st} {SIG_NAMES[st]:28s} balance {btxt:>8s}  signature {'ACCEPTED' if ok else 'rejected'}"
              f"  ({msg[:90]})")
        if ok and good is None and bal:
            good = st
    if good is None:
        print("  No type accepted. Your POLY_PRIVATE_KEY is probably not the key that controls this "
              "Polymarket account: export it again on polymarket.com (Settings > Export private key).")
    elif good != current:
        save_sig_type(good)
    else:
        print(f"  Type {current} works.")


RPCS = ("https://polygon-bor-rpc.publicnode.com", "https://polygon-rpc.com", "https://1rpc.io/matic")
SAFE_FACTORY = "0xaacFeEa03eb1561C4e67d661e40682Bd20E3541b"
SAFE_INIT_HASH = "2bce2127ff07fb632d16c8347c4ebf501f4841168bed00d9e6ef715ddb6fcecf"
PROXY_FACTORY = "0xaB45c5A4B0c941a2F231C04C3f49182e1A254052"
PROXY_INIT_HASH = "d21df8dc65880a8606f09fe0ce3df9b8869287ab0b058be05aa9e8af6330a00b"


def rpc(method, params):
    import urllib.request
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    for url in RPCS:
        try:
            req = urllib.request.Request(url, body, {"Content-Type": "application/json",
                                                     "User-Agent": "weather-bot"})
            r = json.loads(urllib.request.urlopen(req, timeout=15).read())
            if "result" in r:
                return r["result"]
        except Exception:
            continue
    return None


def create2(factory, salt, init_hash):
    from eth_utils import keccak, to_checksum_address
    raw = keccak(b"\xff" + bytes.fromhex(factory[2:]) + salt + bytes.fromhex(init_hash))
    return to_checksum_address(raw[12:])


def diag():
    from eth_utils import keccak, to_checksum_address
    from eth_account import Account
    c = client(2)
    signer = to_checksum_address(c.get_address())
    funder = to_checksum_address(ENV.get("POLY_FUNDER"))
    sb = bytes.fromhex(signer[2:])
    safe = create2(SAFE_FACTORY, keccak(b"\x00" * 12 + sb), SAFE_INIT_HASH)
    proxy = create2(PROXY_FACTORY, keccak(sb), PROXY_INIT_HASH)
    print(f"signer (your key):        {signer}")
    print(f"POLY_FUNDER:              {funder}")
    print(f"Safe made for this key:   {safe}  {'= FUNDER' if safe == funder else ''}")
    print(f"Proxy made for this key:  {proxy}  {'= FUNDER' if proxy == funder else ''}")
    code = rpc("eth_getCode", [funder, "latest"])
    print(f"FUNDER contract code:     {'(could not reach Polygon)' if code is None else len(code) // 2 - 1} bytes")
    owners = rpc("eth_call", [{"to": funder, "data": "0xa0e67e2b"}, "latest"])  # getOwners()
    if owners and len(owners) > 130:
        b = bytes.fromhex(owners[2:])
        n = int.from_bytes(b[32:64], "big")
        lst = [to_checksum_address(b[64 + 32 * i + 12: 96 + 32 * i]) for i in range(n)]
        print(f"Safe owners:              {', '.join(lst)}  "
              f"{'(your key IS an owner)' if signer in lst else '<- your key is NOT an owner'}")
    else:
        print(f"Safe owners:              not a Safe or no answer ({str(owners)[:40]})")
    t = w.get_json(f"{HOST}/time")
    print(f"Clock: phone {int(time.time())}, Polymarket {t}")
    # sign a test order and verify it independently
    ev = w.fetch_events(closed=False)
    m = ev[0]["markets"][0]
    order = c.create_order(buy_args(w.no_token(m), 0.5, 5),
                           PartialCreateOrderOptions(neg_risk=bool(m.get("negRisk"))))
    from py_clob_client_v2.order_utils import exchange_order_builder_v2 as xb
    from eth_abi import encode as abi_encode
    cfg = clob.config.get_contract_config(137) if hasattr(clob, "config") else None
    import py_clob_client_v2.config as pcfg
    cfg = pcfg.get_contract_config(137)
    v3 = is_v2_position(w.no_token(m))
    ex = cfg.exchange_v3 if v3 else cfg.neg_risk_exchange_v2 if m.get("negRisk") else cfg.exchange_v2
    print(f"Market uses exchange {'V3' if v3 else 'V2'} ({ex})")
    dom = keccak(abi_encode(["bytes32", "bytes32", "bytes32", "uint256", "address"],
                            [xb.DOMAIN_TYPE_HASH, keccak(text="Polymarket CTF Exchange"),
                             keccak(text="3" if v3 else "2"), 137, ex]))
    o = order
    st = keccak(abi_encode(
        ["bytes32", "uint256", "address", "address", "uint256", "uint256", "uint256", "uint8", "uint8",
         "uint256", "bytes32", "bytes32"],
        [xb.ORDER_TYPE_HASH, int(o.salt), o.maker, o.signer, int(o.tokenId), int(o.makerAmount),
         int(o.takerAmount), int(o.side), int(o.signatureType), int(o.timestamp),
         bytes.fromhex(o.metadata[2:].zfill(64)), bytes.fromhex(o.builder[2:].zfill(64))]))
    digest = keccak(b"\x19\x01" + dom + st)
    rec = Account._recover_hash(digest, signature=bytes.fromhex(o.signature[2:]))
    print(f"Test signature recovers to {rec}  {'(OK)' if rec == signer else '<- WRONG: signing bug on this phone'}")
    print(f"Python {sys.version.split()[0]}")


def check():
    c = client()
    check_addresses(c)
    check_signing(c)
    probe_types(c.sig_type)
    print(f"Keys OK. USDC balance: ${balance(c):.2f}")
    if SHARES:
        print(f"Fixed size: {SHARES:g} shares per bet")
    if STRATEGY == "maker":
        print(f"STRATEGY=maker: limit orders, YES if model >= {MAKER_YES:.0%}, NO if model >= {MAKER_NO:.0%}, "
              f"price {MAKER_MIN:.2f}-{MAKER_MAX:.2f}, bid +{MAKER_IMPROVE:.2f} over the best bid, orders live "
              f"{MAKER_TTL_MIN:g} min, check every {MAKER_LOOP_MIN:g} min, max {MAX_ORDERS} resting, "
              f"daily loss cap -${LOSS_STOP:g}, highs from {it.START_HOUR}:00, lows from {it.LOW_START_HOUR}:00 local")
        print(cities_line())
    elif STRATEGY == "ask":
        print(f"STRATEGY=ask: buy at the asking price (fill or kill), YES or NO when the model is >= {ASK_P:.0%} sure "
              f"and the ask is {ASK_MIN:.2f}-{ASK_MAX:.2f} (and at least {ASK_EDGE * 100:g} points under the model's chance), "
              f"up to {ASK_SLIP:.2f} above a thin best ask, check every {MAKER_LOOP_MIN:g} min, "
              f"daily loss cap -${LOSS_STOP:g}, highs from {it.START_HOUR}:00, lows from {it.LOW_START_HOUR}:00 local")
        print(cities_line())
    else:
        print("STRATEGY=taker: buy NO at the asking price (old rule)")
    print(f"LIVE={'yes' if LIVE else 'no'}  DAILY_MAX=${DAILY_MAX:.0f}  "
          f"MAX_OPEN=${MAX_OPEN:.0f}  MAX_PER_CITY_DAY={MAX_PER_CITY_DAY}")


def report(days_back=10):
    """Every filled order scored against how its market settled."""
    rows = [r for r in ledger() if r.get("status") == "filled"]
    if not rows:
        print("No filled orders yet.")
        return
    first = min(r["date"] for r in rows)
    try:  # look back far enough to find how the oldest fill settled
        age = (datetime.now(timezone.utc).date() - datetime.fromisoformat(first).date()).days
        days_back = max(days_back, age + 2)
    except ValueError:
        pass
    res = {}
    for e in w.fetch_events(closed=True, days_back=days_back):
        for m in e.get("markets") or []:
            try:
                pr = [float(x) for x in json.loads(m.get("outcomePrices") or "[]")]
            except ValueError:
                continue
            if len(pr) == 2 and max(pr) > 0.99:
                res[str(m["id"])] = pr[0] < 0.5  # True = NO won
    by_day, kinds, lines, conf, cities = {}, {}, [], [], {}
    tot = {"n": 0, "won": 0, "lost": 0, "open": 0, "pnl": 0.0, "open_cost": 0.0, "spent": 0.0}
    for r in sorted(rows, key=lambda r: r["ts"]):
        nw = res.get(str(r["market_id"]))
        won = None if nw is None else won_side(r, nw)
        side = r.get("side", "NO")
        shares, cost = r["shares"], r["cost"]
        kind = ("limit " + side) if r.get("strategy") == "maker" else \
            ("ask " + side) if r.get("strategy") == "ask" else \
            ("same-day" if r["date"] <= r["ts"][:10] else "day-ahead")
        pnl = None if won is None else (shares * 1.0 - cost if won else -cost)
        tag = "open" if won is None else "WON" if won else "LOST"
        pn = r.get("p_side", r.get("p_no"))
        lines.append(f"{r['ts'][5:16].replace('T', ' ')}  {r['city'][:14]:14s} {r['date'][5:]} {r['bucket'][:15]:15s} {side:3s} {r['price']:.2f} x{shares:g}  "
                     f"{tag:4s} {'' if pnl is None else f'{pnl:+.2f}'}  P({side.lower()}) {'?' if pn is None else f'{pn:.0%}'} ({kind})")
        if won is not None and pn is not None:
            conf.append((pn, r["price"], won, pnl))
        groups = [tot]
        for key, bucket in ((r["ts"][:10], by_day), (kind, kinds), (r["city"], cities)):
            groups.append(bucket.setdefault(key, {"n": 0, "won": 0, "lost": 0, "open": 0, "pnl": 0.0,
                                                  "open_cost": 0.0, "spent": 0.0}))
        for t in groups:
            t["n"] += 1
            t["spent"] += cost
            if won is None:
                t["open"] += 1
                t["open_cost"] += cost
            else:
                t["won" if won else "lost"] += 1
                t["pnl"] += pnl
    print("\n".join(lines))
    def show(title, groups):
        print(f"\n{title}")
        for k, d in sorted(groups.items()):
            done = d["won"] + d["lost"]
            wr = f"{100 * d['won'] / done:3.0f}%" if done else "  - "
            print(f"  {k:14s} bets {d['n']:3d}  won {d['won']:2d} lost {d['lost']:2d} open {d['open']:2d}  win {wr}  "
                  f"settled P&L {d['pnl']:+7.2f}  spent ${d['spent']:.2f}  still open ${d['open_cost']:.2f}")
    show("By day placed:", by_day)
    show("By type:", kinds)
    show("By city:", cities)
    if conf:
        print("\nDoes the model's confidence predict the result? (settled bets)")
        for lo, hi, name in ((0, 0.80, "under 80%"), (0.80, 0.90, "80-90%"), (0.90, 0.95, "90-95%"),
                             (0.95, 1.01, "95% or more")):
            t = [x for x in conf if lo <= x[0] < hi]
            if t:
                print(f"  model said {name:12s} bets {len(t):3d}  won {sum(x[2] for x in t):3d}  "
                      f"win {100 * sum(x[2] for x in t) / len(t):4.0f}%  P&L {sum(x[3] for x in t):+6.2f}")

    done = tot["won"] + tot["lost"]
    print(f"\nTOTAL: {tot['n']} bets, spent ${tot['spent']:.2f}; settled {done} "
          f"(won {tot['won']}, lost {tot['lost']}, win rate {100 * tot['won'] / done if done else 0:.0f}%), "
          f"settled P&L {tot['pnl']:+.2f}; {tot['open']} still open (${tot['open_cost']:.2f} at risk). Fees not included.")


_LOCK = None


def single_instance():
    """Only one copy may trade: two copies share one order list, so they would
    place the same orders twice and lose track of each other's orders."""
    global _LOCK
    import fcntl
    os.makedirs(w.HOME, exist_ok=True)
    f = os.fdopen(os.open(os.path.join(w.HOME, f"live{'_' + TAG if TAG else ''}.lock"), os.O_RDWR | os.O_CREAT, 0o600), "r+")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        pid = f.read().strip()
        print(f"Another copy of the bot is already running{f' (process {pid})' if pid else ''}. Run only one.\n"
              f"To restart it:  pkill -f live.py   then start it again.")
        sys.exit(1)
    f.seek(0)
    f.truncate()
    f.write(str(os.getpid()))
    f.flush()
    _LOCK = f  # held until this process ends (even if it is killed)


def main_loop():
    import signal

    maker = STRATEGY == "maker"
    ask = STRATEGY == "ask"
    loop_min = MAKER_LOOP_MIN if (maker or ask) else w.LOOP_MINUTES
    limit_s = int(max(4, min(15, loop_min * 2)) * 60)
    can_cancel = maker and LIVE and bool(ENV.get("POLY_PRIVATE_KEY"))

    def _too_long(*_):
        raise TimeoutError(f"round took over {limit_s // 60} minutes (slow network?) - skipped")

    def _term(*_):  # pkill or a closed Termux session: stop like Ctrl+C, so resting orders get cancelled
        raise KeyboardInterrupt

    def say(*a):
        try:
            print(*a, flush=True)
        except OSError:  # nobody reads the output any more (Ctrl+C also stops tee): carry on quietly
            sys.stdout = sys.stderr = open(os.devnull, "w")

    def stop():
        # a second Ctrl+C or pkill must not cut the cancel short; a minute at most
        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(sig, signal.SIG_IGN)
        if can_cancel:
            signal.alarm(60)
            try:
                say("Stopping: cancelling resting orders...")
                maker_cancel_all()
            except BaseException as e:
                say("cancel failed:", e, "- they expire by themselves within", MAKER_TTL_MIN, "min")
            finally:
                signal.alarm(0)
        say("Bot stopped.")
        raise SystemExit(0)

    signal.signal(signal.SIGALRM, _too_long)
    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGHUP, _term)
    name = "limit orders (maker)" if maker else "buy at the asking price (ask)" if ask else "buy at the ask (taker)"
    say(f"Strategy: {name}, every {loop_min:g} min. Ctrl+C or pkill stops the bot"
        + (" and cancels its resting orders." if maker else "."))
    if ask:
        say(f"Buys YES or NO when the model is >= {ASK_P:.0%} sure and the ask is {ASK_MIN:.2f}-{ASK_MAX:.2f}; "
            f"highs from {it.START_HOUR}:00, lows from {it.LOW_START_HOUR}:00 local; max {MAX_PER_CITY_DAY} per city/day, "
            f"${DAILY_MAX:g} a day, daily loss cap -${LOSS_STOP:g}")
    say(cities_line())
    while True:
        start = time.time()
        try:
            try:
                print(datetime.now().strftime("\n=== %Y-%m-%d %H:%M"), flush=True)
                signal.alarm(limit_s)
                try:
                    maker_once() if maker else ask_once() if ask else trade_once()
                finally:
                    signal.alarm(0)
            except (KeyboardInterrupt, BrokenPipeError):
                raise
            except BaseException as e:
                print("run failed:", e, flush=True)
            nxt = start + loop_min * 60
            print(datetime.fromtimestamp(nxt).strftime("next round at %H:%M"), flush=True)
            while time.time() < nxt:  # short naps so a phone that slept catches up at once
                time.sleep(min(60, max(1, nxt - time.time())))
        except (KeyboardInterrupt, BrokenPipeError):  # Ctrl+C, pkill, or the log/session is gone
            stop()


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "loop"
    if cmd == "check":
        check()
    elif cmd == "report":
        report()
    elif cmd == "diag":
        diag()
    elif cmd == "cancel":
        single_instance()
        maker_cancel_all()
    elif cmd == "once":
        single_instance()
        maker_once() if STRATEGY == "maker" else ask_once() if STRATEGY == "ask" else trade_once()
    else:
        single_instance()
        main_loop()
