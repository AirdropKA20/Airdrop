# Polymarket Weather Bot

An automated system that looks for mispriced Polymarket **daily temperature**
markets. It runs on Android (Termux), starts in **paper mode**, records every
decision, and trades only when a measured, cost-adjusted probability edge
exists.

> **No profit is promised or implied.** With a $40 bankroll and the starting
> limits, the realistic expectation is cents to a few dimes a day, and only if
> an edge is proven. $10/day needs roughly $400–$1,200 of capital *and* a
> proven 5–15 % edge. See [docs/ARCHITECTURE.md §1](docs/ARCHITECTURE.md).
> Live trading stays off (`LIVE_TRADING=false`) until the gates in
> [docs/ROADMAP.md](docs/ROADMAP.md) pass and you have confirmed you may
> legally trade.

## Status

| Stage | State |
|---|---|
| 1. Architecture, verified APIs, database design, roadmap | ✅ done (2026-12-06) |
| 2–10 | not started; see [ROADMAP](docs/ROADMAP.md) |

## Documents

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): design, settlement model,
  probability engine, risk, execution, $10/day feasibility.
- [docs/API_VERIFICATION.md](docs/API_VERIFICATION.md): every endpoint, checked
  live, with the gotchas found.
- [docs/ROADMAP.md](docs/ROADMAP.md): stages 2–10 and their go/no-go gates.
- [config/schema.sql](config/schema.sql): SQLite schema.
- [config/stations.json](config/stations.json): 51 verified settlement stations.

## Stage 1 on your phone (Termux)

Install Termux from **F-Droid** (the Play Store build is outdated), then:

```bash
pkg update -y && pkg upgrade -y
pkg install -y python git gh
gh auth login                     # GitHub.com → HTTPS → log in with browser
gh repo clone AirdropKA20/Airdrop -- -b ccr-b89ac181-pqu52a
cd Airdrop/polymarket-weather-bot

python verify_apis.py --json      # checks every API + your location eligibility
python -m unittest discover -s tests -v
```

`verify_apis.py` exit codes:
- `0`: all APIs work and your IP may open positions.
- `1`: an API check failed. Read the `[FAIL]` line.
- `2`: APIs work, but your location may **not** open positions. Paper
  trading is still fine; live trading will stay disabled.

Stage 1 needs only the Python standard library. Later stages add a few
pure-Python packages for paper mode; the Polymarket SDK is needed only for
live mode.

## Layout (final)

```
polymarket-weather-bot/
├── main.py  scanner.py  weather.py  probability.py  strategy.py  risk.py
├── execution.py  portfolio.py  backtest.py  telegram_bot.py  database.py  config.py
├── verify_apis.py            # Stage 1 tool
├── requirements.txt  .env.example  README.md
├── config/  (schema.sql, stations.json, strategy settings)
├── data/    (bot.db, reports; git-ignored)
├── logs/    (rotating logs; git-ignored)
├── docs/
└── tests/
```
