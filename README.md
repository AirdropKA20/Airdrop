# Weather bot (Polymarket)

`live.py` trades Polymarket's daily temperature markets ("Highest temperature
in Miami on ...", "Lowest temperature in Seoul on ...") with real money, on
markets whose day is today. By default it uses **limit orders** that wait in
the order book (`STRATEGY=maker`); `STRATEGY=ask` buys at the asking price
instead, for more bets (see "More bets" below). `weather_no.py` is the older
paper-only scanner (no keys, never trades).

`crypto.py` is a separate bot for Polymarket's crypto up/down markets; see the last
section. It starts in watch mode and places no orders.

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
| `SKIP_LOWS` | yes | `yes` = never trade "lowest temperature" (`-low`) markets. The day's low can still fall in the evening: a Beijing bet on a low of -8 C (bought in the morning, when -8 had been reached) lost when the airport read -9 C at 23:00. Highs have the same risk in the afternoon, but the bot only starts them from 12:00 |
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

## Crypto up/down: `crypto.py` (BTC, ETH, SOL, XRP, HYPE)

Polymarket's "Bitcoin Up or Down" markets (also ETH, SOL, XRP, HYPE) pay $1 for
"Up" when the price at the end of the window is at or above the price at its
start. Windows: 5 minutes, 15 minutes, 1 hour (and daily). **There is no
10-minute market.** The result comes from Chainlink's 60-second average price
(`<coin>-usd-twap-60s-streams`). Taker fee per share: `rate x price x (1 - price)`,
with rate 0.05 for BTC 5- and 15-minute markets (1.25c at 50c) and 0.01 for all
other crypto (0.25c at 50c). Makers pay nothing. Min order 5 shares, tick 1c.

```
python crypto.py check     # warms up (~15 s), waits for the next decision minute, shows all coins; never trades
python crypto.py           # watch mode: logs every decision point with the real order books; no keys, no orders
python crypto.py report    # scores the logs on how the windows really settled (paper trading) + the tests that matter
```

It runs **two rules side by side**, each with its own switch, log, daily limits and
loss stop (they only share the "one bet per window" check and the balance):

| rule | when it looks | what it bets on | win rate you should expect | real orders |
|---|---|---|---|---|
| early (indicators) | minute 0-1 of a 5-minute window (15-minute: 0-3) | the side whose price is off by about 3c or more after the indicators' correction | about 45-50%: a coin flip with a small edge, if any | `CRYPTO_LIVE=yes` |
| **late favourites** | the last minute of a 5-minute window: 60, 45 and 30 s before the end | the side that is already clearly ahead, only when its real price is below its calibrated chance | 95-99%: you win nearly always, but one loss costs 20-30 wins | `CRYPTO_LATE_LIVE=yes` |

The late rule is **watch only until you switch it on**: it logs every look and
`report` (section C) scores it on the real settled windows.

It needs only `crypto.py`, `cryptofeat.py` and `crypto_model.json` next to
`live.py` (real orders reuse `live.py`'s tested order code and `.env`). Settings
are `CRYPTO_*` lines in `.env` (see `env.example`). It uses about 100 MB of data a
day (Coinbase's trade tape), plus about 50 MB for the late looks. `crypto_fit.py` rebuilds the model (needs numpy and
150 days of candles; not for the phone). Real orders need `CRYPTO_LIVE=yes`;
the weather bot's `LIVE=` setting does not affect it.

**Read this before going live: no profit has been shown, for either rule.** In every real-price test the indicators were at best a hair above zero and the sample was one coin (BTC). The late rule has the best odds of the ideas tested, but its prices were fair in the 115 recorded windows, so it may never fire, and the most it can earn is about +1c a share. Details below.

### The setup

Once a minute, for each coin, the bot rebuilds the 1-minute candle that just
closed from Coinbase's trade tape (Coinbase's candle service lags and shows
half-finished candles, so it is only used for candles older than 10 minutes) and
computes, all in "1-minute sigma" units (so a quiet night and a wild US open
look alike):

| you asked for | how it is measured |
|---|---|
| FVG (fair value gap) | 3-bar gaps on 1-, 5- and 15-minute bars, until price trades back through them: distance to the nearest unfilled bullish gap below (support) and bearish gap above (resistance), "inside a gap", recent gap momentum |
| liquidity sweep | price pokes through a swing high/low (pivots), the previous hour's or the previous day's high/low and closes back inside the same bar; recent bullish/bearish sweeps per bar size, fading with time |
| order flow | volume delta (buy minus sell volume) per minute from where the candle closed in its range, plus the tick rule; imbalance over 3/5/15/60 minutes; price-vs-flow divergence |
| VWAP | anchored at 00:00 UTC and rolling 60 minutes: distance, band position, slope, volume vs normal |
| EMA | 9/21/55: fast-slow gap, distance of price to EMA21/EMA55, EMA21 slope |

