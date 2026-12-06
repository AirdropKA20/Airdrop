# Stage 1: Architecture

A disciplined weather-probability trading system for Polymarket daily
temperature markets. It runs on an Android phone (Termux), starts in paper mode,
and records every decision. It trades only when a measured, cost-adjusted
probability edge exists.

Companion documents:
- [API_VERIFICATION.md](API_VERIFICATION.md): every endpoint, checked live.
- [ROADMAP.md](ROADMAP.md): stages 2–10 with go/no-go gates.
- [`../config/schema.sql`](../config/schema.sql): the database (tested).
- [`../config/stations.json`](../config/stations.json): 51 verified settlement stations.

---

## 1. Can it make $10/day from $40? (answer first)

**Not from $40, and nobody can know yet whether the edge exists.**

Expected daily profit is `turnover × net EV per dollar`. Positions resolve
about 1.5 days after entry on average. Keeping at most 25 % of the bankroll at
risk means bankroll ≈ 6 × daily turnover.

| Net EV per $ staked (after fees and spread) | Daily turnover for $10/day | Bankroll needed | Bets/day at $10 | Daily P&L std. dev. | Chance a given day loses | Chance a 30-day month loses | Bets needed to prove the edge (2σ) | Days to grow from $40 (if the edge holds) |
|---|---|---|---|---|---|---|---|---|
| 5 % | $200 | **~$1,200** | 20 | ±$55 | 43 % | 16 % | ~2,400 | ~410 |
| 10 % | $100 | **~$600** | 10 | ±$39 | 40 % | 8 % | ~620 | ~165 |
| 15 % | $67 | **~$400** | 7 | ±$32 | 38 % | 4 % | ~280 | ~95 |

The table assumes an entry price of about 40¢, independent bets, and full
reinvestment. Correlated bets (same day, same weather system) make the
variance worse.

**With the requested starting limits** ($2 per position, 3 positions, $6 total
exposure), turnover is about $4/day. **Expected profit is $0.20–$0.60/day**
($6–$18/month), and that is only if a 5–15 % edge really exists.

Conclusions:
1. **$10/day needs a bankroll of roughly $400–$1,200 plus a proven edge of
   5–15 %.** Neither exists today. Growing $40 there by compounding would take
   about 3–14 months, under optimistic constant-edge assumptions.
2. **Proving the edge takes hundreds to thousands of bets.** At 2–3 trades a
   day that is many months. So the bot also scores **shadow signals** on every
   market it evaluates: model probability against the market's ask, with no
   money involved. That gives calibration evidence across ~700 mid-priced
   buckets a day, grouped by event because buckets in one event are correlated.
3. **The daily target is never an input.** No rule increases size or trade
   count to "catch up". Days with no qualifying edge have no trades.

---

## 2. What the live data changed (versus the older code in this repo)

The `backend/` folder of this repo is an earlier Kalshi + Polymarket design.
Against the live APIs it is now wrong in ways that matter:

| Assumption in older code | Reality on 2026-12-06 | Consequence |
|---|---|---|
| Polymarket settles on Weather Underground | **Raw METAR via aviationweather.gov** (routine reports only, T-group tenths, local day) | Rebuild settlement exactly from METAR |
| Only °F, ~5 US cities | **51 cities**: 11 US in °F (2° buckets), 40 in °C (1° buckets) | Unit-aware bucket model |
| Daily highs only | **148 daily-high + 91 daily-low** events open | Lows are a separate model |
| No Polymarket fees | **Taker fee `0.01·p·(1−p)` per share**, makers free | Costs in every edge calculation |
| Data API v1 (`/positions`, `/trades`) | **v1 retired 2026-11-02**, so use `/v2/...` | New client |
| `py-clob-client` | **Protocol V2, pUSD collateral, `polymarket-client` SDK** | New execution layer |
| Settlement stations fixed in code | Sources changed 3× this year (WU → NWS → METAR) | Parse **every event's own rules**; skip on mismatch |

