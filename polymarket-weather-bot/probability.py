"""Probability and edge engine.

high ~ Normal(NBM TXN + station bias, sigma = A * XND + B), rounded to whole degrees,
optionally truncated below by today's observed high. Edge uses the executable ask:

    edge = P(side) - ask - fee per share - UNCERTAINTY_MARGIN
"""
from __future__ import annotations

import math

FEE_RATE = 0.01  # Polymarket taker fee on these markets: shares * rate * p * (1 - p)


def taker_fee(shares: float, price: float) -> float:
    return shares * FEE_RATE * price * (1 - price)


def _cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bucket_prob(lo, hi, mu: float, sigma: float, floor: float | None = None) -> float:
    """P(rounded high in [lo, hi]); with floor = observed high so far, condition on high >= floor."""
    def cdf_edge(x):  # P(X < x)
        return _cdf((x - mu) / sigma)
    up = 1.0 if hi is None else cdf_edge(hi + 0.5)
    dn = 0.0 if lo is None else cdf_edge(lo - 0.5)
    if floor is None:
        return max(0.0, up - dn)
    fl = math.floor(floor + 0.5)
    f = cdf_edge(fl - 0.5)  # P(rounded high < observed so far) -> impossible now
    if f >= 0.999:  # forecast far below what was already observed: high ~ observed value
        return 1.0 if (lo is None or fl >= lo) and (hi is None or fl <= hi) else 0.0
    return max(0.0, up - max(dn, f)) / (1 - f)


def sigma_for(xnd: float, a: float, b: float) -> float:
    return max(0.8, a * xnd + b)


def edge(p_side: float, ask: float, margin: float) -> float:
    return p_side - ask - FEE_RATE * ask * (1 - ask) - margin


def tier(e: float, cfg) -> str:
    if e < cfg.WATCH_EDGE:
        return "skip"
    if e < cfg.CONSIDER_EDGE:
        return "watch"
    if e < cfg.STRONG_EDGE:
        return "consider"
    return "strong"
