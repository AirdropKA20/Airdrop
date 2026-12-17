"""Fit the model for crypto.py (research tool: needs numpy; not meant for the phone).

    python crypto_fit.py download [days]   # Coinbase 1-minute candles of BTC, ETH, SOL, XRP, HYPE (default 150 days)
    python crypto_fit.py fit               # indicators -> walk-forward test -> crypto_model.json

What is fitted: for every decision point (5-minute windows: 0 and 1 minute after the start; 15-minute windows:
0-3 minutes after the start) a ridge logistic regression for "TWAP at the end >= TWAP at the start":

    logit P(up) = a + b * z + sum_j w_j * indicator_j

z is the distance of the price from the window's reference price in units of the expected move left
(a plain digital option: the part everybody knows). The indicators (cryptofeat.NAMES: EMA, VWAP, volume
delta, FVG, liquidity sweeps) only correct that baseline. All five coins share one model; every number
is in "1-minute sigma" units, so quiet and wild markets look alike.

Walk-forward check: train on days [0, 60) -> test [60, 90); train [0, 90) -> test [90, 120); train [0, 120)
-> test [120, 150). The model that is saved is trained on all days; the saved statistics are from the
walk-forward tests only (never from training data).
"""
from __future__ import annotations

import json
import math
import os
import sys
import time
import urllib.request
from datetime import datetime, timezone

import numpy as np

import cryptofeat as cf

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.expanduser(os.environ.get("CRYPTO_DATA", "~/crypto_data"))
COINS = ["btc", "eth", "sol", "xrp", "hype"]
GRID = [(5, 0), (5, 1), (15, 0), (15, 1), (15, 2), (15, 3)]
GROUPS = ["ema", "vwap", "flow", "fvg", "sweep"]
LAM = 100.0
FOLDS = [(0, 60, 60, 90), (0, 90, 90, 120), (0, 120, 120, 150)]
UA = {"User-Agent": "Mozilla/5.0"}


def group_names():
    g = {"ema": ["ema_fs", "c_e21", "e21_slope", "c_e55"],
         "vwap": ["c_vwapd", "vwapd_band", "c_vwap60", "vwap60_slope", "relvol"],
         "flow": ["imb3", "imb5", "imb15", "imb60", "timb5", "timb15", "div15"],
         "fvg": [n for n in cf.NAMES if n.startswith("fvg")],
         "sweep": [n for n in cf.NAMES if n.startswith("sw")]}
    return [n for k in GROUPS for n in g[k]]


# ----------------------------------------------------------------------------- data
def download(days=150):
    os.makedirs(DATA, exist_ok=True)
    iso = lambda s: datetime.fromtimestamp(s, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    now = int(time.time()) // 60 * 60
    for coin in COINS:
        rows, start = [], now - days * 86400
        for s in range(start, now, 300 * 60):
            url = (f"https://api.exchange.coinbase.com/products/{coin.upper()}-USD/candles?granularity=60"
                   f"&start={iso(s)}&end={iso(min(s + 299 * 60, now - 60))}")
            for k in range(6):
                try:
                    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=30) as r:
                        rows += json.load(r)
                    break
                except Exception:
                    time.sleep(1.5 * (k + 1))
            time.sleep(0.05)
        a = np.array(rows, dtype=np.float64)
        a = a[np.argsort(a[:, 0])]
        _, idx = np.unique(a[:, 0], return_index=True)
        a = a[idx]
        np.save(os.path.join(DATA, f"candles_{coin}.npy"), a)
        print(f"{coin}: {len(a)} candles saved")


def load(coin):
    a = np.load(os.path.join(DATA, f"candles_{coin}.npy"))
    t = a[:, 0].astype(np.int64)
    ok = np.concatenate([[True], np.diff(t) == 60])
    if not ok.all():            # fill the few missing minutes with the previous close (zero volume)
        full = np.arange(t[0], t[-1] + 60, 60)
        idx = np.searchsorted(t, full, side="right") - 1
        b = a[idx].copy()
        miss = t[idx] != full
        b[:, 0] = full
        b[miss, 1:5] = b[miss, 4:5]
        b[miss, 5] = 0.0
        a, t = b, full
    return dict(t=t, l=a[:, 1], h=a[:, 2], o=a[:, 3], c=a[:, 4], v=a[:, 5])


def features(coin):
    d = load(coin)
    n = len(d["t"])
    e = cf.Engine()
    F = np.full((n, len(cf.NAMES)), np.nan, dtype=np.float32)
    S = np.zeros(n)
    for i in range(n):
        e.add(int(d["t"][i]), d["o"][i], d["h"][i], d["l"][i], d["c"][i], d["v"][i])
        if e.n >= 300:
            f, s = e.features()
            F[i], S[i] = f, s
    d["tw"] = (d["o"] + d["h"] + d["l"] + d["c"]) / 4
    d["F"], d["S"] = F, S
    return d