**This project is a clean rewrite in `polymarket-weather-bot/`.** It reuses
ideas that were already tested in `backend/`: the interval parser, the
"running max + remaining forecast" probability, and walk-forward
bias/sigma calibration. Each is ported with new tests in Stages 4–5.

---

## 3. System overview

```
                     ┌──────────────────────────── main.py (asyncio scheduler) ─────────────────────────────┐
                     │                                                                                       │
  Gamma API ───────▶ │ scanner.py ──▶ events/markets/rules ──┐                                               │
  CLOB /books ─────▶ │   (rules parse + station check)       │                                               │
                     │                                       ▼                                               │
  Open-Meteo ──────▶ │ weather.py ──▶ forecasts ──▶ probability.py ──▶ estimates ──▶ strategy.py ──▶ signals │
  aviationweather ─▶ │   (ensembles, METAR obs)     (settlement-value distribution,     (cost model, entry/  │
  IEM (history) ───▶ │                               calibration, intraday floor)       exit rules)          │
                     │                                                                       │               │
                     │                                    risk.py ◀──────────────────────────┘               │
                     │                          (sizing, limits, correlation, kill switch)                  │
                     │                                       │ approved order intents                        │
                     │                                       ▼                                               │
  CLOB (L2 auth) ◀─▶ │ execution.py: PaperBroker │ LiveBroker ──▶ orders/fills ──▶ portfolio.py (positions, │
  Data API v2 ─────▶ │   (idempotent submit, partial fills, cancel, reconcile)       ledger, P&L, settle)   │
                     │                                                                                       │
  Telegram ◀───────▶ │ telegram_bot.py: commands (allow-listed chat) + notification outbox                  │
                     └───────────────────────────────────┬───────────────────────────────────────────────────┘
                                                         ▼
                                       database.py → SQLite (WAL) in data/bot.db
                                       logs/ (rotating)   backtest.py (offline, same probability code)
```

**Design rules**

1. **One process, one database.** SQLite is the only source of truth. Nothing
   important lives only in memory, so a crash or phone reboot loses nothing.
2. **Crash-only and idempotent.** Every job can be killed and re-run. Orders
   get a deterministic `client_order_id` and are written to the database
   *before* they are sent.
3. **Same code for paper, backtest and live.** Only the broker differs. The
   probability code the backtest uses is the code that trades.
4. **Fail closed.** Missing data, a stale book, unparseable rules, a station
   mismatch, an API error or an exceeded limit all mean "no new entries".
   Never a guess.
5. **Paper and live money never mix.** Every money row carries `mode`.
   Reports show paper P&L labelled "PAPER (simulated)".

---

## 4. Modules (files in the project root)

| File | Responsibility |
|---|---|
| `config.py` | Loads `.env` + `config/*.json` into one validated settings object. Safe defaults: `LIVE_TRADING=false`. Secrets are read only from the environment and never logged. |
| `database.py` | Opens SQLite (WAL, foreign keys, busy timeout), applies `config/schema.sql` and versioned migrations, provides small repository helpers. |
| `scanner.py` | Discovers weather events (Gamma, tag 84, gzip paging). Parses each event's **rules** (station, unit, metric, local date, routine-only, rounding) and bucket bounds. Checks them against `stations.json`, stores a `rules_hash`, and alerts on change. Fetches books in batches (`POST /books`, ≤ 50 tokens) and stores snapshots. |
| `weather.py` | Open-Meteo ensembles (ECMWF IFS 51, GFS 31, ICON 40, GEM 21 members) and deterministic models at each **station's coordinates**. Reduces hourly series to each member's local-day max/min. Live METAR (aviationweather) with T-group/body parsing and SPECI exclusion. Historical METAR (IEM). Call budget and caching. |
| `probability.py` | Distribution of the settlement value, calibration, bucket probabilities, intraday conditioning, model-agreement metrics, scoring (Brier, log loss, reliability). |
| `strategy.py` | Turns estimates plus live books into candidate trades: VWAP for the intended size, fees, an uncertainty haircut, net edge and EV per dollar. Applies the entry filters and the exit rule. Writes a `signals` row for **every** evaluation, including SKIPs and their reasons. |
| `risk.py` | Fractional-Kelly sizing with hard caps, the minimum order size, exposure per event/city/date/region, daily and weekly loss limits, drawdown stop, no averaging down, no revenge re-entry, pause/stop state. |
| `execution.py` | Broker interface. `PaperBroker` simulates fills against the live book (fees, partial fills). `LiveBroker` wraps the official `polymarket-client` SDK (limit orders, cancel, order status, fills, balance). Reconciles after any restart. |
| `portfolio.py` | Positions, cash ledger, realized P&L, unrealized P&L marked at the **bid**, settlement and redemption, performance statistics. |
| `backtest.py` | Collects history (resolved events, price history, IEM METAR, Open-Meteo vintages). Walk-forward train/validation/test with the same probability and strategy code. Reports the metrics. |
| `telegram_bot.py` | Raw Bot API (long polling): commands, allow-listed chat id, notification outbox with retries. |
| `main.py` | Startup (migrations, recovery, reconciliation, geoblock check in live mode), the job scheduler, signal handling, clean shutdown. |
| `verify_apis.py` | Stage 1 tool: checks every external dependency from the device, including geoblock eligibility. |

