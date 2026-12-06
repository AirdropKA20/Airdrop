# Development roadmap

Each stage ends with tests and a **gate**. The next stage starts only when the
gate passes. If a gate fails, the bot does not trade with money: we report why
and change the approach.

| Stage | Deliverable | Gate (must pass to continue) |
|---|---|---|
| **1. Architecture + API verification** ✅ | `docs/ARCHITECTURE.md`, `docs/API_VERIFICATION.md`, `config/schema.sql`, `config/stations.json`, `verify_apis.py`, `tests/test_stage1.py` | 19/19 API checks pass; 15/15 tests pass. **Done 2026-12-06.** |
| **2. Termux install + core** | `requirements.txt` (paper), `requirements-live.txt`, `.env.example`, `config.py`, `database.py`, exact Termux commands, supervision (runit/Boot) | On **your phone**: `verify_apis.py` passes its required checks, tests pass, the database is created. Eligibility is recorded (it does not block paper trading). Whether `polymarket-client` builds on Termux is recorded as yes/no. |
| **3. Market scanner** | `scanner.py`: discovery, rules parser, bucket parser (°F/°C, open tails), registry check, `rules_hash`, batch books, snapshots | Every open v1 event is either parsed or rejected with a stated reason; parser tests on saved real event fixtures (high/low, °F/°C, edge buckets); zero buckets with unknown bounds |
| **4. Weather intelligence** | `weather.py`: ensembles (ECMWF/GFS/ICON/GEM), local-day reduction (DST), METAR parser (T-group/body/SPECI/COR), IEM history, call budget | METAR tests incl. negative values, missing T-group, SPECI and DST changeover days. **Rebuilt settlement value matches the actual Polymarket winner on ≥ 98 % of resolved METAR-era events** (last 30+ days) |
| **5. Probability engine** | `probability.py`: calibration, bucket probabilities on the settlement grid, intraday floor, agreement metrics, Brier/log-loss/reliability | Bucket probabilities sum to 1 per event. **Out-of-sample** (chronological) log loss and Brier: model vs market-implied on the same buckets at the same time, with a bootstrap by event-day. A model that does not beat the market blocks trading (we iterate on the model instead). |
| **6. Risk + bankroll** | `risk.py`: caps, minimum-order feasibility, ¼ Kelly, scenario exposure per event, correlation groups, loss limits, pause/stop | Property tests: no sequence of signals can exceed any limit; no averaging down; no duplicate orders; limits survive a restart |
| **7. Paper trading** | `strategy.py`, `execution.py` (PaperBroker), `portfolio.py`, `main.py`: the full loop on live data, crash recovery | **≥ 4 weeks** of unattended running (kill/reboot tests pass). Report: trades, P&L net of fees at real asks, win rate, Brier of traded signals, shadow-signal calibration. All labelled PAPER. |
| **8. Telegram** | `telegram_bot.py`: all 13 commands, chat allow-list, outbox | Every command tested; a stranger's chat is ignored; alerts queued during a network outage are delivered afterwards; `/stop` survives a restart |
| **9. Backtest + optimization** | `backtest.py`: data collection, walk-forward train / validation / test, threshold search on validation only, final test run once | Report: net P&L, max drawdown, profit factor, Sharpe (if meaningful), Brier, win rate, N, by market type (high/low, °F/°C, lead time). Costs: real fees + spread from our own book snapshots (median 8¢) |
| **10. Live (optional)** | `LiveBroker` via `polymarket-client`, reconciliation, redemption, live gate | All live gates in ARCHITECTURE §11 + the criteria below. First 2 weeks at minimum size only. |

## Criteria for going live (fixed in advance)

All must hold, measured on data the model never trained on:
1. **Calibration beats the market.** Model log loss < market log loss on the
   test period (≥ 60 days, ≥ 500 bucket-forecasts), with the bootstrap 95 %
   interval of the difference excluding zero.
2. **Backtest survives costs.** On the test split, after fees and modelled
   spread: net P&L > 0, profit factor ≥ 1.2, max drawdown ≤ 20 % of bankroll at
   the proposed sizing, ≥ 150 trades.
3. **Paper agrees with the backtest.** After 4+ weeks of paper trading,
   realized EV per $ ≥ 0, and the traded signals' win rate lies inside the
   confidence interval their predicted probabilities imply.
4. **Settlement reconstruction ≥ 98 %** (Stage 4 gate).
5. **You** have confirmed legal eligibility, and `verify_apis.py` on your
   phone reports the location as eligible.

If 1–3 fail, the honest outcome is "no measurable edge at these costs". The
report will say which part failed (forecast skill, calibration, costs or
liquidity) and what to try next: maker-only entries, a narrower set of
cities, different lead times, or more models.

## Ordering note

Calibration (Stage 5) already needs historical forecasts and settlement
values, so backtest data collection starts in Stage 4 and runs in the
background. Stage 9 adds the trading simulation and the final out-of-sample
report. This keeps your requested stage order without losing time.

## Rough timeline

| Period | Work |
|---|---|
| Week 1 | Stages 2–4 (code + tests); history collection starts |
| Week 2 | Stages 5–6; paper trading (Stage 7) starts on live data |
| Weeks 3–6 | Stage 8; Stage 9 backtest report; paper trading continues |
| Week 6+ | Go/no-go decision for Stage 10 against the criteria above |
