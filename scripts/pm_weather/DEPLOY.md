# Deploy the weather bot to Polymarket

Claude can't do this part for you. It needs your wallet's private key, which must stay on your own machine. Do it in this order and don't skip the paper step.

## 0. Check that you're allowed to trade

Polymarket blocks trading from some countries and regions. The bot asks Polymarket directly:

```bash
python3 -m scripts.pm_weather.bot --check
```

If it prints `blocked: true`, live orders will be rejected from that IP. Don't try to get around the block: it breaks Polymarket's terms and can freeze your funds. Paper mode still works.

## 1. Choose where it runs (it must run 24/7)

| Option | Notes |
|---|---|
| **Small Linux VPS** (recommended) | About $4–6/month: Hetzner, DigitalOcean, Vultr, AWS Lightsail. Pick a region where `--check` is not blocked. Use the systemd unit below. |
| Your own PC | Works while it's on and awake. |
| Android / Termux | Possible, but `py-clob-client` pulls in crypto libraries that are slow or fail to build on a phone, and Android kills background apps. Paper mode only needs plain Python, so it runs fine. |

## 2. Install

```bash
git clone https://github.com/AirdropKA20/Airdrop.git && cd Airdrop
git checkout ccr-338f13d3-p1yxag
pip install -r requirements-bot.txt
python3 -m pytest -q tests/test_pm_weather.py      # optional
```

## 3. Paper trade first (2–4 weeks)

```bash
scripts/pm_weather/run_bot.sh paper
```

Check the results:

```bash
python3 -c "import json;s=json.load(open('data/pm_weather/bot_state.json'));c=s['closed'];print(len(c),'closed',sum(x['pnl'] for x in c),'P&L',sum(x['pnl']>0 for x in c),'wins',len(s['positions']),'open')"
```

The backtest says about 1.3 trades a day, a ~70% win rate and about +$0.50 per trade. If paper trading comes in clearly worse after about 40 trades, stop.

## 4. Wallet

1. **Use a separate Polymarket account or wallet for the bot.** Fund it only with the bankroll you are willing to lose. $60–100 USDC covers about 12 open $5 positions.
2. Get the private key:
   - Email/Google login (Magic wallet): Polymarket → Settings → Export private key. Use `PM_SIGNATURE_TYPE=1`.
   - Browser-wallet login (MetaMask/Rabby): export the key from the wallet. Use `PM_SIGNATURE_TYPE=2`.
3. Set `PM_FUNDER` to your Polymarket wallet address (shown on the profile/deposit page).
4. Make at least one small trade by hand on polymarket.com first. That sets up the token approvals the bot needs.

Create `.env` in the repo root. It's git-ignored, so never commit it or paste it anywhere:

```bash
cp .env.example .env && chmod 600 .env && nano .env    # fill PM_PRIVATE_KEY, PM_FUNDER, PM_SIGNATURE_TYPE
python3 -m scripts.pm_weather.bot --check --live        # must end with READY and show your USDC balance
```

## 5. Go live

One-off, in a terminal (use `tmux` so it survives logout):

```bash
scripts/pm_weather/run_bot.sh live
```

Or as a service on a VPS:

```bash
sudo cp scripts/pm_weather/pm-weather-bot.service /etc/systemd/system/   # edit User/WorkingDirectory first
sudo systemctl daemon-reload && sudo systemctl enable --now pm-weather-bot
journalctl -u pm-weather-bot -f
```

What the bot does live, every 10 minutes:

- Buys NO with a fill-and-kill order at the best ask (46–56¢), for $5. Only what actually fills is recorded.
- Immediately places a resting limit SELL at the price that gives **+$2**. Resting orders pay no taker fee. If that order fails, it retries next loop.
- Detects when the take-profit fills. If the market settles first, it records the result.
- **Doesn't redeem winnings.** Winning shares held to settlement must be claimed on polymarket.com (Portfolio → Claim).

Safety limits (in `.env` or as flags):

| Setting | Default | Effect |
|---|---|---|
| `PM_STAKE` | 5 | dollars per trade |
| `PM_MAX_TRADES_PER_DAY` | 5 | new entries per UTC day |
| `PM_MAX_DAILY_LOSS` | 15 | no new entries once realised loss today reaches this |
| `max_open` (best_setup.json) | 20 | open positions at once |
| `data/pm_weather/STOP` | file | `touch` it to stop new entries immediately; delete it to resume |

To stop completely: `sudo systemctl stop pm-weather-bot` (or Ctrl-C). Open take-profit orders stay on Polymarket. Cancel them on the site if you want out.

## Files

- `data/pm_weather/bot_log.jsonl`: every signal, order response, entry and exit
- `data/pm_weather/bot_state.json`: open and closed positions with P&L
