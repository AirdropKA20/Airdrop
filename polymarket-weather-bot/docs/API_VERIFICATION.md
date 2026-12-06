# Stage 1: API verification record

Verified on **2026-12-06** from a cloud test machine (US datacenter IP). Every
endpoint below was called live unless marked *docs/SDK only*. Re-run the same
checks on your phone with:

```bash
python verify_apis.py --json
```

Result of the run on 2026-12-06: **19/19 checks passed**. The location check
reported `blocked=true, country=US` for the test machine. That is expected: it
is a US datacenter. Your phone's result is the one that matters.

---

## 1. Polymarket

### Gamma API (market discovery): `https://gamma-api.polymarket.com`, no auth

| Endpoint | Used for | Result |
|---|---|---|
| `GET /tags/slug/weather` | Weather tag id | `id = 84` |
| `GET /events?tag_id=84&closed=false&limit=100&offset=N` | All open weather events | 312 events: **148 daily-high, 91 daily-low**, 7 precipitation (weekly/monthly), 66 other (earthquakes, hurricanes, ...) |
| `GET /events?slug=<slug>` | One event (resolved ones too) | Resolved buckets show `outcomePrices ["1","0"]`, `resolutionStatus "resolved"` |

Gotchas found:
- **`limit` above 50 requires `Accept-Encoding: gzip`.** Otherwise the API
  returns `{"error":"gzip_required"}`.
- Event fields used: `id, slug, title, description` (the full settlement
  rules), `resolutionSource, endDate, negRisk, markets[]`.
- Market fields used: `conditionId, id, question, groupItemTitle` (the bucket
  label), `clobTokenIds` (a JSON string: `[YES, NO]`), `bestBid, bestAsk,
  spread, liquidityClob, volume24hr, orderPriceMinTickSize, orderMinSize,
  acceptingOrders, closed, feesEnabled, feeSchedule, feeType`.
- `endDate` is nominal (e.g. 12:00Z on the observation day). It is **not**
  when the market resolves. The rules text defines resolution.
- `outcomePrices` / `lastTradePrice` are display prices, not executable
  prices. The bot never trades on them.

### CLOB public endpoints: `https://clob.polymarket.com`, no auth

| Endpoint | Used for | Result |
|---|---|---|
| `GET /time`, `GET /version` | Clock-skew check, protocol version | `{"version":2}`, skew 0.6 s |
| `GET /book?token_id=` | Executable bids/asks, tick size, min order size | OK. **Levels are not sorted best-first**: bids ascend and asks descend, so the best price is last. Sort them yourself. |
| `POST /books` (body `[{"token_id":..}, ...]`) | Batch books (≤ 50 per call used) | OK **only with a User-Agent header**. The default Python urllib agent gets HTTP 403. |
| `GET /price?token_id=&side=BUY` | (not used) | **Returns the best bid**, and `side=SELL` returns the best ask. This is easy to misread, so the bot reads `/book` instead. |
| `GET /midpoint`, `GET /spread`, `GET /last-trade-price` | Diagnostics only | OK |
| `GET /tick-size?token_id=` | Tick size | `0.01` or `0.001`. It **changes** as prices approach 0 or 1, so refresh it before each order. |
| `GET /neg-risk?token_id=` | Neg-risk flag | `true` for every temperature event |
| `GET /fee-rate?token_id=` | Fee base | `{"base_fee":1000}` |
| `GET /clob-markets/{condition_id}` | Compact market info incl. fee detail | `"fd":{"r":0.01,"e":1,"to":true}`, `"v":"v2"`, `"mos":5` |
| `GET /prices-history?market=<token>&startTs=<unix>&fidelity=60` | Backtest price history | Hourly points. For resolved markets months old, **`interval=max` returns nothing; `startTs` works** (checked back to Jan 2026). These are trade/mid prices, not asks. |

### Fees (official docs `docs.polymarket.com/trading/fees.md` + SDK source)

```
fee (USDC) = C × feeRate × p × (1 − p)      C = shares, p = fill price
```

- Weather `feeRate = 0.01`, exponent 1, **takers only. Makers are never
  charged.** Fees are rounded to 5 dp.
- As a share of the money spent: `fee / (C·p) = 0.01 × (1 − p)`. That is
  0.6 % at 40¢ and 0.34 % at 66¢. This is small next to the spread.
- The official Python client computes the same thing:
  `platform_fee_rate = fee_rate * (price*(1-price))**fee_exponent`.
- Fees were **not** enabled on weather markets in January 2026 and are now.
  Backtests must apply the fee regime in force on each date.

### Order rules (docs `trading/place-orders.md`, live books)

- Order types: GTC, GTD (expires 1 minute early, and the expiry must be at
  least 3 minutes ahead), FOK, FAK. `postOnly` works with GTC/GTD.
- **Minimum order size: 5 shares** on every weather book seen (728 of 728).
- Price and size precision follow the tick size (2 decimals for size).
- After a matching-engine restart, the engine accepts **post-only orders only
  for 2 minutes**. Restarts are announced about 2 days ahead in the Polymarket
  Trading APIs Telegram channel and on Discord.