---

## 5. Runtime schedule

| Job | Cadence | Notes |
|---|---|---|
| Market discovery + rules check | 15 min | New events appear about 2 days ahead |
| Book snapshots (candidates + held tokens) | 1–2 min | Batch `POST /books` |
| Ensemble forecasts | When a new model run is out (~every 3–6 h per model), per station with open events | Budgeted against the Open-Meteo daily limit |
| METAR observations | 10 min for stations whose local day is in progress | Running high/low so far |
| Estimate → signal → risk → execute | After any of the above changes | The decision loop |
| Exit evaluation | Each book/forecast/observation update for held positions | Section 9 |
| Reconciliation (live) | 1 min while orders are working, 5 min otherwise | `/data/orders`, `/data/trades`, `/v2/positions` |
| Settlement + redemption | Hourly | After markets resolve |
| Telegram poll / outbox | Continuous long poll / 5 s | |
| Daily report + equity snapshot | Once a day | Paper and live reported separately |
| Data retention / compaction | Daily | Prune old book levels and ensemble members |

---

## 6. Settlement model (what the bot predicts)

For a METAR-settled market on local date `D` at station `S`:

```
Y = round_settle( max over routine METARs at S with local timestamp on D of  T(report) )   (min for lows)
T(report) = T-group tenths °C if present, else whole-°C body temperature
round_settle: °F markets → round_half_up(°C × 9/5 + 32);  °C markets → the whole-°C value itself
```

The bot predicts the distribution of `Y`, not the "daily high" in the abstract:
- Forecast members are reduced to the **max (or min) of hourly values over the
  station's local day**, DST-aware, using `tz` from `stations.json`. The
  settlement value is also a max of discrete reports.
- °F buckets are evaluated on the tenth-°C grid, then converted and rounded
  exactly as the rules say. A 2 °F bucket does not map to a clean °C interval,
  so an approximation here would create fake edges.
- °C markets at non-US stations use whole-°C body temperatures (no T-group).
  Each reported value has already been rounded half-up by the station, and
  rounding preserves the maximum, so `Y = round(true max of reported
  instants)`.
- Half-hourly reporters (most European and Asian airports) take more samples
  than hourly ones. Calibration absorbs the resulting small bias for each
  station.

---

## 7. Probability engine

1. **Raw members.** For each model family `k` (ECMWF, GFS, ICON, GEM), the
   members' local-day max/min `X_km` at the station grid point. The model
   grid elevation is stored next to the station elevation. A lapse-rate
   correction (~6.5 °C/km) is applied when they differ by more than 50 m; the
   largest gaps here are 16 m (Shenzhen) and 14 m (Istanbul).
