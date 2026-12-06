# Polymarket weather bot: "Highest temperature in <city>" markets

$5 per trade · entry 46–56¢ · take profit at +$2 · NBM forecast signal · paper by default.

## Recommended setup (from the backtest)

| Rule | Value |
|---|---|
| Markets | Daily-high events for 11 US cities (NYC/KLGA, Chicago/KORD, Miami, Atlanta, Dallas/KDAL, Seattle, LA, Denver, Austin, Houston/KHOU, SF) |
| Side | **Buy NO** on a bucket |
| Entry price | best ask between **46¢ and 56¢**, spread ≤ 3¢, price changed ≥ 3× in the last 6h |
| Timing | at least **24h before the end of the target day** (local time) |
| Signal | NBM model P(NO) − cost ≥ **0.30** (the forecast says the bucket is far less likely than the ~50% the market implies) |
| Stake / exit | **$5**, resting limit SELL at the price that gives **+$2**; no stop-loss; otherwise hold to resolution |
| Max | 1 position per event |

Config: `scripts/pm_weather/best_setup.json`.

## Results (real data, Feb 1 to Dec 4 2026, 3,064 settled events)

| Slippage over mid | Trades | Win rate | Avg win / loss | ROI per $5 | Total | Max DD |
|---|---|---|---|---|---|---|
| 1¢ | 398 (1.3/day) | **72.6%** | +$2.62 / −$5.02 | **+10.6%** | +$211 | $33 |
| 2¢ (stress) | 354 (1.2/day) | 70.1% | +$2.69 / −$5.02 | +7.7% | +$135 | $46 |

Train (Feb–Jul) and test (Aug–Dec) were both positive (1¢: +17.5% / +8.1% ROI).

Monte Carlo, bootstrapping 365-trade years from a $100 bankroll: 2,000,000 paths at 1¢ slippage gave P(profit) 99.8%, a median of +$194 (p5 +$83, p95 +$302), a p95 drawdown of $65, and 0.04% ruin. At 2¢ it gave P(profit) 97.8%, a median of +$140, and 0.35% ruin.

For comparison, trading anything in the 46–56¢ band without the forecast filter loses money: −0.3% ROI at 1¢ and −9.4% at 2¢.

Simulation count: 21,600 grid setups (side × edge × lead × NBM spread × momentum × top-bucket × forecast-revision × TP × SL). The Monte Carlo ran 12,612 setups × 2,000 seasons, plus finalists at 1M each, for **~31 million simulated seasons (~3.1 crore), ~9 billion simulated trades**. A 2¢ stress run added another ~4.7M.

## Read before trading real money

- **Entry prices are approximate.** The historical "price" is Polymarket's price-history series, close to the midpoint. I modelled the ask as mid + 1¢ or + 2¢. A thin book can cost more than that, so the bot skips books with spread > 3¢.
- **Stale quotes are filtered.** New buckets with empty books show 50¢. Before I filtered them out, the backtest looked about twice as good. That inflated version was wrong.
- **The final filters were chosen after looking at the whole period.** The 24h lead and the 0.30 edge win in both halves, and the results rise steadily with edge and lead time. Still, expect live results below the backtest. Paper-trade for 2–4 weeks first.
- **Wins and losses are not independent.** The Monte Carlo treats trades as independent, but one weather pattern can hit several cities on the same day, so real drawdowns can be larger.
- **The setup trades rarely.** About 1.3 trades a day means about $1.4/day expected profit at $5 stakes. A 72% win rate still means about 1 loss of −$5 in every 3–4 trades.
- **Settlement rules can change.** Markets settle on Weather Underground station history. Fees: rate 0.01, taker-only, included in the backtest.

## Run it

**Deploying for real money: follow [DEPLOY.md](DEPLOY.md).**

```bash
pip install numpy pandas scipy             # backtest
pip install py-clob-client                 # only for --live

# 1) data (about 15 minutes; resumable)
python -m scripts.pm_weather.collect_markets --start 2026-02-01
python -m scripts.pm_weather.collect_nbm --start 2026-01-29
# 2) backtest + Monte Carlo (~5 min, ~31M paths), then the report
python -m scripts.pm_weather.simulate --slip 0.01 --mc-paths 2000 --mc-top-paths 1000000
python -m scripts.pm_weather.report --slip 0.01
# 3) bot
python -m scripts.pm_weather.bot --once    # one scan, print signals, no orders
python -m scripts.pm_weather.bot           # paper trading loop (every 10 min)
python -m scripts.pm_weather.bot --live    # REAL orders
```

Live mode environment variables (never commit them): `PM_PRIVATE_KEY` (the Polygon wallet key), `PM_FUNDER` (your Polymarket proxy wallet address), and `PM_SIGNATURE_TYPE` (1 = email/Magic wallet, 2 = browser wallet, 0 = EOA).

Logs: `data/pm_weather/bot_log.jsonl`. Positions: `data/pm_weather/bot_state.json`.

## How the signal works

1. **Forecast.** The NBM (National Blend of Models, NOAA) station bulletin `blend_nbetx` (01/07/13/19 UTC) gives TXN, the daytime max at the settlement station, and XND, its spread. NBM is a bias-corrected blend of ~30 models (GFS, ECMWF, HRRR, NAM, CMC, ensembles).
2. **Bias.** A walk-forward station bias is the shrunk mean of (Polymarket result − NBM) over the last 30 settled days.
3. **Probability.** The high is modelled as Normal(TXN + bias, 0.6·XND + 1.2), fitted on Feb–Jul only. Integer rounding gives P(bucket) and P(NO) = 1 − P(bucket).
4. **Edge.** Edge = P(NO) − ask − fee per share. The bot trades when edge ≥ 0.30 and the target day ends ≥ 24h from now.

Why it works: one or two days ahead, the crowd often prices a single 2°F bucket near 50%. A 2°F bucket rarely deserves 50% when the forecast spread is about 2.5–3.5°F, unless the forecast sits right on it. Selling that overconfidence (buying NO) paid in both halves of the year. On the target day itself, the market sees live observations and the edge disappears.
