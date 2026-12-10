"""LIVE trading for the weather NO strategy in weather_no.py. REAL MONEY.

    python live.py check     # test your keys and show your balance (no trading)
    python live.py once      # one scan; orders only if LIVE=yes in .env
    python live.py           # scan every 30 minutes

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
Create a file named STOP in ~/weather_no_data/ to block all new orders.

Orders are fill-or-kill limit orders: they fill completely at the checked
price or not at all. Nothing is left resting on the book.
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
    return env


ENV = load_env()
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


try:  # Polymarket's current library (CLOB v2); the old one is rejected now
    import py_clob_client_v2 as clob
    from py_clob_client_v2 import ClobClient, OrderArgs, OrderType, PartialCreateOrderOptions
    from py_clob_client_v2 import AssetType, BalanceAllowanceParams
    CLOB_V2 = True
except ImportError:
    from py_clob_client.client import ClobClient
    from py_clob_client.clob_types import (OrderArgs, OrderType, PartialCreateOrderOptions,
                                           AssetType, BalanceAllowanceParams)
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


def buy_args(token, price, size):
    if is_v2_position(token):
        return OrderArgs(position_id=str(token), price=price, size=size, side="BUY")
    return OrderArgs(token_id=str(token), price=price, size=size, side="BUY")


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
    print(f"LIVE={'yes' if LIVE else 'no'}  STAKE=${STAKE:.0f}-{STAKE_MAX:.0f} (Kelly x{KELLY}, max {MAX_RISK_PCT}% of balance)  DAILY_MAX=${DAILY_MAX:.0f}  "
          f"MAX_OPEN=${MAX_OPEN:.0f}  MAX_PER_CITY_DAY={MAX_PER_CITY_DAY}")


def report(days_back=10):
    """Every filled order scored against how its market settled."""
    rows = [r for r in ledger() if r.get("status") == "filled"]
    if not rows:
        print("No filled orders yet.")
        return
    first = min(r["date"] for r in rows)
    res = {}
    for e in w.fetch_events(closed=True, days_back=days_back):
        for m in e.get("markets") or []:
            try:
                pr = [float(x) for x in json.loads(m.get("outcomePrices") or "[]")]
            except ValueError:
                continue
            if len(pr) == 2 and max(pr) > 0.99:
                res[str(m["id"])] = pr[0] < 0.5  # True = NO won
    by_day, kinds, lines, conf = {}, {}, [], []
    tot = {"n": 0, "won": 0, "lost": 0, "open": 0, "pnl": 0.0, "open_cost": 0.0, "spent": 0.0}
    for r in sorted(rows, key=lambda r: r["ts"]):
        won = res.get(str(r["market_id"]))
        shares, cost = r["shares"], r["cost"]
        kind = "same-day" if r["date"] <= r["ts"][:10] else "day-ahead"
        pnl = None if won is None else (shares * 1.0 - cost if won else -cost)
        tag = "open" if won is None else "WON" if won else "LOST"
        pn = r.get("p_no")
        lines.append(f"{r['ts'][5:16].replace('T', ' ')}  {r['city'][:14]:14s} {r['date'][5:]} {r['bucket'][:15]:15s} NO {r['price']:.2f} x{shares:g}  "
                     f"{tag:4s} {'' if pnl is None else f'{pnl:+.2f}'}  P(no) {'?' if pn is None else f'{pn:.0%}'} ({kind})")
        if won is not None and pn is not None:
            conf.append((pn, r["price"], won, pnl))
        groups = [tot]
        for key, bucket in ((r["ts"][:10], by_day), (kind, kinds)):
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
            print(f"  {k:10s} bets {d['n']:3d}  won {d['won']:2d} lost {d['lost']:2d} open {d['open']:2d}  win {wr}  "
                  f"settled P&L {d['pnl']:+7.2f}  spent ${d['spent']:.2f}  still open ${d['open_cost']:.2f}")
    show("By day placed:", by_day)
    show("By type:", kinds)
    if conf:
        print("\nDoes the model's confidence predict the result? (settled bets)")
        for lo, hi, name in ((0, 0.90, "under 90%"), (0.90, 0.95, "90-95%"), (0.95, 1.01, "95% or more")):
            t = [x for x in conf if lo <= x[0] < hi]
            if t:
                print(f"  model said {name:12s} bets {len(t):3d}  won {sum(x[2] for x in t):3d}  "
                      f"win {100 * sum(x[2] for x in t) / len(t):4.0f}%  P&L {sum(x[3] for x in t):+6.2f}")
        t = [x for x in conf if x[0] >= 0.95 and 0.47 <= x[1] <= 0.65]
        print(f"\nNew rules (model >= 95% AND price 0.47-0.65) would have taken {len(t)} of {len(conf)} bets"
              + (f": won {sum(x[2] for x in t)}, P&L {sum(x[3] for x in t):+.2f}" if t else ""))
    done = tot["won"] + tot["lost"]
    print(f"\nTOTAL: {tot['n']} bets, spent ${tot['spent']:.2f}; settled {done} "
          f"(won {tot['won']}, lost {tot['lost']}, win rate {100 * tot['won'] / done if done else 0:.0f}%), "
          f"settled P&L {tot['pnl']:+.2f}; {tot['open']} still open (${tot['open_cost']:.2f} at risk). Fees not included.")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "loop"
    if cmd == "check":
        check()
    elif cmd == "report":
        report()
    elif cmd == "diag":
        diag()
    elif cmd == "once":
        trade_once()
    else:
        import signal

        def _too_long(*_):
            raise TimeoutError("round took over 15 minutes (slow network?) - skipped")

        signal.signal(signal.SIGALRM, _too_long)
        while True:
            start = time.time()
            print(datetime.now().strftime("\n=== %Y-%m-%d %H:%M"), flush=True)
            signal.alarm(15 * 60)
            try:
                trade_once()
            except BaseException as e:
                if isinstance(e, KeyboardInterrupt):
                    raise
                print("run failed:", e, flush=True)
            finally:
                signal.alarm(0)
            nxt = start + w.LOOP_MINUTES * 60
            print(datetime.fromtimestamp(nxt).strftime("next round at %H:%M"), flush=True)
            while time.time() < nxt:  # short naps so a phone that slept catches up at once
                time.sleep(min(60, max(1, nxt - time.time())))
