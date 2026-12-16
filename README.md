# Weather bot (Polymarket)

`live.py` trades Polymarket's daily temperature markets ("Highest temperature
in Miami on ...", "Lowest temperature in Seoul on ...") with real money, on
markets whose day is today. By default it uses **limit orders** that wait in
the order book (`STRATEGY=maker`); `STRATEGY=ask` buys at the asking price
instead, for more bets (see "More bets" below). `weather_no.py` is the older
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
   between **0.20 and 0.65**, for **5 shares**. Orders are post-only: they
   rest in the book and never buy at the asking price (no taker fee).
4. Orders expire after 15 minutes. Every round, each order is kept, re-priced
   (the best bid moved) or cancelled (the model changed its mind). A bucket
   that got a fill is never bought again.
5. Highs trade from 14:00 local, lows from 10:00, until 23:00 (`START_HOUR`
   and `LOW_START_HOUR` in `.env`). The airport report must be less than 100
   minutes old. At most 20 orders rest at once; the most confident go first.
6. Cities listed in `SKIP_CITIES` are never traded. If `CITIES` is set, only
   those cities are traded (see "Which cities" below).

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
| $23 | 5 | 1.4 | 87% | **+2.12** (+1.95 / +2.43) | -$0.60 |
| $50 | 5 | 1.4 | 87% | **+2.12** (+1.95 / +2.43) | -$0.60 |
| $100 | 15 | 1.4 | 87% | **+3.68** (+2.94 / +4.97) | -$0.56 |
| $200 | 20 | 1.4 | 87% | **+4.11** (+3.25 / +5.62) | -$0.56 |

- Daily lows made about two thirds of the profit: 93-94% of their fills won,
  at an average price of about 0.42. Highs won 76-86% at 0.55-0.62.
- At $23, a top price of 0.75 made less (+$1.59 a day, or +$1.36 with a $5
  daily loss cap) and had worse days (down to -$3.30). Bids at 0.65-0.75 won
  only 70% of the time and lost money. With $100 or more, 0.75 made more
  (+$4.51 a day at $100, +$5.28 at $200), but with days down to -$5 to -$9.
- With 5 shares, $23 is enough: $50 with 5 shares made the same. To earn
  more, raise `SHARES` as the balance grows (table below). Bigger orders help
  less and less, because sellers trade only a few shares at a time, so a big
  order fills only partly.
- **Why not $5 a day.** More money helps only up to a point. Replay with the
  default rules (9 cities skipped), `SHARES` grown with the balance,
  `DAILY_MAX` equal to the balance:

  | balance | `SHARES` | $ a day (forecasts a day earlier / newest forecasts) | worst day |
  |---|---|---|---|
  | $23 | 5 | +1.88 / +1.88 | -$0.60 |
  | $50 | 10 | +2.71 / +3.12 | -$1.08 |
  | $100 | 15 | +3.30 / +3.98 | -$0.56 |
  | $200 | 30 | +3.94 / +4.86 | -$1.02 |
  | $400 | 40 | +3.94 / +5.03 | -$6.02 |
  | $800 | 60 | +3.52 / +4.95 | -$18.43 |

  Past 40 shares the profit stops growing and bad days get deeper. $5 a day
  showed up only with a top price of 0.75 (`MAKER_MAX`) and $200 or more:
  +$5.01 a day at $200 with 20 shares and +$5.87 at $400 with 40 shares
  (+$4.42 and +$3.37 with the newest forecasts), with days down to -$15 and
  -$30. At $23, bigger orders did not help (10 shares: +$1.88 a day; 15 shares
  had a -$9.30 day): the balance can fund only a few orders at once.
- Other ways looked at, none of which gave more: buying every bucket of an
  event (YES or NO) when the prices add up wrong (135 live events: the best
  basket lost 0.9c per $1, so no risk-free profit), and buying near-certain
  outcomes at 0.90-0.995 (taking the ask: 0.1-0.7 buys a day, about +$0.05 a
  day; bidding there lost money).
- If every order had always sat exactly 1c above each trade (the best case),
  the numbers are about 5-20% higher.

### Which cities

**Test.** For all 92 markets (48 highs and 44 lows), a year of airport
reports (Dec 2025 - Nov 20 2026, read as the markets read them) and the
forecasts made the day before. Every trading hour of every day, the bot's model
was rebuilt and its calls of 85% or more on the buckets next to the reading so
far were scored. No prices are involved, so this measures only how far the
model can be trusted in each city.

- The model's confident calls were wrong 1.4% of the time for a typical high
  and 2.1% for a typical low. Lows are harder: they can still drop late in the
  evening.