2. **Calibration (walk-forward, per station × metric × lead-time band).**
   Ensemble-model-output-statistics style:
   `Y_c ~ Normal(a + b·mean_pool, c + d·var_pool)`, fitted only on days
   **before** the forecast date. Inputs are past forecasts (Open-Meteo previous
   runs / historical forecast) against reconstructed settlement values (METAR).
   Parameters shrink toward global priors when a station has little history.
   The pooled mean weights each family by its recent skill. The simpler
   bias + spread-inflation version from `backend/core/blend.py` is the
   fallback baseline.
3. **Bucket probability.** `P(Y ∈ bucket)`, integrated on the settlement grid
   (tenth-°C for °F markets, whole °C otherwise), with the half-up rounding
   edges. The probabilities of one event's buckets sum to 1. A test enforces
   this.
4. **Intraday conditioning.** Once local day `D` has started, the observed
   running max `O` is a hard floor: `Y = max(O, R)`, where `R` is the forecast
   max over the remaining hours (mirrored for lows). Near the end of the day
   this becomes almost certain. This is also where the fastest competitors
   are, so it gets no special treatment.
5. **Model agreement.** Each family's own bucket probability is computed.
   `model_disagree = max − min`. An entry needs every family on the same side
   of the price after costs, and `model_disagree ≤ 0.15` (to be tuned).
6. **Scoring.** Brier score, log loss, reliability bins and sharpness, always
   compared with the **market's** implied probabilities on the same buckets
   at the same time. Beating climatology is not enough: the model must beat
   the price.

---

## 8. Edge, costs and entry rules

For a candidate outcome `O` (the YES or NO token of a bucket), fair
probability `q`, and intended size `C` shares:

```
vwap(C)       = average price paid walking the ask levels of O's own book for C shares
fee/share     = Σ_levels 0.01 · p_l · (1 − p_l) · c_l / C        (0 for post-only maker fills)
cost/share    = vwap + fee/share
raw_edge      = q − best_ask
slippage      = vwap − best_ask
uncertainty h = z · SE(q) + λ · model_disagree                   (from calibration; z, λ tuned)
net_edge      = q − cost/share − h
EV per $      = net_edge / cost/share
```

**Entry filters**: all must pass. Every failure is logged as a reason code.

| Filter | Initial value | Status |
|---|---|---|
| Rules parsed, station matches the registry, unit known, not HK/WU-settled | required | fixed |
| `raw_edge` ≥ | 0.08 | **to be optimized on validation data** |
| `EV per $` ≥ (net, after the haircut) | 0.05 | to be optimized |
| Model families agree; `model_disagree` ≤ | 0.15 | to be optimized |
| Spread ≤ | 0.10 | to be optimized |
| Depth within +2¢ ≥ 2 × order size | required | fixed |
| Forecast age ≤ 6 h, book age ≤ 2 min | required | fixed |
| Lead time between 3 h and 60 h | required | to be optimized |
| Not already held in this event; no loss on this market in the last 24 h | required | fixed |
| Minimum order size met: `5 shares × price ≤ position cap` | required | fixed |

The bot buys either side. "NO on bucket X" is bought on X's own NO book and is
never synthesized from other buckets. A complete event bought for less than
$1 in total would be a pure arbitrage. The bot only logs such cases (they are
rare and taken in seconds).

---

## 9. Exit engine

Holding a share is worth `q_now` (its expected payout). Selling now is worth
`bid_vwap(C) − fee`. The bot **sells only when selling is worth more**:

```
sell  if  bid_vwap(C) − fee/share  >  q_now + h_exit
```

It also exits when risk requires it: a rules change, a settlement-source
mismatch, `/stop`, or a breached loss limit with the "flatten" policy on.

Two consequences:
- "The edge disappeared" is **not** on its own a reason to sell. If
  `q_now` is still above the bid, holding is better than paying the spread.
- There are no fixed take-profit or stop-loss percentages. Profit is taken
  when the market pays more than the bot's fair value. With 8¢ median
  spreads, most positions should be held to resolution.

Forecast updates, new observations and book changes all re-trigger this
check. Changes in `q` above 0.10 are reported on Telegram.

---

## 10. Risk and bankroll

