"""Indicators for the crypto up/down bot (stdlib only, so it runs in Termux).

One `Engine` eats completed 1-minute candles one by one and, after each candle, gives a vector of
numbers: EMA trend, VWAP (day and rolling hour), order flow (volume delta), fair value gaps (FVG) and
liquidity sweeps on 1-, 5- and 15-minute bars. Every number is measured in "1-minute sigmas" (the
typical 1-minute price move right now), so a quiet night and a wild US open look the same to the model.

The same code is used by the research scripts and by the live bot, so what was tested is what trades.
Nothing here looks ahead: a value at candle i uses candles up to and including i.

Definitions (as traders use them):
  FVG (fair value gap)  three bars where bar 3's low is above bar 1's high (bullish gap) or bar 3's high is
                        below bar 1's low (bearish gap); the hole in between is "unfilled" until price trades
                        back through it. Unfilled gaps near the price act as support/resistance.
  liquidity sweep       price pokes through a swing high/low (where stop orders sit) and closes back inside
                        in the same bar: a sweep of lows that closes back up is bullish, a sweep of highs that
                        closes back down is bearish. Swing levels: pivots (2-3 bars each side), the previous
                        hour's high/low and the previous day's high/low.
  order flow            volume delta = buy volume - sell volume. Without tick data it is estimated from the
                        candle (close location in the high-low range x volume); the live bot can also use the
                        real trade tape, which has the same meaning.
  VWAP                  volume weighted average price: anchored at 00:00 UTC, and a rolling 60 minutes.
"""
from __future__ import annotations

import math
from collections import deque

NAMES = [
    # trend (EMA) and plain momentum
    "ema_fs", "c_e21", "e21_slope", "c_e55", "ret5", "ret15", "ret60",
    # VWAP and volume
    "c_vwapd", "vwapd_band", "c_vwap60", "vwap60_slope", "relvol",
    # order flow (delta imbalance over the last 3/5/15/60 minutes, tick rule version, price/flow divergence)
    "imb3", "imb5", "imb15", "imb60", "timb5", "timb15", "div15",
    # FVG per bar size: support proximity, resistance proximity, inside a gap now (+1 bullish gap, -1 bearish), recent gap momentum
    "fvg1_sup", "fvg1_res", "fvg1_in", "fvg1_net",
    "fvg5_sup", "fvg5_res", "fvg5_in", "fvg5_net",
    "fvg15_sup", "fvg15_res", "fvg15_in", "fvg15_net",
    # liquidity sweeps per bar size: recent bullish, recent bearish
    "sw1_bull", "sw1_bear", "sw5_bull", "sw5_bear", "sw15_bull", "sw15_bear",
]
IDX = {n: i for i, n in enumerate(NAMES)}