Where a 5-minute window is 0-1 minutes old, or a 15-minute window 0-3 minutes old,
a ridge logistic regression (fitted per window length and minute, on 149 days
of five coins) turns "how far is the price from the start price, in units of
the move still to come" plus those indicators into P(Up) ("model"). The first
part alone is a plain digital-option model ("base"); the indicators only correct it.

**The bot does not trade the model's price level**, because Polymarket's price
is fresher than anything a phone can see (table below). It trades only the
*correction*: chance = the market's own mid price, moved by `CRYPTO_SHRINK`
(0.7) of what the indicators changed (in logit space). Stale prices cancel out
of that difference, because base and model use the same price. The bot buys the
side whose chance minus asking price minus fee is at least `CRYPTO_EDGE` (2c),
when the book is tight (spread <= 3c), the ask is 0.25-0.75, the base model is
within 12c of the market (else something is off) and the ask holds 5 shares.
That needs a correction of about 4c for BTC (5% fee) and 3c for the other coins.
`CRYPTO_RULE=model` is the first version (trade the model's own price, edge 5c);
`report` scores both rules on the same log. Each decision prints the three
indicators that moved the model most. Real orders are limited to 5-minute
windows (`CRYPTO_LIVE_TFS=5`) until the 15-minute lines in `report` prove
themselves; watch mode logs both. The 1-hour windows are left out (no signal,
spreads of 6-8c); HYPE and XRP are logged but their spreads usually fail the filter.

### Late favourites: the high-win-rate rule

**Idea.** The result is Chainlink's 60-second average at the end. With 60 s or
less to go, most of that average is already known, so a coin that is clearly
ahead of its start price nearly always finishes ahead. The bot computes `z` = how
many sigmas ahead the expected final average is (the seen part of the last minute
is fixed, only the rest can move; sigma is the coin's own 1-minute volatility),
and turns it into a win chance with a table measured on 215,935 five-minute
windows (149 days x 5 coins, decision 60 s before the end):

| leader ahead by (sigma) | plain normal curve says | really won | difference |
|---|---|---|---|
| 0 - 0.5 | 59.7% | 63.4% | +3.7c |
| 0.5 - 1 | 77.1% | 82.4% | +5.3c |
| 1 - 1.5 | 89.1% | 92.9% | +3.7c |
| 1.5 - 2 | 95.8% | 97.2% | +1.4c |
| 2 - 2.5 | 98.7% | 98.7% | 0 |
| 2.5 - 3 | 99.7% | 99.5% | -0.1c |
| 3 - 4 | | 99.8% | |

**Rule.** At 60, 45 and 30 s before the end of a 5-minute window, for each coin: the
leader must be at least `CRYPTO_LATE_Z` (1.5) sigma ahead; the market's own price
for it must be at least `CRYPTO_LATE_MKT_MIN` (0.80) (if Polymarket disagrees with
the exchange, one of them is wrong, so the bot stays out); its real ask must be at
most 0.985, the spread at most 3c and 5 shares must be offered; and
`chance - 0.5c - ask - fee` must be at least `CRYPTO_LATE_EDGE` (2c). That is a
real price a few cents under the calibrated chance: at 2.5 sigma, an ask of 0.96
or lower. It buys 5 shares fill-or-kill, one bet at a time (the coins move
together, so a second one only doubles the same risk), at most 10 a day, and
stops for the day at `CRYPTO_LATE_LOSS_STOP` ($4) of settled late losses, which
means after the first loss.

**Refused orders.** In the last minute the book is thin, and Polymarket often answers a
fill-or-kill buy with "order couldn't be fully filled" (nothing is bought). In the first
two days 13 of 24 real attempts were refused; of those 13, 12 would have won. So after
such a refusal the bot reads both books again and, if the rule still says buy with the
fresh ask (same edge, ask and spread limits), tries again, at most `CRYPTO_LATE_RETRIES`
(2) more times and only while 8 s or more are left. It never retries any other error
(a timeout might have gone through), and the price is never raised past what the edge
rule allows. The log row says `(try 2)` for such a fill.

**What the real prices say (read this):**

| test | result |
|---|---|
| BTC prints, 10 days, cluster-robust: win-minus-price per share by price band | cheap tickets 10-40c: **-0.8 to -3.5c** (the worst band, so "lose 7 of 10 for a big win" costs the most); middle: about -1c; favourites 75-97c in the last 90 s: **+0.7 to +2.1c** (about 1.6 se, picked after looking, so weak) |
| 115 settled windows with recorded books (90 five-minute, 25 fifteen-minute, Dec 17) | the favourite's ask follows fair value: at 1.5+ sigma it was 0.965-0.999, which leaves no room for the 2c edge. EV a share by time left: 90 s -1.9 +- 3.4c, 60 s -3.7 +- 5.2c, 45 s +1.5 +- 0.5c, 30 s +1.9 +- 1.3c, 20 s +3.8 +- 2.3c (small samples) |
| odd books late in a window | favourite asks of 0.01, 0.10, 0.39 when our price disagreed with Polymarket's. That is why the market must agree |

So the rule is an anomaly hunter: it will often do nothing, and it buys only when
a favourite is quoted a few cents cheaper than it should be. Section C of
`report` shows, for every look in the log, how often it would have fired and what
it would have made.

**The money, honestly.** At an ask of 0.95 you win 5c a share when right and lose
95c when wrong: break-even win rate 95-98% and one loss wipes out 20-30 wins.
A bet of 5 shares risks about $4.75 to make about $0.25 (a few cents more at
a bigger edge). If the best real-price result (+1 to +2c a share) held, 10 bets a
day would make $0.50-1 a day, nowhere near $5 a day, and each bet puts about a
quarter of a $20 balance at risk. Turn it on only after section C shows 300+ bets
with EV above twice its "+-", the same sign in the first and last part, and a
loss rate no worse than the table's.

### What the tests say

| test | result |
|---|---|
| 149 days x 5 coins, trained on the first 60 / 90 / 120 days and tested on the next 30 each time: does the model beat the plain price-distance model? | A little. Log-loss gain (x1e-4, three folds): 5m+0 +15 +7 +8, 5m+1 +10 +12 +6, 15m+0 +9 +1 +5, 15m+1 -1 +7 +17, 15m+2 -1 +7 +8, 15m+3 0 +10 +21. About 0.1-0.3% better. None from minute 2 of a 5-minute window on, none for 1-hour windows. |
| which indicators carry it (5m+0) | EMA stretch +10, VWAP +11, order flow +8, FVG +7, liquidity sweeps +3, and plain 5/15/60-minute momentum +10. The main effect is "price stretched above EMA55 falls back"; sweeps add least. |
| real BTC prices (863 five-minute windows, 960 fifteen-minute windows with real trades): buy when the model sees >= 3c edge | **Loses.** 5m: -1.2 to -2.4c a share, 15m: -2.6 to -3.7c, after fees. |
| do the indicators add anything to the market's own price? (slope: 0 = nothing, +1 = the market ignores them) | 5m +0.09 +- 0.59, 15m -0.44 +- 0.49: no sign of it. The plain model is worse than the market (-0.16 and -0.45 +- 0.11). |
| buying BTC at any real price from 0.25 to 0.75 | 5m: -0.5 to -1.6c a share, 15m: -0.4 to -1.3c (fee + spread); no price or time-left bucket was clearly positive. 1-hour: -0.6 to +0.3c (zero). |
| the "agreement filter" on real BTC prints: trade only when the market sits within 2-3c of the plain model | Looked good (+3 to +8c a share, 5-minute) **but the same filter with the indicators switched off scored the same.** The gain came from entry prints that were cheap a few seconds before the price moved (look-ahead), not from the indicators. Not used. |
| the final rule (market price + indicator correction) on real BTC prints, first print after the decision, no look-ahead; bet with the correction vs the opposite side at the same threshold | 5-minute: with it +1 to +5c a share, against it -4 to -7c (about 1.3 se, weak evidence it helps). 15-minute: with it -4 to -5c, against it +2c (about 2 se the wrong way). Hence 15-minute is watch-only. |
| best case, synthetic (the market quotes the plain model +- half the spread; 90 days out of sample; 5-minute, edge >= 2c) | ETH 26 bets/day +6.4c a share, SOL 24/day +3.1c, XRP 15/day +5.3c, BTC 10/day +5.1c, HYPE none (spread). Real prices are better than the plain model, so read this as an upper bound, not a forecast. |
| recorded Polymarket quotes (5 coins, 40 minutes) vs the plain model, 5-minute windows: typical gap between market price and model | 5.3c with the exchange price of that second, 6.5c with a 2-second-old price, 7.5c at 4 s, 9.8c at 10 s. The tape on a phone runs 0-4 s behind, so most "edges" the bot sees are old prices. |
| Up + Down asking prices adding to less than $1 (risk-free) | never, in 300 snapshots x 5 coins x 2 window lengths |
| spreads (median) | BTC, ETH, SOL 1c; XRP 1-2c; HYPE 2-6c and thin; 1-hour 6-8c |

So the indicators carry a small real signal against a naive model, but
Polymarket's prices already contain it, and the fee plus spread cost 1-2c a
share. ETH, SOL, XRP and HYPE could not be tested on real prices: Polymarket
deletes the price history of closed up/down markets. That is what watch mode
is for. A replay of "what the bot would have earned" would have been wrong anyway: a
phone sees prices seconds after the exchange does, and a few seconds shift a
5-minute market by several cents (table above). The bot uses the newest trade
it can see as the current price, and `report` shows how old that price was.

### How to find out if it works on your phone

1. `python crypto.py` for 3 days or more (a second Termux session; the weather
   bot can keep running). `termux-wake-lock` keeps the phone awake.
2. `python crypto.py report` shows four things (the output is long: send it through
   `less`, or `python crypto.py report | grep -A60 "^C)"` for one part):
   - **A. do the indicators add anything on top of the real price?** One row
     per window length and per coin. The slope next to "indicators on top" must
     be above 0 by more than twice its "+-" number (near +1 would mean the
     market ignores them). The "+-" counts each quarter-hour once, because all
     coins move together.
   - **B. paper trades with the current settings** (one per window, at the
     logged asking price, fee included), by coin, window length and decision
     minute, with the first 60% and last 40% of the bets shown separately, plus
     both rules at other edge thresholds. A line is believable only with 300+
     bets, EV per share above 0 by more than twice its "+-", and the same sign in
     both parts. With 60 or so lines on the screen, one of them will look good
     by luck: pick a line first, then check it on the next days.
   - **C. late favourites (paper)**: a fairness table (for every look with the
     leader 1+ sigma ahead and the market agreeing: the table's chance, how often
     the leader really won, the average ask and the EV a share after fee), then the
     rule's own paper bets by coin and by seconds left, the first 60% and last 40%,
     the same rule at other edge and sigma settings, how many wins one loss
     costs, and the losing bets. A line with no loss says how big the true loss
     rate could still be: 300 bets without a loss only prove it is below about 1%.
   - **D. real orders** of both rules, win or loss, with the cash that really left
     your balance (late bets show the seconds left).
3. Only then set `CRYPTO_LIVE=yes` (early rule) or `CRYPTO_LATE_LIVE=yes` (late
   rule), and add a window length to `CRYPTO_LIVE_TFS` only when its own lines
   passed. Until then the expected result of live trading is a loss of about the
   fee and spread on every bet (early rule) or an occasional $5 loss against a few
   cents of gain (late rule).

With real orders (early rule): fill-or-kill at the asking price, at most `CRYPTO_PER_ROUND`
(1) new bet a minute, `CRYPTO_DAILY_MAX` (6) a day, `CRYPTO_MAX_OPEN` (3)
unsettled, stop for the day at `CRYPTO_LOSS_STOP` ($3) of settled losses, one
bet per window, never above your balance (the late rule has its own limits,
above, and its own count of bets and losses); a file named `STOP` in
`~/weather_no_data/` blocks all new orders (the weather bot's too). Fills go to
`crypto_orders.jsonl` with the cash that really left your balance, and `report`
lists them. **Winners are not paid out by themselves:** claim them on
polymarket.com (Portfolio, Claim); until then the cash stays locked, so $23
funds only a handful of 5-share bets between claims. Both bots use the same
balance.

### Fast looks (optional, separate process): `crypto_fast.py`

Same late rule, same limits, same 5 shares, but it looks every 5 seconds (75, 70, 65, 55, 50, 40, 35, 25, 20, 15 s before the end).
The main bot's looks (60, 45, 30) stay with `crypto.py`, so together there are about 13 looks per window.
`crypto.py` is not changed. Start and stop it on its own: `bash start_fast.sh` / `bash start_fast.sh stop` / `status` / `logs`.
It shares the ledger, so "already bought in this window", the daily limit, the loss stop and the open-bet limit count both bots.
Its own results: `python crypto_fast.py report` (counts only bets made after this version was installed).
Set `CRYPTO_FAST_AT=...` to change its looks. Not tested live: more looks should mean more fills, but nobody has measured it.

### Loss tracker: `python losses.py`

Lists every lost real late bet (coin, seconds left, price, sigma, our chance) and the win rate by look time, coin, price and sigma.
Run it after each loss, or once a day, to see where the losses come from.