- **Least predictable (`SKIP_CITIES`):** denver-low (wrong 14.5% of the time,
  17% in Dec-Feb), austin-low (7.1%, 11% in Dec-Feb), munich-low (6.5%),
  los-angeles-low (6.1%), beijing-low (5.7%), chengdu (5.5%), guangzhou (5.5%),
  sao-paulo (6.8% in Dec-Feb) and san-francisco (6.3% in Dec-Feb).
- **Most stable (wrong at most 1.5%, and at most 2% in Dec-Feb), 32 markets:**
  amsterdam, ankara, atlanta, austin, busan, cape-town, dallas, denver,
  guangzhou-low, houston, istanbul, jeddah-low, karachi, karachi-low, london,
  london-low, los-angeles, lucknow, manila, mexico-city, miami, milan,
  paris-low, qingdao, seattle-low, seoul-low, shanghai, shenzhen, singapore,
  taipei-low, tel-aviv, tokyo-low.

Then the round-by-round replay (Nov 24 - Dec 15, real prices, $23, 5 shares,
`DAILY_MAX=25`, `LOSS_STOP=5`), trading each city list:

| cities | fills in 22 days | won | $ a day, prices 0.45-0.65 | $ a day, 0.20-0.65 |
|---|---|---|---|---|
| only the 32 most stable | 4-5 | 100% | +0.31 to +0.41 | +0.38 to +0.39 |
| all but the 9 least predictable | 16-18 | 83-94% | +0.83 to +1.21 | +1.88 to +2.00 |
| all 92 | 18-21 | 86-94% | +0.99 to +1.36 | +2.12 to +2.27 |

- The stable cities rarely give a bet. The market prices them well too, so
  the model seldom disagrees with it. Most fills came from less predictable
  cities, where the market gets it wrong more often.
- When the model disagreed with the market (it was 85% sure, the price was
  0.45-0.65), the 37 cities with a yearly error of 1.5% or less won 60 of 62
  times; the others won 126 of 136.
- 22 days give only 0 to 3 fills per city, too few to rank cities by profit.
- Skipping the 9 least predictable cost about $0.15 a day in the replay. Their
  few replay fills happened to win, but over a year the model was wrong 5-15%
  of the time on them (the live Austin-low loss on Dec 15 is one example).
- Prices 0.45-0.65 made about half as much as 0.20-0.65, at the same win rate:
  fewer fills, and each win pays less (a win at 0.30 pays $0.70 a share, a
  win at 0.55 only $0.45).

**The earlier tests were too optimistic.** They counted a fill 1c above every
trade, including trades in sudden price moves that a bot checking every 5
minutes cannot catch at that price. Replayed round by round, the settings
used until Dec 16 (NO >= 90%, prices 0.47-0.65, 6 orders) made +$0.20 to
+$0.45 a day, and the first version (highs from 09:00, YES >= 70%) about broke
even, with 56% of fills won. Live, that version won 8 of its first 14 settled
fills (57%), so the replay matches real trading.

**Be realistic.** 22 days is a short test, and these settings were picked from
thousands tried, so expect less live. Adding each city's measured forecast
bias made results worse, so it is not used.

**Things that did not work.** In the replay: NO at 80% (+$1.43 a day at $50),
prices up to 0.75 or 0.85, bidding 2-3c above the best bid, a round every 2 minutes,
and 6 resting orders (half the profit). Buying at the asking price over
0.20-0.85 was 5-8 points worse (inside 0.45-0.65 see "More bets" below). Every
other 0.47-0.65 strategy tested lost money, across 15,455 closed markets of
every kind.

**Losses.** At an average price of 0.60 you need 60% wins to break even. Per
10 fills of 5 shares:

- 8 wins: about +$10
- 7 wins: about +$5
- 6 wins: about $0
- 5 wins: about -$5

**Judge it after about 30 fills** (about 3 weeks) with `python live.py report`:
about 4 in 5 should win. The report shows lines marked "limit YES" and
"limit NO", and whether the model's confidence predicted the results.

### More bets: STRATEGY=ask

The default waits for a seller to hit its bid, so on the 32 most stable
cities it buys only 4-5 times in 22 days. `STRATEGY=ask` buys at the asking
price instead (fill or kill, nothing rests in the book), so it buys whenever
the price is inside the band:

1. Same model and rounds (every 5 minutes). It wants a bucket's YES or NO when
   the model is at least **75%** sure (`ASK_P`).