class TF:
    """m-minute bars built from 1-minute candles: fair value gaps, swing levels and sweeps."""

    def __init__(self, m, pivot_n=2, fvg_min=0.25, fvg_age=48, lvl_age=60):
        self.m, self.n, self.fvg_min, self.fvg_age, self.lvl_age = m, pivot_n, fvg_min, fvg_age, lvl_age
        self.cur = None
        self.bars = deque(maxlen=2 * pivot_n + 3)   # (o, h, l, c)
        self.k = 0
        self.fvgs = []            # [lo, hi, dir, born_k, size_in_sigma]
        self.levels = []          # [price, kind, born_k]  kind +1: highs (stops above), -1: lows (stops below)
        self.events = deque(maxlen=40)   # (end time, dir, strength) dir +1 bullish sweep, -1 bearish sweep

    def add(self, t, o, h, l, c, sig1_pct):
        """One finished 1-minute candle that started at epoch second t. sig1_pct: 1-minute sigma as a fraction of price."""
        if self.cur is None:
            self.cur = [o, h, l, c]
        else:
            cur = self.cur
            if h > cur[1]:
                cur[1] = h
            if l < cur[2]:
                cur[2] = l
            cur[3] = c
        if (t + 60) % (self.m * 60) != 0:
            return
        bar, self.cur = self.cur, None
        sig = max(sig1_pct * math.sqrt(self.m) * bar[3], 1e-12)   # price sigma of an m-minute bar
        self._bar(bar, t + 60, sig)

    def add_level(self, price, kind):
        self.levels.append([price, kind, self.k])

    def _bar(self, bar, tend, sig):
        o, h, l, c = bar
        self.k += 1
        k = self.k
        # 1) gaps: filled when price trades through them; too old gaps are dropped
        self.fvgs = [z for z in self.fvgs
                     if not (z[2] > 0 and l <= z[0]) and not (z[2] < 0 and h >= z[1]) and k - z[3] <= self.fvg_age]
        # 2) sweeps of levels that were known before this bar
        keep = []
        for lv in self.levels:
            p, kind, born = lv
            if k - born > self.lvl_age:
                continue
            if kind > 0 and h > p:
                if c < p:                                    # took the stops above and closed back under: bearish
                    self.events.append((tend, -1, min(3.0, (h - p) / sig + 0.5)))
                continue                                     # consumed (swept or broken)
            if kind < 0 and l < p:
                if c > p:
                    self.events.append((tend, +1, min(3.0, (p - l) / sig + 0.5)))
                continue
            keep.append(lv)
        self.levels = keep
        self.bars.append((o, h, l, c))
        bars = self.bars
        # 3) a new gap made by the last three bars
        if len(bars) >= 3:
            b2, b0 = bars[-3], bars[-1]
            if b0[2] > b2[1] and (b0[2] - b2[1]) >= self.fvg_min * sig:
                self.fvgs.append([b2[1], b0[2], 1, k, (b0[2] - b2[1]) / sig])
            elif b0[1] < b2[2] and (b2[2] - b0[1]) >= self.fvg_min * sig:
                self.fvgs.append([b0[1], b2[2], -1, k, (b2[2] - b0[1]) / sig])
        # 4) swing highs/lows confirmed by this bar (the bar n bars back, higher/lower than n bars on each side)
        n = self.n
        if len(bars) >= 2 * n + 1:
            lst = list(bars)[-(2 * n + 1):]
            mid, left, right = lst[n], lst[:n], lst[n + 1:]
            if all(mid[1] > x[1] for x in left) and all(mid[1] >= x[1] for x in right):
                self.levels.append([mid[1], 1, k])
            if all(mid[2] < x[2] for x in left) and all(mid[2] <= x[2] for x in right):
                self.levels.append([mid[2], -1, k])

    def feats(self, c, sunit, now):
        """sunit: 1-minute price sigma in dollars. Returns (sup, res, inside, net, sw_bull, sw_bear)."""
        scale = 3.0 * math.sqrt(self.m) * sunit
        sup = res = 0.0
        inside = 0
        net = 0.0
        k = self.k
        for lo, hi, d, born, size in self.fvgs:
            if d > 0:
                if c > hi:
                    sup = max(sup, math.exp(-(c - hi) / scale))
                elif c >= lo:
                    sup = 1.0
                    inside = 1
            else:
                if c < lo:
                    res = max(res, math.exp(-(lo - c) / scale))
                elif c <= hi:
                    res = 1.0
                    inside = -1
            if k - born <= 8:
                net += d * min(size, 3.0) * math.exp(-(k - born) / 3.0)
        tau = max(6.0, 4.0 * self.m) * 60.0
        bull = bear = 0.0
        for tend, d, s in self.events:
            a = now - tend
            if a < 0 or a > 4 * tau:
                continue
            w = s * math.exp(-a / tau)
            if d > 0:
                bull += w
            else:
                bear += w
        return sup, res, inside, net, bull, bear


