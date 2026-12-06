"""Probability model: NBM daytime max (TXN) + spread (XND) -> P(official high in bucket).

high ~ Normal(mu = TXN + city_bias, sigma = a * XND + b), integer-rounded,
bias = mean (actual - TXN) over the station's recent settled days (walk-forward).
"""
from __future__ import annotations

import math

# Fitted by simulate.py on the training window (Feb-Jul 2026): sigma = 0.6*XND + 1.2
SIGMA_A = 0.6
SIGMA_B = 1.2
BIAS_WINDOW_DAYS = 30
BIAS_SHRINK = 10.0  # bias = sum(res) / (n + BIAS_SHRINK): shrink toward 0 with few samples


def _cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bucket_prob(lo: int | None, hi: int | None, mu: float, sigma: float) -> float:
    upper = 1.0 if hi is None else _cdf((hi + 0.5 - mu) / sigma)
    lower = 0.0 if lo is None else _cdf((lo - 0.5 - mu) / sigma)
    return max(0.0, upper - lower)


def sigma_for(xnd: float, a: float = SIGMA_A, b: float = SIGMA_B) -> float:
    return max(0.8, a * xnd + b)


def bias_from_residuals(res: list[float], shrink: float = BIAS_SHRINK) -> float:
    return sum(res) / (len(res) + shrink) if res else 0.0