2. It reads the order book and buys 5 shares when the **asking price is
   0.45-0.65** (`ASK_MIN`, `ASK_MAX`) and at least 5 points under the model's
   chance (`ASK_EDGE`). If the best ask holds fewer than 5 shares, it pays up
   to 1c more for the rest (`ASK_SLIP`); if the book is still too thin, nothing
   is bought and the next round tries again.
3. Highs from 12:00 local, lows from 09:00, until 23:00. In the replay most
   buys came in the first two hours after that start. At most 3
   buckets per city per day; `DAILY_MAX`, `LOSS_STOP` and the STOP file work
   as before. A bucket that was bought is never bought again.
4. Made for `CITIES=stable` (the 32 cities above).

```
STRATEGY=ask
CITIES=stable
START_HOUR=12
LOW_START_HOUR=9
LOSS_STOP=5
DAILY_MAX=25
```

**Test.** The same round-by-round replay (Nov 24 - Dec 15, real prices,
forecasts made the day before), $23, 5 shares, the 32 stable cities. A buy
counts only where a real trade bought the same side, at or below the bot's
price, within 1 to 3 minutes after its round. It pays that trade's price plus
the weather taker fee (1% x price x (1 - price), about 0.25c a share). A live
bot also buys asks that nobody else took in that time, and the replay cannot
see those, so live fills will differ.

| fills counted within | bets a day | won | $ a day | worst day | losing days |
|---|---|---|---|---|---|
| 1 minute | 5.2 | 62% | +0.77 | -$6.34 | 10 of 22 |
| 2 minutes | 4.9 | 53% | -0.87 | -$8.31 | 12 of 22 |
| 3 minutes | 7.6 | 62% | +1.72 | -$6.19 | 8 of 22 |

With the newest forecasts instead of the day-before ones: +1.70, -0.07 and
+1.79 a day, with 65%, 58% and 62% won.

- **The edge is thin.** The average price paid was 0.57, so you need to win
  58% to break even. The six replays won 53-65% (60% on average), and made
  from -$0.87 to +$1.79 a day (+$0.84 on average) just by changing how fills
  were counted. 22 days cannot tell this from break-even. Paying 1c a share
  more than the replay did takes off about $0.35 a day.
- **Per 7 bets of 5 shares at 0.57:** 5 wins about +$5, 4 wins about $0, 3
  wins about -$5. Losing 3 of 7 is the break-even point, not a profit.
- Restricting to the stable cities did not change the replay result: all
  92 markets won 54-64% (+$1.77 a day on average), all but the 9 least
  predictable 55-62% (+$0.93). The stable list is there to avoid freak
  losses, not because it earned more in these 22 days.
- Compare the default: 1.4 fills a day, 87% won, +$2.12 a day over all
  cities (table above). `ask` makes more bets, each with a much smaller edge.
- **Judge it after 60 bets** (about 10 days) with `python live.py report`
  (lines marked "ask YES" and "ask NO"). If fewer than 58% won, switch back to
  `STRATEGY=maker`.

### Limits (all in `.env`)

| setting | default | what it does |
|---|---|---|
| `STRATEGY` | maker | `maker` (limit orders), `ask` (buy at the asking price), `taker` (old rule) |
| `ASK_P` | 0.75 | `ask`: how sure the model must be |
| `ASK_MIN` / `ASK_MAX` | 0.45 / 0.65 | `ask`: band for the asking price |
| `ASK_EDGE` | 0.05 | `ask`: the model's chance must be this far above the price |
| `ASK_SLIP` | 0.01 | `ask`: when the best ask is thin, pay up to this much more for the rest |
| `SHARES` | 0 (= 5) | shares per order (Polymarket's minimum is 5) |
| `LOSS_STOP` | 10 | **daily loss cap**, explained below |
| `MAX_ORDERS` | 20 | limit orders resting at the same time |
| `DAILY_MAX` | 100 (25 in env.example) | $ of fills plus resting orders per day. This is also the most one day's fills can lose. |
| `MAX_OPEN` | 250 | $ in unsettled positions |
| `MAX_PER_CITY_DAY` | 3 | buckets per city per day (they tend to lose together) |
| `MAKER_YES` / `MAKER_NO` | 0.85 / 0.85 | how sure the model must be |
| `MAKER_MIN` / `MAKER_MAX` | 0.20 / 0.65 | price band |
| `START_HOUR` / `LOW_START_HOUR` | 14 / 10 | local hour from which today's highs / lows are traded |
| `SKIP_CITIES` | (none; 9 in env.example) | never trade these, comma-separated as in the market links (`denver-low,austin-low`) |
| `CITIES` | (all) | trade only these, e.g. `london,miami-low`; the word `stable` stands for the 32 most stable cities above |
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
