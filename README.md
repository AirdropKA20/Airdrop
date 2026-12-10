# Weather NO bot (Polymarket)

One file, `weather_no.py`. It needs only Python: no pip packages and no keys.
It **never places orders**: it prints picks and keeps a paper log.

## What it does

For Polymarket's daily "Highest temperature" (49 cities) and "Lowest temperature"
(~30 cities) markets it:

1. Reads each market's settlement station (airport weather report).
2. Forecasts that day's high at the station with six weather models, each
   corrected for its own recent bias there. Bias and accuracy are measured on the
   last ~35 days of Polymarket results for the city.
3. Buys **NO** on buckets that are far from the forecast:
   - at least 3°F (1.7°C) from the forecast
   - the model gives the bucket 15% chance or less
   - NO costs 50–97c, with at least 5% edge after fees
4. Timing (local time at the city): tomorrow's markets until 15:00 the day
   before; today's daily-low markets until 07:00. Never today's daily highs.

### Backtest on settled Polymarket markets (`backtest_no.py`)

About 5 weeks, 94 city markets, real recorded prices plus 3–5c for the
spread, walk-forward calibration, extra forecast error added:

| | trades/day | win rate | return |
|---|---|---|---|
| Daily lows | 6–11 | 88–97% | +11% to +26% |
| Daily highs, entered the day before | 9–18 | 79–90% | +1% to +12% |
| Daily highs, entered the same day | — | ~78% | about 0% (not traded) |

The first version of this test looked far better (99% wins, +30%) because it
used fake prices from empty order books; those are now filtered out. Five weeks
is a short test: treat these as a guide, not a promise.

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

**Live trading uses only TODAY's markets** (`intraday.py scan_today`). The
day-ahead picks above lost money live: their forecast error was learned from
archived forecasts made hours before the day, so 1-2 days ahead the bot was
overconfident (Buenos Aires 32°C, Shanghai 12°C losses: bets against the
bucket the models pointed to). On the day itself the airport reports (METAR)
show what has already happened:

- a daily high can't end below the highest reading so far, a daily low can't
  end above the lowest so far;
- the rest of the day comes from the hourly model blend, corrected by how
  wrong the models are right now, with the uncertainty widened by 1.5x;
- buy NO only if the model is >= 95% sure (backtest: 99.9% of such calls won),
  the live ask is **47-65c** (cheaper means the market strongly disagrees and
  was usually right), edge >= 5c after fees, airport report < 100 min old;
  highs from 09:00 local, **lows only from 12:00** (early lows were 4 of the
  7 backtest losses: a cold front can push the low down later in the day).

Backtest (2 weeks, 77 city markets, 1,000+ city-days, recorded midpoint
prices + 5c): 94-98% wins. With 3°F extra forecast error added: 84-93% wins,
still profitable. The recorded prices are midpoints, so live fills are fewer
and less profitable than this; the bot re-checks the real ask before every order.

`python intraday.py scan` shows today's picks without trading.


Separate file, opt-in. Same picks as above, plus hard limits.

```
pkg install -y python build-essential rust binutils
pip install py-clob-client-v2
cp env.example .env && nano .env && chmod 600 .env
python live.py check     # tests your keys and shows your USDC balance
python live.py           # trades for real every 30 minutes (LIVE=yes is the default)
python live.py once      # one round now
```

- Orders are fill-or-kill limit orders at the live ask, re-checked against
  the model just before sending. Nothing is left resting on the book.
- Bet size grows with the edge (quarter Kelly), between `STAKE` ($5) and
  `STAKE_MAX` ($15), and never above `MAX_RISK_PCT` (3%) of your balance, so
  one loss can't wipe out the profit. Limits: `DAILY_MAX` ($100/day),
  `MAX_OPEN` ($250 unsettled), `MAX_PER_CITY_DAY` (3).
- One order per bucket, ever.
  Set `LIVE=no` to only print orders.
- Emergency stop: `touch ~/weather_no_data/STOP` (remove the file to resume).
- Every order and the exchange's reply are logged in `~/weather_no_data/live_orders.jsonl`.
- Winnings must be claimed on polymarket.com ("Claim"); the bot does not redeem.
- `python live.py report` scores every filled order against how its market settled (win rate, P&L by day and by type).

`intraday.py` (same-day model using live airport METAR reports) is included
but not used for trading yet: only 1 day of price history could be tested.

### Check the rules with real prices: `python intraday.py review`

Backtests can only use recorded *midpoint* prices, which overstate what you can
actually buy at. So every round the bot logs each confident call with its real
price to `~/weather_no_data/seen.jsonl`, and `python intraday.py review` scores
them against how the markets settled, by price band and confidence. After a
few days it shows the true win rate and return of the 47-65c rule. Trust that
table over any backtest.
