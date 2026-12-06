#!/usr/bin/env python3
"""Stage 1: verify every external API the bot depends on, from THIS device.

Standard library only, so it runs on a fresh Termux install before anything
else is set up:

    python verify_apis.py              # all checks, human-readable table
    python verify_apis.py --json       # also write data/api_verification_<UTC date>.json

It never places orders and never needs a private key. If TELEGRAM_BOT_TOKEN is
set in the environment it calls getMe (the token is never printed).

Exit codes: 0 = all required checks passed and this IP may open positions;
            1 = at least one required API check failed;
            2 = APIs fine, but this location is NOT eligible to open positions.
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

UA = "polymarket-weather-bot/0.1 (stage1 verify)"
GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
DATA = "https://data-api.polymarket.com"
GEOBLOCK = "https://polymarket.com/api/geoblock"
WEATHER_TAG_SLUG = "weather"

# Restricted jurisdictions as published at docs.polymarket.com/api-reference/geoblock
# (read 2026-12-06). The bot treats ALL of these, including "frontend only" ones,
# as not eligible to open positions. Re-check the page before going live.
BLOCKED = {"IR", "SY", "CU", "KP", "UA-43", "UA-14", "UA-09"}
CLOSE_ONLY = {
    "AR", "AU", "BY", "BE", "BI", "BR", "CA-BC", "CA-ON", "CA-AB", "CA-QC", "CF", "CD", "ET", "FR",
    "DE", "IQ", "IT", "LB", "LY", "MM", "NZ", "NI", "KP", "PL", "RU", "SG", "SO", "SK", "SI", "SS",
    "SD", "TW", "TH", "GB", "US", "UM", "VE", "YE", "ZW",
}
CLOSE_ONLY_FRONTEND = {"IE", "JP", "MT", "NL", "KR"}


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

class HttpError(Exception):
    def __init__(self, status: int, body: str):
        super().__init__(f"HTTP {status}: {body[:200]}")
        self.status = status
        self.body = body


def http(url: str, *, method: str = "GET", body=None, timeout: float = 30, retries: int = 2):
    """Return (parsed JSON or text, seconds). Retries 429/5xx/network errors."""
    data = json.dumps(body).encode() if body is not None else None
    headers = {"User-Agent": UA, "Accept-Encoding": "gzip", "Accept": "application/json, text/plain, */*"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    last_exc = None
    for attempt in range(retries + 1):
        t0 = time.time()
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                text = raw.decode("utf-8", errors="replace")
                dt = time.time() - t0
                ctype = r.headers.get("Content-Type", "")
                if "json" in ctype or text[:1] in "[{":
                    try:
                        return json.loads(text), dt
                    except json.JSONDecodeError:
                        pass
                return text, dt
        except urllib.error.HTTPError as e:
            raw = e.read()
            if e.headers.get("Content-Encoding") == "gzip":
                try:
                    raw = gzip.decompress(raw)
                except OSError:
                    pass
            last_exc = HttpError(e.code, raw.decode("utf-8", errors="replace"))
            if e.code not in (429, 500, 502, 503, 504):
                raise last_exc
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            last_exc = e
        time.sleep(1.5 * (attempt + 1))
    raise last_exc


# ---------------------------------------------------------------------------
# Check runner
# ---------------------------------------------------------------------------

RESULTS: list[dict] = []
CTX: dict = {}


def check(name: str, required: bool = True):
    def deco(fn):
        def run():
            t0 = time.time()
            try:
                detail = fn()
                RESULTS.append({"check": name, "ok": True, "required": required,
                                "seconds": round(time.time() - t0, 2), "detail": detail})
            except Exception as e:  # noqa: BLE001 - report every failure, keep going
                RESULTS.append({"check": name, "ok": False, "required": required,
                                "seconds": round(time.time() - t0, 2), "detail": f"{type(e).__name__}: {e}"})
        run.__name__ = fn.__name__
        CHECKS.append(run)
        return run
    return deco


CHECKS: list = []


def expect(cond: bool, msg: str):
    if not cond:
        raise AssertionError(msg)


# ---------------------------------------------------------------------------
# Polymarket
# ---------------------------------------------------------------------------

@check("Gamma: weather tag")
def gamma_tag():
    tag, _ = http(f"{GAMMA}/tags/slug/{WEATHER_TAG_SLUG}")
    expect(isinstance(tag, dict) and tag.get("id"), "no tag id")
    CTX["tag_id"] = tag["id"]
    return f"tag_id={tag['id']}"


@check("Gamma: open daily temperature events")
def gamma_events():
    events, offset = [], 0
    while offset < 2000:
        page, _ = http(f"{GAMMA}/events?tag_id={CTX['tag_id']}&closed=false&limit=100&offset={offset}")
        if not page:
            break
        events += page
        offset += 100
    daily = [e for e in events if e.get("slug", "").startswith(("highest-temperature-in-", "lowest-temperature-in-"))]
    expect(daily, "no daily temperature events found")
    # pick the most liquid one with an order book for the CLOB checks
    daily.sort(key=lambda e: float(e.get("liquidity") or 0), reverse=True)
    ev = daily[0]
    mk = max(ev["markets"], key=lambda m: float(m.get("volume24hr") or 0))
    CTX["event"], CTX["market"] = ev, mk
    CTX["yes_token"], CTX["no_token"] = json.loads(mk["clobTokenIds"])
    highs = sum(e["slug"].startswith("highest") for e in daily)
    return f"{len(events)} weather events, {highs} daily-high + {len(daily) - highs} daily-low; sample {ev['slug']}"


@check("Gamma: settlement rules + fee schedule present")
def gamma_rules():
    ev, mk = CTX["event"], CTX["market"]
    desc = ev.get("description") or ""
    expect(len(desc) > 200, "event description (rules) missing")
    src = ev.get("resolutionSource") or ""
    station = re.search(r"ids=([A-Z0-9]{4})", src)
    fee = mk.get("feeSchedule") or {}
    expect("rate" in fee, "feeSchedule missing")
    return (f"source={'METAR ' + station.group(1) if station else src[:60] or 'see description'}; "
            f"fee rate={fee.get('rate')} exp={fee.get('exponent')} takerOnly={fee.get('takerOnly')}; "
            f"tick={mk.get('orderPriceMinTickSize')} min_size={mk.get('orderMinSize')} negRisk={mk.get('negRisk')}")


@check("CLOB: server time + version")
def clob_time():
    t, _ = http(f"{CLOB}/time")
    v, _ = http(f"{CLOB}/version")
    server = int(t) if not isinstance(t, dict) else int(t.get("time", 0))
    skew = abs(time.time() - server)
    expect(skew < 30, f"device clock is off by {skew:.0f}s: fix it, signed requests need an accurate clock")
    return f"version={v.get('version') if isinstance(v, dict) else v}, clock skew {skew:.1f}s"


@check("CLOB: order book (GET /book)")
def clob_book():
    b, _ = http(f"{CLOB}/book?token_id={CTX['yes_token']}")
    expect("bids" in b and "asks" in b, "bad book shape")
    bids = sorted((float(x["price"]) for x in b["bids"]), reverse=True)
    asks = sorted(float(x["price"]) for x in b["asks"])
    return (f"best bid {bids[0] if bids else None} / best ask {asks[0] if asks else None}; "
            f"tick={b.get('tick_size')} min={b.get('min_order_size')} (levels are NOT sorted best-first)")


@check("CLOB: batch books (POST /books)")
def clob_books():
    r, _ = http(f"{CLOB}/books", method="POST",
                body=[{"token_id": CTX["yes_token"]}, {"token_id": CTX["no_token"]}])
    expect(isinstance(r, list) and len(r) == 2, "expected 2 books")
    return "2 books returned"


@check("CLOB: fee-rate / tick-size / neg-risk / clob-markets")
def clob_meta():
    tok, cid = CTX["yes_token"], CTX["market"]["conditionId"]
    fee, _ = http(f"{CLOB}/fee-rate?token_id={tok}")
    tick, _ = http(f"{CLOB}/tick-size?token_id={tok}")
    nr, _ = http(f"{CLOB}/neg-risk?token_id={tok}")
    cm, _ = http(f"{CLOB}/clob-markets/{cid}")
    fd = cm.get("fd") or {}
    return (f"base_fee={fee.get('base_fee')} tick={tick.get('minimum_tick_size')} neg_risk={nr.get('neg_risk')} "
            f"fee detail r={fd.get('r')} e={fd.get('e')} takerOnly={fd.get('to')} v={cm.get('v')}")


@check("CLOB: price history (GET /prices-history)")
def clob_history():
    start = int(time.time()) - 3 * 86400
    h, _ = http(f"{CLOB}/prices-history?market={CTX['yes_token']}&startTs={start}&fidelity=60")
    pts = h.get("history", [])
    expect(pts, "no history points")
    return f"{len(pts)} hourly points (trade/mid prices, not executable asks)"


@check("Data API v2: trades + positions")
def data_api():
    cid = CTX["market"]["conditionId"]
    tr, _ = http(f"{DATA}/v2/trades?condition={cid}&limit=1")
    rows = tr.get("data") or []
    expect(rows, "no trades returned")
    wallet = os.environ.get("POLY_FUNDER_ADDRESS") or rows[0]["proxy_wallet"]
    pos, _ = http(f"{DATA}/v2/positions?user={wallet}&limit=1")
    expect("data" in pos, "positions envelope missing")
    whose = "your wallet" if os.environ.get("POLY_FUNDER_ADDRESS") else "a public wallet"
    return f"v2 envelope OK; positions read for {whose}"


@check("Geoblock: this device's IP", required=True)
def geoblock():
    g, _ = http(GEOBLOCK)
    country, region = (g.get("country") or "").upper(), (g.get("region") or "").upper()
    sub = f"{country}-{region}" if region else country
    if g.get("blocked") or country in BLOCKED or sub in BLOCKED:
        status = "BLOCKED"
    elif country in CLOSE_ONLY or sub in CLOSE_ONLY:
        status = "CLOSE_ONLY"
    elif country in CLOSE_ONLY_FRONTEND or sub in CLOSE_ONLY_FRONTEND:
        status = "CLOSE_ONLY_FRONTEND"
    else:
        status = "NOT_LISTED"
    CTX["eligible"] = status == "NOT_LISTED" and not g.get("blocked")
    return (f"blocked={g.get('blocked')} country={country} region={region} -> {status}. "
            f"{'May open positions (still confirm local law).' if CTX['eligible'] else 'NOT eligible to open positions: live trading stays disabled.'}")


# ---------------------------------------------------------------------------
# Weather data
# ---------------------------------------------------------------------------

@check("aviationweather.gov: METAR (settlement source)")
def metar():
    txt, _ = http("https://aviationweather.gov/api/data/metar?ids=KLGA,EGLC&format=raw&hours=3")
    lines = [ln for ln in str(txt).splitlines() if ln.strip()]
    expect(lines, "no METAR lines")
    us = [ln for ln in lines if " KLGA " in f" {ln} "]
    tgroup = any(re.search(r"\bT[01]\d{3}[01]\d{3}\b", ln) for ln in us)
    return f"{len(lines)} reports; KLGA T-group present={tgroup}"


@check("aviationweather.gov: station info")
def stationinfo():
    r, _ = http("https://aviationweather.gov/api/data/stationinfo?ids=KLGA,EGLC&format=json")
    expect(isinstance(r, list) and len(r) == 2, "station info missing")
    return ", ".join(f"{s['icaoId']} {s['lat']},{s['lon']} elev {s['elev']}m" for s in r)


@check("Open-Meteo: ensemble (ECMWF/GFS/ICON/GEM members)")
def om_ensemble():
    out = []
    for model in ("ecmwf_ifs025", "gfs025", "icon_seamless", "gem_global"):
        d, _ = http("https://ensemble-api.open-meteo.com/v1/ensemble?latitude=40.7794&longitude=-73.8803"
                    f"&hourly=temperature_2m&forecast_days=2&timezone=GMT&models={model}")
        n = sum(1 for k in d.get("hourly", {}) if k.startswith("temperature_2m"))
        expect(n > 1, f"{model}: no members")
        out.append(f"{model}={n}")
    return " ".join(out)


@check("Open-Meteo: deterministic multi-model forecast")
def om_forecast():
    d, _ = http("https://api.open-meteo.com/v1/forecast?latitude=40.7794&longitude=-73.8803"
                "&daily=temperature_2m_max&forecast_days=2&timezone=America/New_York"
                "&models=ecmwf_ifs025,gfs_seamless,icon_seamless")
    keys = [k for k in d.get("daily", {}) if k.startswith("temperature_2m_max")]
    expect(len(keys) == 3, "expected 3 models")
    return f"{len(keys)} models"


@check("Open-Meteo: previous runs (forecast vintages, no look-ahead)", required=False)
def om_previous():
    d, _ = http("https://previous-runs-api.open-meteo.com/v1/forecast?latitude=40.7794&longitude=-73.8803"
                "&hourly=temperature_2m,temperature_2m_previous_day1&past_days=2&forecast_days=1"
                "&timezone=GMT&models=gfs_seamless")
    expect("temperature_2m_previous_day1" in d.get("hourly", {}), "previous_day1 missing")
    return "temperature_2m_previous_dayN available"


@check("Open-Meteo: historical forecast archive", required=False)
def om_hist():
    day = (datetime.now(timezone.utc) - timedelta(days=30)).date().isoformat()
    d, _ = http("https://historical-forecast-api.open-meteo.com/v1/forecast?latitude=40.7794&longitude=-73.8803"
                f"&hourly=temperature_2m&start_date={day}&end_date={day}&models=ecmwf_ifs025&timezone=GMT")
    expect(len(d.get("hourly", {}).get("time", [])) == 24, "expected 24 hours")
    return f"24 hours for {day}"


@check("IEM: historical METAR archive (backtest settlement)", required=False)
def iem():
    d = (datetime.now(timezone.utc) - timedelta(days=30)).date()
    url = ("https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py?station=LGA&data=metar"
           f"&year1={d.year}&month1={d.month}&day1={d.day}&year2={d.year}&month2={d.month}&day2={d.day}"
           "&tz=Etc/UTC&format=onlycomma&latlon=no&report_type=3")
    txt, _ = http(url, timeout=60)
    rows = [ln for ln in str(txt).splitlines()[1:] if ln.strip()]
    expect(len(rows) >= 20, f"only {len(rows)} rows")
    return f"{len(rows)} routine reports for KLGA on {d}"


@check("NWS: latest observation (US backup)", required=False)
def nws():
    d, _ = http("https://api.weather.gov/stations/KLGA/observations/latest")
    p = d["properties"]
    return f"{p['timestamp']} temp={p['temperature']['value']} C"


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------

@check("Telegram Bot API", required=False)
def telegram():
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        try:
            http("https://api.telegram.org/bot0:dummy/getMe", retries=0)
        except HttpError as e:
            expect(e.status in (401, 404), f"unexpected HTTP {e.status}")
            return "reachable (set TELEGRAM_BOT_TOKEN to test your bot)"
        return "reachable"
    me, _ = http(f"https://api.telegram.org/bot{token}/getMe", retries=0)
    expect(me.get("ok"), "getMe failed")
    return f"bot @{me['result'].get('username')} OK"


# ---------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--json", action="store_true", help="write a JSON report to data/")
    args = ap.parse_args()

    for fn in CHECKS:
        fn()
        # Downstream Polymarket checks need the event found by the Gamma check.
        if fn.__name__ == "gamma_events" and not RESULTS[-1]["ok"]:
            print("Gamma event discovery failed; skipping dependent checks.")
            break

    width = max(len(r["check"]) for r in RESULTS)
    for r in RESULTS:
        flag = "PASS" if r["ok"] else ("FAIL" if r["required"] else "WARN")
        print(f"[{flag}] {r['check']:<{width}}  {r['seconds']:>5.1f}s  {r['detail']}")

    failed = [r for r in RESULTS if r["required"] and not r["ok"]]
    eligible = CTX.get("eligible", False)
    print()
    print(f"Required checks failed: {len(failed)}.  Location eligible to open positions: {eligible}.")
    print("Eligibility here is only the IP check. You must also confirm your local law and Polymarket's terms.")

    if args.json:
        out = Path(__file__).resolve().parent / "data"
        out.mkdir(exist_ok=True)
        path = out / f"api_verification_{datetime.now(timezone.utc):%Y%m%d}.json"
        path.write_text(json.dumps({"run_at": datetime.now(timezone.utc).isoformat(),
                                    "results": RESULTS, "eligible": eligible}, indent=2))
        print(f"Report written to {path}")

    if failed:
        return 1
    return 0 if eligible else 2


if __name__ == "__main__":
    sys.exit(main())
