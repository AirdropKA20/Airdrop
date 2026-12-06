# Weather NO bot (Polymarket, paper only)

One file, `weather_no.py`. It needs only Python: no pip packages and no keys.
It **never places orders**: it prints picks and keeps a paper log.

## What it does

For the 49 cities in Polymarket's daily "Highest temperature in ..." markets it:

1. Reads each market's settlement station (airport weather report).
2. Forecasts that day's high at the station with six weather models, each
   corrected for its own recent bias there. Bias and accuracy are measured on the
   last ~35 days of Polymarket results for the city.
3. Buys **NO** (on paper) on buckets that are far from the forecast:
   - at least 4°F (2.2°C) from the forecast
   - the model gives the bucket 10% chance or less
   - NO costs 50–95c, with at least 3% edge after fees
4. Trades tomorrow's markets, and today's only before 10:00 local time.

In a one-year backtest this type of trade won 80–92% of the time for a +2% to
+8% return. Each win is small (you pay 80–95c to win $1), so one loss wipes out
several wins.

## Termux

```
pkg install -y python
python weather_no.py            # scan once
python weather_no.py all        # also show near misses
python weather_no.py loop       # scan every 30 minutes
python weather_no.py report     # win rate and P&L of settled paper trades
```

The first run of each day calibrates all cities (a few minutes). Data is kept in
`~/weather_no_data/`. The settings are at the top of `weather_no.py`.

Judge it only after 100+ settled paper trades.

## Live trading (real money): `live.py`

Separate file, opt-in. Same picks as above, plus hard limits.

```
pkg install -y python build-essential rust binutils
pip install py-clob-client
cp env.example .env && nano .env && chmod 600 .env
python live.py once      # dry run (LIVE=no): shows the orders it would send
python live.py check     # tests your keys and shows your USDC balance
# when happy: set LIVE=yes in .env
python live.py           # trades every 30 minutes
```

- Orders are fill-or-kill limit orders at the live ask, re-checked against
  the model just before sending. Nothing is left resting on the book.
- One order per bucket, ever. Limits: `STAKE`, `DAILY_MAX`, `MAX_OPEN`,
  `MAX_PER_CITY_DAY` in `.env`.
- Emergency stop: `touch ~/weather_no_data/STOP` (remove the file to resume).
- Every order and the exchange's reply are logged in `~/weather_no_data/live_orders.jsonl`.
- Winnings must be claimed on polymarket.com ("Claim"); the bot does not redeem.