class Engine:
    """Feed finished 1-minute candles with add(); read the numbers with features()."""

    def __init__(self):
        self.n = 0
        self.last = None            # last close
        self.var_s = self.var_l = None
        self.ema9 = self.ema21 = self.ema55 = None
        self.ema21_hist = deque(maxlen=6)
        self.vol_ema = None
        # VWAP: day anchored (00:00 UTC) and rolling 60 minutes
        self.day = None
        self.sum_pv = self.sum_v = self.sum_p2v = 0.0
        self.win = deque(maxlen=60)     # (tp, v, delta_clv, delta_tick)
        self.vwap60_hist = deque(maxlen=11)
        self.closes = deque(maxlen=61)
        self.tfs = {1: TF(1, pivot_n=3, fvg_min=0.3, fvg_age=60, lvl_age=90),
                    5: TF(5, pivot_n=2, fvg_min=0.25, fvg_age=48, lvl_age=60),
                    15: TF(15, pivot_n=2, fvg_min=0.25, fvg_age=32, lvl_age=40)}
        self.hour_hl = None          # (hour start, high, low) of the hour in progress
        self.day_hl = None
        self.t = 0
        self.tp = self.c = 0.0

    def sigma(self):
        if self.var_s is None:
            return 0.0005
        return math.sqrt(0.5 * self.var_s + 0.5 * self.var_l)   # fraction of price per minute

    def add(self, t, o, h, l, c, v, buy=None):
        """One finished candle (start time t, seconds). buy: real taker-buy volume of the minute, if known."""
        tp = (o + h + l + c) / 4.0
        if self.last is not None:
            r = math.log(c / self.last)
            if self.var_s is None:
                self.var_s = self.var_l = r * r
            else:
                self.var_s = 0.9772 * self.var_s + 0.0228 * r * r      # half-life 30 min
                self.var_l = 0.99712 * self.var_l + 0.00288 * r * r    # half-life 240 min
        d_clv = buy * 2 - v if buy is not None else (v * (2 * c - h - l) / (h - l) if h > l else 0.0)
        d_tick = 0.0 if self.last is None else v * (1.0 if c > self.last else -1.0 if c < self.last else 0.0)
        for name, a in (("ema9", 2 / 10), ("ema21", 2 / 22), ("ema55", 2 / 56)):
            x = getattr(self, name)
            setattr(self, name, c if x is None else x + a * (c - x))
        self.ema21_hist.append(self.ema21)
        self.vol_ema = v if self.vol_ema is None else self.vol_ema + (2 / 61) * (v - self.vol_ema)
        day = t // 86400
        if day != self.day:
            if self.day is not None and self.day_hl is not None:   # new day: yesterday's high/low become liquidity levels
                for m in (5, 15):
                    self.tfs[m].add_level(self.day_hl[0], 1)
                    self.tfs[m].add_level(self.day_hl[1], -1)
            self.day = day
            self.sum_pv = self.sum_v = self.sum_p2v = 0.0
            self.day_hl = [h, l]
        else:
            self.day_hl[0] = max(self.day_hl[0], h)
            self.day_hl[1] = min(self.day_hl[1], l)
        self.sum_pv += tp * v
        self.sum_v += v
        self.sum_p2v += tp * tp * v
        hr = t // 3600
        if self.hour_hl is None or hr != self.hour_hl[0]:
            if self.hour_hl is not None:                            # new hour: previous hour's high/low
                for m in (1, 5):
                    self.tfs[m].add_level(self.hour_hl[1], 1)
                    self.tfs[m].add_level(self.hour_hl[2], -1)
            self.hour_hl = [hr, h, l]
        else:
            self.hour_hl[1] = max(self.hour_hl[1], h)
            self.hour_hl[2] = min(self.hour_hl[2], l)
        self.win.append((tp, v, d_clv, d_tick))
        sv = sum(x[1] for x in self.win)
        self.vwap60_hist.append(sum(x[0] * x[1] for x in self.win) / sv if sv > 0 else tp)
        self.closes.append(c)
        sig1 = self.sigma()
        for tf in self.tfs.values():
            tf.add(t, o, h, l, c, sig1)
        self.last, self.n, self.t, self.tp, self.c = c, self.n + 1, t, tp, c

    def ready(self):
        return self.n >= 70

    def features(self):
        """The numbers (same order as NAMES) at the last candle. Needs ~70 candles of history."""
        c, now = self.c, self.t + 60
        sig1 = self.sigma()
        su = max(sig1 * c, 1e-12)            # 1-minute sigma in dollars
        f = [0.0] * len(NAMES)
        f[0] = (self.ema9 - self.ema21) / su
        f[1] = (c - self.ema21) / su
        f[2] = (self.ema21 - self.ema21_hist[0]) / su
        f[3] = (c - self.ema55) / su
        cl = self.closes
        for j, w in ((4, 5), (5, 15), (6, 60)):
            if len(cl) > w:
                f[j] = (c - cl[-1 - w]) / (su * math.sqrt(w))
        vw = self.sum_pv / self.sum_v if self.sum_v > 0 else c
        sd = math.sqrt(max(self.sum_p2v / self.sum_v - vw * vw, 0.0)) if self.sum_v > 0 else 0.0
        f[7] = (c - vw) / su
        f[8] = (c - vw) / sd if sd > 0 else 0.0
        v60 = self.vwap60_hist[-1]
        f[9] = (c - v60) / su
        if len(self.vwap60_hist) > 10:
            f[10] = (v60 - self.vwap60_hist[0]) / su
        w = list(self.win)
        v3 = sum(x[1] for x in w[-3:]) / max(len(w[-3:]), 1)
        f[11] = math.log((v3 + 1e-9) / (self.vol_ema + 1e-9)) if self.vol_ema else 0.0

        def imb(n, col):
            part = w[-n:]
            sv = sum(x[1] for x in part)
            return sum(x[col] for x in part) / sv if sv > 0 else 0.0
        f[12], f[13], f[14], f[15] = imb(3, 2), imb(5, 2), imb(15, 2), imb(60, 2)
        f[16], f[17] = imb(5, 3), imb(15, 3)
        f[18] = f[5] - 3.0 * f[14]                 # price rose more than the flow explains (or less): divergence
        j = 19
        for m in (1, 5, 15):
            sup, res, inside, net, bull, bear = self.tfs[m].feats(c, su, now)
            f[j], f[j + 1], f[j + 2], f[j + 3] = sup, res, inside, net
            f[31 + (j - 19) // 4 * 2], f[32 + (j - 19) // 4 * 2] = bull, bear
            j += 4
        return f, sig1


def twap(o, h, l, c):
    """Estimate of the 60-second average price of a minute from its candle."""
    return (o + h + l + c) / 4.0
