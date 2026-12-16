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
2. It wants a bucket's **YES** or **NO** when the model is at least **85%**
   sure.
3. It places a **limit buy 1c above the best bid**, only if that price is
   between **0.20 and 0.75**, for **5 shares**. Orders are post-only: they
   rest in the book and never buy at the asking price (no taker fee).
4. Orders expire after 15 minutes. Every round, each order is kept, re-priced
   (the best bid moved) or cancelled (the model changed its mind). A bucket
   that got a fill is never bought again.
5. Highs trade from 14:00 local, lows from 10:00, until 23:00 (`START_HOUR`
   and `LOW_START_HOUR` in `.env`). The airport report must be less than 100
   minutes old. At most 20 orders rest at once; the most confident go first.

Most rounds take about 10 seconds. The first round each hour takes about a
minute, because it downloads new forecasts.

### What to expect

**Test.** A replay of the bot round by round (every 5 minutes) on every real
Polymarket trade from Nov 24 to Dec 15 (22 days, 92 city markets), with
forecasts made a day earlier, so nothing the bot could not have known:

- Each round the bot places the orders it would have placed live: at most
  `MAX_ORDERS`, most confident first, within the daily, balance and per-city
  limits. Its price is 1c above the last real trade price at that moment.
- An order fills only when a later real trade sold at or below its price, and
  it pays its own price. A sudden drop between rounds fills it at the old,
  worse price, as it would live.
- Winnings come back 12 hours after the market's day ends (you claim them).

The settings were picked on Nov 24 - Dec 7 and checked on Dec 8 - 15. Current
settings, with `DAILY_MAX` equal to the balance:

| balance | `SHARES` | fills a day | won | $ a day (Nov 24 - Dec 7 / Dec 8 - 15) | worst day |
|---|---|---|---|---|---|
| $23 | 5 | 2.0 | 81% | **+1.59** (+1.81 / +1.20) | -$1.06 |
| $50 | 5 | 2.8 | 84% | **+2.54** (+2.70 / +2.26) | -$0.40 |
| $100 | 15 | 2.7 | 83% | **+4.51** (+4.78 / +4.05) | -$5.36 |
| $200 | 20 | 2.8 | 84% | **+5.28** (+5.35 / +5.15) | -$9.06 |

- Most of the profit comes from daily lows: 92-95% of their fills won, at an
  average price of about 0.52. Highs made little (71-78% won at 0.65-0.67).
- Bigger orders help less and less. Sellers trade only a few shares at a time,
  so a big order fills only partly.
- No setting made $6 a day. If every order had always sat exactly 1c above
  each trade (the best case), the numbers are about 30% higher.
- At $23 the balance limits the bot: money in open bets and resting orders
  cannot be used until the markets settle and you claim.

**The earlier tests were too optimistic.** They counted a fill 1c above every
trade, including trades in sudden price moves that a bot checking every 5
minutes cannot catch at that price. Replayed round by round, the settings
used until Dec 16 (NO >= 90%, prices 0.47-0.65, 6 orders) made +$0.20 to
+$0.45 a day, and the first version (highs from 09:00, YES >= 70%) about broke
even.
That matches what the bot did live in mid-December.

**Be realistic.** 22 days is a short test, and these settings were picked from
thousands tried, so expect less live. Adding each city's measured forecast
bias made results worse, so it is not used.

**Things that did not work.** In the replay: NO at 80% (+$1.43 a day at $50),
prices up to 0.85, bidding 2-3c above the best bid, a round every 2 minutes,
and 6 resting orders (half the profit). Buying at the asking price was 5-8
points worse. Every other 0.47-0.65 strategy tested lost money, across 15,455
closed markets of every kind.

**Losses.** At an average price of 0.60 you need 60% wins to break even. Per
10 fills of 5 shares:

- 8 wins: about +$10
- 7 wins: about +$5
- 6 wins: about $0
- 5 wins: about -$5

**Judge it after about 40 fills** (2-3 weeks) with `python live.py report`:
about 4 in 5 should win. The report shows lines marked "limit YES" and
"limit NO", and whether the model's confidence predicted the results.

### Limits (all in `.env`)

| setting | default | what it does |
|---|---|---|
| `SHARES` | 0 (= 5) | shares per order (Polymarket's minimum is 5) |
| `LOSS_STOP` | 10 | **daily loss cap**, explained below |
| `MAX_ORDERS` | 20 | limit orders resting at the same time |
| `DAILY_MAX` | 100 (25 in env.example) | $ of fills plus resting orders per day. This is also the most one day's fills can lose. |
| `MAX_OPEN` | 250 | $ in unsettled positions |
| `MAX_PER_CITY_DAY` | 3 | buckets per city per day (they tend to lose together) |
| `MAKER_YES` / `MAKER_NO` | 0.85 / 0.85 | how sure the model must be |
| `MAKER_MIN` / `MAKER_MAX` | 0.20 / 0.75 | price band |
| `START_HOUR` / `LOW_START_HOUR` | 14 / 10 | local hour from which today's highs / lows are traded |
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