def windows(d, T, off):
    """One row per window: z, indicators, outcome, day. Decision = end of the candle that starts `off` minutes into the window."""
    t, c, tw, S, F = d["t"], d["c"], d["tw"], d["S"], d["F"]
    k0 = np.where(t % (T * 60) == 0)[0]
    k0 = k0[(k0 >= 300) & (k0 + T <= len(t))]
    ref = tw[k0 - 1]                                  # the 60 s average just before the window opens
    y = (tw[k0 + T - 1] >= ref).astype(float)         # the 60 s average just before it closes
    i = k0 + off - 1
    tau = max(T - off - 2.0 / 3.0, 1.0 / 3.0)
    z = np.log(c[i] / ref) / (S[i] * math.sqrt(tau))
    return z, F[i].astype(float), y, (t[k0] - t[0]) // 86400


# ----------------------------------------------------------------------------- logistic regression
def fit_logit(X, y, lam, iters=30):
    k = X.shape[1]
    b, L = np.zeros(k), np.diag(lam)
    for _ in range(iters):
        p = 1 / (1 + np.exp(-np.clip(X @ b, -30, 30)))
        g = X.T @ (y - p) - L @ b
        H = (X * (p * (1 - p))[:, None]).T @ X + L + 1e-9 * np.eye(k)
        step = np.linalg.solve(H, g)
        b = b + step
        if np.abs(step).max() < 1e-8:
            break
    return b


def sigmoid(x):
    return 1 / (1 + np.exp(-np.clip(x, -30, 30)))


def logloss(p, y):
    p = np.clip(p, 1e-6, 1 - 1e-6)
    return float(-np.mean(y * np.log(p) + (1 - y) * np.log(1 - p)))


def design(z, X, idx, mu=None, sd=None):
    Xi = X[:, idx]
    if mu is None:
        mu, sd = Xi.mean(axis=0), Xi.std(axis=0) + 1e-9
    return np.column_stack([np.ones(len(z)), z, np.clip((Xi - mu) / sd, -5, 5)]), mu, sd


def fit(args):
    idx = [cf.IDX[n] for n in group_names()]
    data = {}
    for coin in COINS:
        t0 = time.time()
        data[coin] = features(coin)
        print(f"features {coin}: {time.time() - t0:.0f}s", flush=True)
    model = {"made": datetime.now(timezone.utc).strftime("%Y-%m-%d"), "lam": LAM, "features": group_names(), "coins": COINS,
             "days": int((data["btc"]["t"][-1] - data["btc"]["t"][0]) // 86400), "grid": {}}
    lam_vec = lambda k: np.r_[0.0, 0.0, np.full(k, LAM)]
    for T, off in GRID:
        parts = [windows(data[c], T, off) for c in COINS]
        z = np.concatenate([p[0] for p in parts]); X = np.concatenate([p[1] for p in parts])
        y = np.concatenate([p[2] for p in parts]); day = np.concatenate([p[3] for p in parts])
        gains, cs, qs_all, ps_all, ys_all = [], [], [], [], []
        for a, b, c_, d_ in FOLDS:
            tr, te = (day >= a) & (day < b), (day >= c_) & (day < d_)
            X0, _, _ = design(z[tr], X[tr], [])
            b0 = fit_logit(X0, y[tr], np.zeros(2))
            Xtr, mu, sd = design(z[tr], X[tr], idx)
            bb = fit_logit(Xtr, y[tr], lam_vec(len(idx)))
            q = sigmoid(design(z[te], X[te], [])[0] @ b0)
            p = sigmoid(design(z[te], X[te], idx, mu, sd)[0] @ bb)
            gains.append((logloss(q, y[te]) - logloss(p, y[te])) * 1e4)
            qs_all.append(q); ps_all.append(p); ys_all.append(y[te])
        q, p, yy = np.concatenate(qs_all), np.concatenate(ps_all), np.concatenate(ys_all)
        lg = lambda v: np.log(np.clip(v, 1e-6, 1 - 1e-6) / (1 - np.clip(v, 1e-6, 1 - 1e-6)))
        Xc = np.column_stack([np.ones(len(q)), lg(q), lg(p) - lg(q)])
        bc = fit_logit(Xc, yy, np.zeros(3))
        X0, _, _ = design(z, X, [])
        b0 = fit_logit(X0, y, np.zeros(2))
        Xa, mu, sd = design(z, X, idx)
        ba = fit_logit(Xa, y, lam_vec(len(idx)))
        model["grid"][f"{T}:{off}"] = {"base": [float(v) for v in b0], "b": [float(v) for v in ba], "mu": [float(v) for v in mu], "sd": [float(v) for v in sd],
                                      "oos_gain_e4": [round(g, 1) for g in gains], "oos_adjust_slope": round(float(bc[2]), 2), "rows": int(len(y))}
        print(f"{T}m +{off}: rows {len(y)}  out-of-sample log-loss gain over the plain digital model (x1e-4): {', '.join(f'{g:+.1f}' for g in gains)}  | adjustment slope {bc[2]:.2f}", flush=True)
    path = os.path.join(HERE, "crypto_model.json")
    with open(path, "w") as f:
        json.dump(model, f, indent=1)
    print("saved", path)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "fit"
    if cmd == "download":
        download(int(sys.argv[2]) if len(sys.argv) > 2 else 150)
    elif cmd == "fit":
        fit(sys.argv[2:])
    else:
        print(__doc__)
