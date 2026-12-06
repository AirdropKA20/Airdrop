# Polymarket Weather Bot V1 (Android / Termux)

The bot scans Polymarket's daily-high temperature markets for 11 US cities. It computes forecast probabilities, trades only when the forecast has a measurable edge over the **executable ask**, and reports to Telegram. It starts in **paper mode with a $40 virtual wallet**. Live trading stays locked until the paper test passes.

Paper mode uses only the Python standard library, so nothing needs compiling on the phone.

## How it decides

| Step | Source / rule |
|---|---|
| Forecast | NOAA **NBM**: the daytime max at the settlement airport and its spread. NBM blends ~30 models (GFS, ECMWF, ICON, HRRR, NAM, CMC + ensembles). |
| Station bias | Mean of (actual Polymarket result − NBM) over the last 30 settled days. This also absorbs the hourly-report settlement effect. |
| Second opinion | Open-Meteo ECMWF / GFS / ICON. If they differ from NBM by more than 3°F, **skip** (forecast disagreement). |
| Observed so far | Today's routine METARs, read exactly like the settlement rules: tenths of °C, half-up rounding, SPECI reports ignored. Used as a hard floor. |
| Probability | Normal(NBM + bias, 0.6·spread + 1.2), in whole degrees |
| Edge | P(side) − **best ask** − fee − 2% uncertainty margin |
| Liquidity | Spread ≤ 3¢, the full order available at the ask, price moved ≥ 3 times in 6h. Otherwise **skip**. |
| Settlement | The rules must name the station and contain the known METAR wording. If the wording is unrecognised, **skip**. |
| Entry | NO side, ask 46–56¢, ≥ 24h before the target day ends, **edge ≥ 0.30** |
| Exit | Resting sell at **+40%** (= +$2 on $5), else hold to settlement |

Edge tiers in alerts: < 5% skip · 5–8% watch · 8–12% consider · > 12% strong.

The backtest on 3,064 settled markets found that 8–12% edges **lost money** in the 46–56¢ band. Only edges ≥ 0.30 held up out of sample. So real entries use 0.30, and **shadow books** paper-trade the 0.08 / 0.12 / 0.20 / 0.30 thresholds side by side without spending anything. `/tiers` shows which threshold is actually winning live.

## Risk ($40 wallet)

| Setting | Value | Why |
|---|---|---|
| Per position | ≤ $3 | Polymarket's minimum order is 5 shares (~$2.50 at 50¢), so $2 orders would be rejected. |
| Max positions | 3 | |
| Max exposure | $9 | $31 stays in reserve. |
| Daily loss limit | $4 | No new entries after that (UTC day). |
| Max trades/day | 3 | |
| Kill switch | `touch data/STOP` | Blocks new entries; delete the file to resume. |

## Install on Termux

```bash
pkg update -y && pkg upgrade -y
pkg install -y python git tmux
pip install tzdata
cd ~/Airdrop && git fetch origin ccr-338f13d3-p1yxag && git checkout ccr-338f13d3-p1yxag
cd polymarket-weather-bot
cp .env.example .env && chmod 600 .env
```

### Telegram (5 minutes)

1. In Telegram, open **@BotFather** → `/newbot` → choose a name. Copy the token.
2. `nano .env` → paste it after `TELEGRAM_BOT_TOKEN=` → save (Ctrl+O, Enter, Ctrl+X).
3. Run `python main.py` and send `/start` to your new bot. It replies with your chat id.
4. Ctrl+C, put the id after `TELEGRAM_CHAT_ID=`, and start again. From now on the bot obeys only you.

## Run

```bash
python main.py --check        # every data source, Telegram, location check
python main.py --once         # one scan, shows signals, no trades
termux-wake-lock
tmux new -d -s wbot 'cd ~/Airdrop/polymarket-weather-bot && while true; do python main.py; sleep 30; done'
```

In Android settings, set Termux's battery mode to **Unrestricted**.

- See it running: `tmux attach -t wbot` (leave with Ctrl+B then D)
- Stop it: `tmux kill-session -t wbot`
- Results without Telegram: `python main.py --report`

**Telegram commands:** `/status` `/positions` `/pnl` `/tiers` `/pause` `/resume` `/scan`. You also get alerts for entries, exits, strong signals and errors, plus a daily summary at 21:00.

## Going live (later)

Live mode is refused until:
1. `polymarket.com/api/geoblock` confirms trading is allowed from your location. The bot never tries to get around this.
2. Paper mode has **≥ 30 settled trades with positive P&L**.

Whether Polymarket and automated trading are lawful where you live is your responsibility. The location check does not answer that.

Then:

```bash
pkg install -y rust binutils clang make libffi openssl && pip install py-clob-client   # slow on a phone
# in .env: MODE=live, PM_PRIVATE_KEY, PM_FUNDER, PM_SIGNATURE_TYPE
python main.py --check        # must show your USDC balance and READY
```

Winnings from positions held to settlement are claimed on polymarket.com (Portfolio → Claim).

## Files

- `data/state.json`: wallet, positions, shadow books
- `logs/bot.jsonl`: every signal, skip reason, entry and exit
- `data/nbm/`: forecast cache (small; old files deleted automatically). **Data use: the first start downloads ~600 MB** (30 days of NBM for the bias), then **~80 MB/day** (4 forecast runs). Use Wi-Fi, or set `BIAS_DAYS=0` in `.env` to skip the bias (not validated).