**Starting limits (paper phase):** $40 bankroll, at most $2 per position,
3 open positions, $6 total exposure, $34 reserve.

> ⚠️ **Conflict with the exchange minimum.** Orders must be at least
> **5 shares**, so a $2 cap only allows contracts priced **≤ $0.40**. That
> rules out most favourites and most NO positions, and leaves cheap contracts,
> where weather markets historically have the **worst** edge (the
> favourite–longshot effect; the earlier Kalshi backtest in this repo found
> cheap YES longshots lost money).
>
> **Plan:** paper-trade with your limits exactly as given. Also record
> unconstrained **shadow** signals, to measure whether the edge exists above
> $0.40. At the Stage 7 gate, decide on evidence whether to keep $2 or raise
> the per-position cap (for example $3.50 allows prices up to $0.70).

| Rule | Initial setting |
|---|---|
| Sizing before calibration passes | Exchange minimum (5 shares) only |
| Sizing after calibration passes | ¼ Kelly: `f* = (q − c)/(1 − c)`, `stake = min(0.25·f*·bankroll, caps)` |
| Per position / open positions / total exposure | $2 / 3 / $6 (paper phase 1) |
| Correlation | 1 position per event; 1 per city per date; ≤ 2 per local date per region group (US-NE, US-S, US-W, EU-W, EU-C/E, CN, JP/KR, other) |
| Event exposure | Scenario-based: the worst-case loss across every possible winning bucket |
| Daily loss limit | $3 (7.5 %) → no new entries until the next day |
| Weekly loss limit | $6 (15 %) → paused until you send `/resume` |
| Drawdown from peak equity | 25 % → **stop**; needs review and a manual restart |
| Forbidden | Martingale, averaging down, adding to losers, re-entry within 24 h after a loss on that market, sizing up to reach a target |
| Data/ops guards | Stale data, API error streak, rules change, clock skew > 30 s → pause entries + alert |

---

## 11. Execution, idempotency and recovery

- **Limit orders only.** Taker entries are marketable limit orders
  (FAK, limit = the highest price the model accepts), so the bot never pays
  more than its own cost model allowed. Post-only GTD maker orders, which pay
  no fee but may not fill, are an option evaluated in Stage 9.
- **Write-ahead.** `client_order_id = sha256(mode | condition | token | side |
  signal_id)`. The row is inserted as `PENDING_SUBMIT` before the network
  call. A database rule (`ux_one_working_order`) allows **only one working
  order per token and side**, so a duplicate is impossible even after a crash
  or a double scheduler tick.
- **After a crash.** Rows in `PENDING_SUBMIT`/`UNKNOWN` are reconciled
  against `/data/orders` + `/data/trades` before any new order is allowed.
- **Partial fills.** The bot tracks `size_matched`. A FAK remainder dies
  automatically. A GTC remainder is cancelled once the edge is gone.
- **Positions** are rebuilt from fills and checked against Data API
  `/v2/positions`. A mismatch pauses entries and alerts.
- **Matching-engine restarts.** The bot honours retry-after and stays
  post-only for 2 minutes after a restart.
- **Balance.** Collateral (pUSD) is checked through `/balance-allowance`
  before every live order and at startup.

**Live-mode gate.** Every condition must hold at startup, and the geoblock
check is repeated every 30 minutes:
1. `LIVE_TRADING=true` in `.env` (default `false`).
2. `LIVE_TRADING_ACK` set to the exact confirmation sentence from
   `.env.example`, stating that you have checked your legal eligibility.
3. `GET polymarket.com/api/geoblock` from the device returns `blocked=false`,
   and the country/region is on **none** of the restricted lists, including
   the frontend-only list. No VPN or proxy. The bot stops live trading if the
   country or region changes between checks.
4. The account is not close-only (`/auth/ban-status/closed-only`).
5. Collateral covers the configured bankroll.
6. The Stage 7 and Stage 9 gate files exist (`data/gates/*.json`, written
   automatically when the criteria in ROADMAP.md pass).