### Authenticated CLOB (docs/SDK only: needs your keys, Stage 10)

From the official SDK source (`polymarket-client` 0.21.0 and the deprecated
`py-clob-client-v2` 1.2.2, both by Polymarket Engineering):

| Endpoint | Purpose |
|---|---|
| `POST /auth/api-key`, `GET /auth/derive-api-key` | L1 (EIP-712 wallet signature) → L2 API key, secret and passphrase |
| `POST /order`, `POST /orders` | Place signed limit orders |
| `DELETE /order`, `DELETE /orders`, `DELETE /cancel-all`, `DELETE /cancel-market-orders` | Cancel |
| `GET /data/order/{id}`, `GET /data/orders`, `GET /data/trades` | Order status, open orders, fills |
| `GET /balance-allowance`, `POST /balance-allowance/update` | Collateral balance and approvals |
| `GET /auth/ban-status/closed-only` | Whether the account is close-only |
| `POST /v1/heartbeats` | Order heartbeat (behaviour to be checked in Stage 10) |

- **Protocol V2.** Collateral is **pUSD**, an ERC-20 on Polygon backed 1:1 by
  USDC (`0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB`). USDC.e is wrapped into
  pUSD by the CollateralOnramp contract.
- Signature/wallet types: 0 EOA, 1 POLY_PROXY, 2 GNOSIS_SAFE, 3 DEPOSIT_WALLET
  (POLY_1271). The docs also describe **session keys**: a separate, scoped,
  time-limited signer for Deposit Wallet trading. This is the safest option for
  a bot on a phone.
- **Official SDK: `pip install polymarket-client`** (imports as `polymarket`,
  needs Python ≥ 3.11). `py-clob-client` and `py-clob-client-v2` are marked
  deprecated. Its dependencies (`eth-account`, `pydantic`, `msgpack`,
  `websockets`) include compiled extensions. **Building them on Termux is
  unverified and is a Stage 2 task.** Paper trading does not need them.

### Data API: `https://data-api.polymarket.com`, no auth for public reads

- **v1 was retired on 2026-11-02.** Every v1 route now returns
  `{"error":"Data API v1 has been retired"}`. The existing `backend/` and
  `scripts/research/` code in this repo calls v1 routes and is broken.
- v2 routes: `/v2/positions?user=` (one route for every lifecycle status:
  `OPEN, REDEEMABLE, REDEEMABLE_LOST, MERGEABLE, CLOSED`), `/v2/trades`,
  `/v2/activity`, `/v2/value`, `/v2/user-pnl`, `/v2/prices-history?token_id=`.
- Responses are wrapped in `{"data":..,"pagination":{"next_cursor":..}}` and
  fields are `snake_case`.
- Filter by market with `condition=` (not `market=`, which now returns HTTP
  400). Page with `cursor` (no `offset`).

### Geoblock: `GET https://polymarket.com/api/geoblock`

Response: `{"blocked": bool, "ip": str, "country": "US", "region": "VA"}`.
This checks the IP **of the device making the call**, so it must run on your
phone over your normal connection.

Restricted list per `docs.polymarket.com/api-reference/geoblock` (copied into
`verify_apis.py`):
- **Blocked completely (OFAC):** IR, SY, CU, KP, UA-43, UA-14, UA-09.
- **Close-only (frontend and API):** AR, AU, BY, BE, BI, BR, CA-BC, CA-ON,
  CA-AB, CA-QC, CF, CD, ET, FR, DE, IQ, IT, LB, LY, MM, NZ, NI, PL, RU, SG, SO,
  SK, SI, SS, SD, TW, TH, GB, US, UM, VE, YE, ZW.
- **Close-only on the frontend only:** IE, JP, MT, NL, KR. Here the API is not
  restricted, but **the bot still treats these as not eligible**: using the API
  to get around a frontend restriction would be bypassing it.

US residents: polymarket.com is close-only for the US. Polymarket US is a
separate regulated platform with its own SDK (`polymarket-us`). This project
does not target it, and whether it lists these weather markets is unverified.

---

## 2. Settlement sources (read from live event rules)

**The resolution source changed three times this year.** For KLGA (NYC):

| Period (observed) | Source |
|---|---|
| Jan – Jun 2026 | Weather Underground daily history page |
| Sep 2026 | NWS time-series page `weather.gov/wrh/timeseries?site=klga` |
| Nov 2026 – now | **Raw METAR from `aviationweather.gov/api/data/metar`** |

Current rule (all METAR-settled cities). The qualifying value is the highest
(or lowest) temperature in **routine** METARs whose timestamp falls on the
**local calendar date** (DST included). SPECI reports are ignored. Each report
contributes:
- the **T-group remark** (`T01390133` = 13.9 °C, tenths of °C), if present;
- otherwise the whole-°C body temperature (`18/12`, `M11/M17`).

US markets convert to °F with `°F = °C × 9/5 + 32`, **rounded half up**, in
**2 °F buckets**. Other cities use **1 °C buckets**. Edge buckets are
open-ended ("45°F or below", "14°C or higher").

