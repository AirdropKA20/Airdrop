# Weather bot (Polymarket)

`live.py` trades Polymarket's daily temperature markets ("Highest temperature
in Miami on ...", "Lowest temperature in Seoul on ...") with real money, using
**limit orders** on markets whose day is today. `weather_no.py` is the older
paper-only scanner (no keys, never trades).

## Live trading (real money): `live.py`

```
pkg install -y python build-essential rust binutils
pip install py-clob-client-v2
cp env.example .env && nano .env && chmod 600 .env
python live.py check     # tests your keys, shows your USDC balance and the settings
python live.py           # trades for real: a round every 5 minutes
python live.py once      # one round now
python live.py cancel    # cancel this bot's limit orders (when it is not running)
python live.py report    # every fill scored against how its market settled
```

Only one copy can run: a second one refuses to start. Ctrl+C, `pkill -f live.py`
or closing the Termux session cancels the bot's resting orders before it exits
(`python live.py cancel` does the same when the bot is not running). Set
`LIVE=no` in `.env` to only print orders.

### The strategy (STRATEGY=maker, the default)

Every 5 minutes, for each city whose market day is today (local time):

1. The airport reports (METAR) give the high or low so far. A daily high
   can't end below the highest reading so far, and a low can't end above the
   lowest. The rest of the day comes from the hourly forecast blend, corrected
   by how wrong it is right now, with its uncertainty widened 1.5x. That gives
   every bucket a chance of winning.
2. It wants a bucket's **YES** when the model is at least **80%** sure, and its
   **NO** when the model is at least **90%** sure.
3. It places a **limit buy 1c above the best bid**, only if that price is
   between **0.47 and 0.65**, for **5 shares**. Orders are post-only: they
   rest in the book and never buy at the asking price (no taker fee).
4. Orders expire after 15 minutes. Every round, each order is kept, re-priced
   (the best bid moved) or cancelled (the model changed its mind). A bucket
   that got a fill is never bought again.
5. Highs trade from 14:00 local, lows from 12:00, until 23:00. The airport
   report must be less than 100 minutes old.

Most rounds take about 10 seconds. The first round each hour takes about a
minute, because it downloads new forecasts.

### What to expect

**Test.** It used every real Polymarket trade from Nov 24 to Dec 15 (22
days), and only forecasts made a day earlier, so nothing the bot could not
have known at that moment:

- An order counts as filled when a real trade of at least 5 shares sold at
  1c below our price, so we would have been first in line.
- NO needs model >= 90%. Lows trade from 12:00 in every row.

| Rule | fills | won | return per $ (90% range) |
|---|---|---|---|
| Highs from 09:00, YES >= 70% (first version) | 109 (5 a day) | 62% | +8% (-6% to +21%) |
| Highs from 14:00, YES >= 70% | 47 (2 a day) | 70% | +23% (+4% to +43%) |
| **Highs from 14:00, YES >= 80% (current)** | **25 (1 a day)** | **76%**, avg price 0.58 | **+31%** (+4% to +55%) |

YES >= 80% cut the losing fills from 14 to 6 and the profit from $30 to $23
(at 5 shares, 22 days): about **+$1 a day**. It was much better in the first
half (Nov 24 - Dec 7: +44%) than in the second (Dec 8 - 15: +5%).

**Be realistic.** The first test (+20% with highs from 09:00) used archived
forecasts. For the later hours of the day, those were made after the moment
of the trade. Without them, morning trades lost money: the rest of the day
still depends on the forecast, and traders with fresher information fill our
bids when the model is wrong. The 14:00 start and YES >= 80% were picked
after seeing this data, so treat them as likely, not proven. Adding each city's measured forecast
bias to the model was also tested; it made results worse, so it is not used.

**Things that did not work.** Buying the same picks at the asking price was
5-8 points worse. Every other 0.47-0.65 strategy tested lost money, across
15,455 closed markets of every kind.

**Your 2-3 losses out of 10.** At an average price of 0.57 you need 57%
wins to break even. Per 10 fills of 5 shares:

- 7 wins: about +$6.50
- 6 wins: about +$1.50
- 5 wins: about -$3.50

**Judge it after about 30 fills** (about a month) with `python live.py report`. The report
shows lines marked "limit YES" and "limit NO", and whether the model's
confidence predicted the results.

### Limits (all in `.env`)

| setting | default | what it does |
|---|---|---|
| `SHARES` | 0 (= 5) | shares per order (Polymarket's minimum is 5) |
| `LOSS_STOP` | 10 | **daily loss cap**, explained below |
| `MAX_ORDERS` | 6 | limit orders resting at the same time |
| `DAILY_MAX` | 100 (25 in env.example) | $ of fills plus resting orders per day. This is also the most one day's fills can lose. |
| `MAX_OPEN` | 250 | $ in unsettled positions |
| `MAX_PER_CITY_DAY` | 3 | buckets per city per day (they tend to lose together) |
| `MAKER_YES` / `MAKER_NO` | 0.80 / 0.90 | how sure the model must be |
| `MAKER_MIN` / `MAKER_MAX` | 0.47 / 0.65 | price band |
| `MAKER_IMPROVE` | 0.01 | bid this much above the best bid |
| `MAKER_TTL_MIN` | 15 | minutes before an order expires |
| `MAKER_LOOP_MIN` | 5 | minutes between rounds |

**How the daily loss cap works.** The bot counts today's (UTC) limit fills:

- A fill whose market has settled counts at its real result.
- A fill whose market is still open counts at the model's current chance of
  winning. That chance comes from the airport readings so far, so late in a
  city's day it is close to the final result.

If the total reaches **-$10**, the bot cancels its resting orders and places
no new ones until 00:00 UTC.

**Other controls:**

- **Emergency stop:** `touch ~/weather_no_data/STOP`. This cancels resting
  orders and blocks new ones. Remove the file to resume.
- **Logs:** every fill is logged in `~/weather_no_data/live_orders.jsonl`.
  Resting orders are tracked in `~/weather_no_data/maker_orders.json`.
- **Claiming winnings:** you must claim winnings on polymarket.com ("Claim").
  The bot does not redeem them.

### The old rule (STRATEGY=taker)

`STRATEGY=taker` in `.env` brings back the previous strategy: buy NO at the
asking price (0.70-0.90) when the model is at least 95% sure, with a
fill-or-kill order. Bet size follows `STAKE`, `STAKE_MAX`, `KELLY` and
`MAX_RISK_PCT`, or `SHARES`. It runs a round every 15 minutes. On real trade
prices it came out about break-even.

### Check the model with real prices: `python intraday.py review`

Every round the bot logs each confident call with its real price to
`~/weather_no_data/seen.jsonl`. `python intraday.py review` scores those
calls against how the markets settled, by price band and confidence. Trust
that table over any backtest. `python intraday.py scan` shows today's model
picks without trading.

## Paper scanner: `weather_no.py` (no keys, never trades)

It looks at tomorrow's markets for 49 daily-high and about 30 daily-low cities.
It forecasts the settlement station with six weather models, each corrected
for its own recent bias. It then paper-buys NO on buckets at least 3°F (1.7°C)
from the forecast, when NO costs 50-97c with an edge of 5% or more.

```
pkg install -y python
python weather_no.py            # scan once
python weather_no.py loop       # scan every 30 minutes
python weather_no.py report     # win rate and P&L of settled paper trades
```

Day-ahead picks lost money when traded live. The forecast error was learned
from forecasts made only hours ahead, so 1-2 days ahead the model was
overconfident. That is why live trading uses only same-day markets. Data is
kept in `~/weather_no_data/`.