**Keys.** Use a **dedicated** wallet holding only the bankroll. The private
key and the L2 API credentials live in `.env` (`chmod 600`, git-ignored) and
are never in source code or logs. A scoped, time-limited **session key**
(Deposit Wallet) is preferred if the SDK supports it on Termux (Stage 10).

---

## 12. Telegram dashboard

- Commands: `/start /status /balance /positions /markets /signals /profit
  /stats /risk /pause /resume /stop /help`.
- Only `TELEGRAM_CHAT_ID` is obeyed; everyone else is ignored and logged.
  Without this, anyone who found the bot could `/resume` it.
- `/stop` cancels all working orders, sets `stopped=1` in `bot_state` (it
  survives restarts), and confirms on Telegram. Only a manual `/resume`
  after review clears it.
- Notifications go through the `notifications` outbox table, so alerts are
  not lost while the network is down. They cover: qualified opportunities,
  executions, partial fills, exits, forecast shifts (Δq > 0.10), daily P&L,
  risk warnings, API failures.
- Every money figure is labelled **PAPER** or **LIVE**.

---

## 13. Database design

The full annotated DDL is in [`config/schema.sql`](../config/schema.sql), with
tests in `tests/test_stage1.py`.

| Group | Tables | Key points |
|---|---|---|
| Reference | `stations` | Loaded from `stations.json`; the scanner re-checks it against every event's rules |
| Markets | `events`, `markets`, `book_snapshots` | Rules kept verbatim, with `rules_hash` to detect changes; bucket bounds in settlement units; fee/tick/min size per market; the bot's own book history (the API has no historical asks) |
| Weather | `forecasts`, `observations`, `settlements` | Forecast per fetch, with members for calibration; raw METARs; rebuilt settlement value with `matches_market` as a check |
| Decisions | `estimates`, `signals` | **Every** evaluation is stored: inputs, costs, edge, decision, reason, plus `shadow` research rows |
| Execution | `orders`, `fills`, `positions`, `ledger`, `daily_equity` | Idempotency key, one-working-order rule, separate paper/live modes, append-only cash ledger |
| Operations | `bot_state`, `risk_events`, `notifications`, `api_usage`, `calibration_runs`, `backtest_runs` | Pause/stop survive restarts; alert outbox; API budget; model and backtest audit trail |

Storage on the phone is bounded by a retention job. Ensemble members are kept
for 120 days (then only mean/sd), and book levels for 30 days (then top of
book only). Expect roughly 100–200 MB a year.

---

## 14. Termux deployment design

- Python 3.11+ from `pkg install python`. Termux ships 3.12+.
- **Paper mode dependencies, all pure Python:** `httpx`, `python-dotenv`,
  `tzdata`. The standard library covers SQLite, asyncio, json and math. No
  numpy, pandas or scipy: the maths is small (a few hundred members per
  station) and pure Python keeps the install fast and reliable.
- **Live mode only:** `polymarket-client`. Its crypto/pydantic dependencies
  may need `pkg install rust clang binutils` or Termux-packaged builds. This is
  verified in Stage 2 and isolated, so paper mode never imports it.
- Supervision: `termux-wake-lock`, `termux-services` (runit keeps the bot
  restarted), and Termux:Boot to start after a reboot. Set the Android battery
  setting for Termux to "unrestricted".
- Logs: rotating files in `logs/`. Database: `data/bot.db`. Back it up with
  `sqlite3 data/bot.db ".backup data/backup.db"`.

---

## 15. Legal and compliance gate (your responsibility)

The bot can check the IP-based geoblock. It cannot check whether trading is
legal **for you**. Before Stage 10:
1. Run `verify_apis.py` on your phone over your normal connection. It must say
   eligible.
2. Confirm prediction-market trading is legal where you live, and read
   Polymarket's Terms of Use.
3. Check the tax treatment of your gains.
4. Never use a VPN, proxy or someone else's account to get around
   restrictions. The bot stops live trading if it sees a location change.
5. Open-Meteo's free tier is non-commercial. Check whether your use needs
   their paid plan.