What this means in practice (METARs checked 2026-12-06):
- **US stations report the T-group (tenths)**, so the settlement value has
  0.1 °C resolution.
- **Non-US stations (including Toronto) do not.** They settle on whole °C
  values that were already rounded by the reporting station. Most European and
  Asian airports report every 30 minutes, US stations hourly.
- The settlement value is the max/min of **discrete reports**, not the true
  continuous extreme. It runs slightly below the true daily high (and above
  the true daily low).
- Resolution comes after the first METAR of the next local day, or by
  23:59 ET the next day. Corrections (COR) count until that point. Fallback:
  Weather Underground, then the lowest bracket.
- **Exceptions not in v1:** Hong Kong (HKO Daily Extract, published days
  later), Jinan and Zhengzhou (Weather Underground pages).

The 51-city registry, with station coordinates, elevation, timezone, units
and bucket width, is in `config/stations.json`. The scanner must compare each
event's own rules with it and **skip on any mismatch**.

---

## 3. Weather data

| Source | Endpoint | Verified | Use |
|---|---|---|---|
| Aviation Weather Center | `aviationweather.gov/api/data/metar?ids=..&format=raw&hours=N` | OK; KLGA T-groups present | **Live settlement data**, intraday running high/low |
| Aviation Weather Center | `aviationweather.gov/api/data/stationinfo?ids=..&format=json` | OK; 48/48 stations | Lat/lon/elevation |
| Iowa Environmental Mesonet | `mesonet.agron.iastate.edu/cgi-bin/request/asos.py?station=LGA&data=metar&report_type=3&...` | OK (US and EGLC) | **Historical raw METARs** to rebuild past settlements |
| Open-Meteo Ensemble | `ensemble-api.open-meteo.com/v1/ensemble?models=` | ecmwf_ifs025 **51**, ecmwf_aifs025 51, gfs025 **31**, icon_seamless **40**, gem_global **21**, ukmo 18, bom 18 members | Probabilities from members |
| Open-Meteo Forecast | `api.open-meteo.com/v1/forecast?models=a,b,c` | OK (ECMWF, GFS, ICON, GEM, UKMO, JMA, ...) | Deterministic models, timezone lookup (`timezone=auto`) |
| Open-Meteo Previous Runs | `previous-runs-api.open-meteo.com/v1/forecast?hourly=temperature_2m_previous_day1..` | OK | **Forecast vintages**: what was forecast N days earlier, so backtests have no look-ahead |
| Open-Meteo Historical Forecast | `historical-forecast-api.open-meteo.com/v1/forecast` | OK | Archived forecasts for calibration |
| NWS | `api.weather.gov/stations/{id}/observations/latest` | OK | US backup only |

Open-Meteo limits and terms:
- **Rate limits.** The test machine shares an IP and hit both
  `429 Too Many Requests` and "Daily API request limit exceeded". On your
  phone, the free limits (10,000 calls/day, 5,000/hour, 600/minute) apply to
  your own IP. Heavy requests count as more than one call. The bot keeps a
  per-day call budget (`api_usage` table) and only refetches when a new model
  run is out.
- **Terms.** The free API is for **non-commercial use**. A personal bot that
  trades for profit may count as commercial: read their terms and, if it
  applies, use their paid API (same endpoints, plus an API key).

---

## 4. Telegram

`api.telegram.org/bot<TOKEN>/getMe` is reachable (HTTP 401 with a dummy
token). The bot calls the Bot API directly over HTTPS with long polling
(`getUpdates`) and `sendMessage`, so no extra library is needed. Your own token
is tested in Stage 8.

---

## 5. Liquidity snapshot (2026-12-06, 728 buckets priced 5–95¢)

| Measure | 25th pct | Median | 75th pct |
|---|---|---|---|
| Bid-ask spread | 4¢ | **8¢** | 20¢ |
| $ offered at the best ask | $1.9 | $4.4 | $14.6 |
| $ offered within +2¢ of the best ask | $7.3 | **$17.3** | $40.4 |
| $ offered within +5¢ of the best ask | $11.3 | $26.1 | $58.7 |

- Only 7 % of these books have a spread ≤ 2¢, and 40 % ≤ 5¢.
- About **$1.0M** traded in 24 h across all 2,555 open daily-temperature
  buckets, of which $383k was in the 5–95¢ buckets.
- At a $2–$10 trade size, depth is not the problem. **The spread is the main
  cost**, far above the 0.3–0.9 % fee.

---

## 6. Not yet verified (needs your device, keys or money)

1. Geoblock result and local legality **from your phone**: run `verify_apis.py`.
2. Building `polymarket-client` and its crypto dependencies on Termux (Stage 2).
3. Authenticated endpoints, order placement, the order heartbeat, and
   redeeming winnings. These need a funded wallet, so they wait for Stage 10.
4. The exact Open-Meteo call weight of multi-member ensemble requests
   (Stage 4).
5. Whether IEM's routine/special split matches Polymarket's "routine" rule on
   every station. Stage 4 measures this against real resolved markets.
