"""Backtest + Monte Carlo for the Polymarket daily-high weather strategy.

Rules under test (user constraints):
  * $5 per trade, entry price (incl. slippage) between 46c and 56c, YES or NO side
  * exit when profit reaches $2 / $2.50 / $3 (take-profit), optional stop-loss,
    otherwise hold to resolution
  * signals: NBM forecast (TXN, XND) + walk-forward station bias -> model
    probability per bucket; edge = model prob - cost; lead time; forecast
    spread; 3h price momentum; whether the bucket is the model's top pick

Pipeline:
  1. calibrate sigma = a*XND + b on the TRAIN window only (log-loss)
  2. build every entry opportunity (event, 30-min tick, bucket, side) in the band
  3. evaluate a grid of setups; choose on TRAIN, report on TEST (out of sample)
  4. Monte Carlo: bootstrap the per-trade results of every setup into
     thousands of synthetic seasons (crores of simulated paths in total)

    python -m scripts.pm_weather.simulate [--slip 0.01] [--split 2026-08-01]
"""
from __future__ import annotations

import argparse
import itertools
import json
import math
import time
from bisect import bisect_right
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from .common import CITIES, DATA, taker_fee
from .model import bias_from_residuals, bucket_prob, sigma_for

STAKE = 5.0
BAND = (0.46, 0.56)
TICK = 1800
NBM_DELAY = 5400  # bulletin assumed usable 90 min after cycle time
TPS = (2.0, 2.5, 3.0, None)   # take-profit in $ (None = hold to resolution)
SLS = (None, 2.0, 3.0)        # stop-loss in $
RNG = np.random.default_rng(7)


# ---------------------------------------------------------------- loading
def load_events():
    evs = []
    for city in CITIES:
        for p in sorted((DATA / "markets" / city).glob("*.json")):
            e = json.loads(p.read_text())
            bs = [b for b in e["buckets"] if len(b["hist"]) >= 5]
            if len(bs) < 3 or sum(b["won"] for b in e["buckets"]) != 1:
                continue
            win = next(b for b in e["buckets"] if b["won"])
            e["win_iv"] = (win["lo"], win["hi"])
            e["closed_win"] = win["lo"] is not None and win["hi"] is not None
            e["actual"] = (win["lo"] + win["hi"]) / 2 if win["lo"] is not None and win["hi"] is not None \
                else (win["hi"] if win["lo"] is None else win["lo"])
            e["buckets"] = bs
            e["day"] = date.fromisoformat(e["date"])
            tz = ZoneInfo(CITIES[city][1])
            e["day_end"] = int(datetime(e["day"].year, e["day"].month, e["day"].day, tzinfo=tz).timestamp()) + 86400
            evs.append(e)
    return evs


def load_nbm():
    """station -> date -> sorted [(avail_ts, txn, xnd)]."""
    out: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(list))
    for p in sorted((DATA / "nbm").glob("*.json")):
        init = datetime.strptime(p.stem, "%Y%m%d%H").replace(tzinfo=timezone.utc)
        avail = int(init.timestamp()) + NBM_DELAY
        for st, rows in json.loads(p.read_text()).items():
            for d, txn, xnd, _ in rows:
                out[st][d].append((avail, txn, xnd))
    for st in out:
        for d in out[st]:
            out[st][d].sort()
    return out


def forecast_at(nbm, station, day: str, ts: int):
    rows = nbm.get(station, {}).get(day)
    if not rows:
        return None
    i = bisect_right([r[0] for r in rows], ts) - 1
    return rows[i] if i >= 0 else None


class Bias:
    """Walk-forward station bias from settled days only."""

    def __init__(self, evs, nbm):
        self.res = defaultdict(list)  # station -> [(settled_ts, day, residual)]
        for e in evs:
            st = CITIES[e["city"]][0]
            f = forecast_at(nbm, st, e["date"], e["day_end"] - 86400)  # last run before local midnight
            if f and e["closed_win"]:  # open-ended winners give censored residuals
                self.res[st].append((e["day_end"] + 12 * 3600, e["day"], max(-10.0, min(10.0, e["actual"] - f[1]))))
        for st in self.res:
            self.res[st].sort()

    def at(self, station, ts, day, window=30):
        r = [x[2] for x in self.res.get(station, []) if x[0] <= ts and (day - x[1]).days <= window]
        return bias_from_residuals(r)


# ---------------------------------------------------------------- calibration
def calibrate(evs, nbm, bias, split):
    """Fit sigma = a*XND + b by maximising P(winning bucket) on the train window."""
    rows = []
    for e in evs:
        if e["day"] >= split:
            continue
        st = CITIES[e["city"]][0]
        for lead_h in (6, 18, 30):
            ts = e["day_end"] - lead_h * 3600
            f = forecast_at(nbm, st, e["date"], ts)
            if f:
                lo, hi = e["win_iv"]
                rows.append((-1e9 if lo is None else lo - 0.5, 1e9 if hi is None else hi + 0.5,
                             f[1] + bias.at(st, ts, e["day"]), f[2], e["actual"]))
    r = np.array(rows)
    from scipy.special import ndtr
    best = None
    for a in np.arange(0.0, 2.01, 0.1):
        for b in np.arange(0.5, 5.01, 0.1):
            s = np.maximum(0.8, a * r[:, 3] + b)
            p = ndtr((r[:, 1] - r[:, 2]) / s) - ndtr((r[:, 0] - r[:, 2]) / s)
            ll = -np.mean(np.log(np.maximum(p, 1e-4)))
            if best is None or ll < best[0]:
                best = (ll, round(float(a), 2), round(float(b), 2))
    mae = float(np.mean(np.abs(r[:, 4] - r[:, 2])))
    print(f"  calibration log-loss {best[0]:.3f}", flush=True)
    return best[1], best[2], mae, len(r)


# ---------------------------------------------------------------- opportunities
def series(b):
    h = np.array(b["hist"], dtype=float)
    return h[:, 0], h[:, 1]


def price_at(t_arr, p_arr, ts, max_age=4 * 3600):
    i = np.searchsorted(t_arr, ts, side="right") - 1
    if i < 0 or ts - t_arr[i] > max_age:
        return None
    return p_arr[i]


MIN_MOVES_6H = 3   # liquidity filter: price must have changed >= 3 times in the last 6h
MIN_AGE_H = 2      # ...and the bucket must have been listed for >= 2h


def active(t_arr, p_arr, ts):
    """Reject stale / placeholder quotes (an empty new book shows a 50c midpoint)."""
    if ts - t_arr[0] < MIN_AGE_H * 3600:
        return False
    w = p_arr[(t_arr > ts - 6 * 3600) & (t_arr <= ts)]
    return len(w) > 1 and int(np.count_nonzero(np.diff(w))) >= MIN_MOVES_6H


def exit_pnls(q_after, won_side, cost, shares, slip):
    """P&L for every (TP, SL) rule given the side's price path after entry."""
    fee_in = taker_fee(shares, cost)
    sell = q_after - slip
    val = sell * shares - STAKE - fee_in - np.array([taker_fee(shares, min(max(x, 0.001), 0.999)) for x in sell]) \
        if len(sell) else np.array([])
    settle = (shares if won_side else 0.0) - STAKE - fee_in
    out = {}
    for tp, sl in itertools.product(TPS, SLS):
        hit_tp = np.argmax(val >= tp) if tp is not None and len(val) and (val >= tp).any() else None
        hit_sl = np.argmax(val <= -sl) if sl is not None and len(val) and (val <= -sl).any() else None
        if hit_tp is not None and (hit_sl is None or hit_tp <= hit_sl):
            pnl = float(val[hit_tp])
        elif hit_sl is not None:
            pnl = float(val[hit_sl])
        else:
            pnl = settle
        out[f"pnl_{tp}_{sl}"] = pnl
    return out


def opportunities(evs, nbm, bias, a, b, slip):
    rows = []
    for ei, e in enumerate(evs):
        st = CITIES[e["city"]][0]
        ser = [series(bk) for bk in e["buckets"]]
        t0 = max(int(min(s[0][0] for s in ser)), e["day_end"] - 3 * 86400)
        t0 = t0 - t0 % TICK + TICK
        for ts in range(t0, e["day_end"], TICK):
            f = forecast_at(nbm, st, e["date"], ts)
            if not f:
                continue
            bnow = bias.at(st, ts, e["day"])
            mu = f[1] + bnow
            sig = sigma_for(f[2], a, b)
            probs = [bucket_prob(bk["lo"], bk["hi"], mu, sig) for bk in e["buckets"]]
            fp = forecast_at(nbm, st, e["date"], f[0] - 1)  # previous NBM run
            probs_prev = probs if not fp else \
                [bucket_prob(bk["lo"], bk["hi"], fp[1] + bnow, sigma_for(fp[2], a, b)) for bk in e["buckets"]]
            fresh_min = (ts - f[0]) / 60
            top = int(np.argmax(probs))
            for bi, bk in enumerate(e["buckets"]):
                t_arr, p_arr = ser[bi]
                p = price_at(t_arr, p_arr, ts)
                if p is None:
                    continue
                p3 = price_at(t_arr, p_arr, ts - 3 * 3600, max_age=10 ** 9)
                if not active(t_arr, p_arr, ts):
                    continue
                for side in ("yes", "no"):
                    q = p if side == "yes" else 1 - p
                    cost = q + slip
                    if not (BAND[0] <= cost <= BAND[1]):
                        continue
                    pm = probs[bi] if side == "yes" else 1 - probs[bi]
                    dp = (probs[bi] - probs_prev[bi]) * (1 if side == "yes" else -1)
                    shares = STAKE / cost
                    edge = pm - cost - taker_fee(shares, cost) / shares
                    after = t_arr > ts
                    q_after = p_arr[after] if side == "yes" else 1 - p_arr[after]
                    won_side = bk["won"] if side == "yes" else not bk["won"]
                    q3 = None if p3 is None else (p3 if side == "yes" else 1 - p3)
                    rows.append({
                        "ev": ei, "city": e["city"], "day": e["day"], "ts": ts, "bucket": bi, "side": side,
                        "cost": cost, "pmodel": pm, "edge": edge, "lead_h": (e["day_end"] - ts) / 3600,
                        "xnd": f[2], "mom3h": 0.0 if q3 is None else q - q3, "is_top": bi == top,
                        "dp": dp, "fresh_min": fresh_min,
                        "won": won_side, **exit_pnls(q_after, won_side, cost, shares, slip),
                    })
    return pd.DataFrame(rows)


# ---------------------------------------------------------------- grid
GRID = {
    "side": ("yes", "no", "both"),
    "min_edge": (0.0, 0.05, 0.10, 0.15, 0.20, 0.25, 0.30, 0.35),
    "lead": ("0-12h", "12-24h", "24-48h", "0-24h", "12h+", "24h+", "any"),
    "max_xnd": (2, 3, 99),
    "momentum": ("any", "with"),
    "top_only": (False, True),
    "revision": ("any", "with"),
    "tp": TPS,
    "sl": SLS,
}
LEADS = {"0-12h": (0, 12), "12-24h": (12, 24), "24-48h": (24, 48), "0-24h": (0, 24),
         "12h+": (12, 99), "24h+": (24, 99), "any": (0, 99)}


def pick_trades(df, cfg):
    m = df["edge"] >= cfg["min_edge"]
    if cfg["side"] != "both":
        m &= df["side"] == cfg["side"]
    lo, hi = LEADS[cfg["lead"]]
    m &= (df["lead_h"] >= lo) & (df["lead_h"] < hi)
    m &= df["xnd"] <= cfg["max_xnd"]
    if cfg["momentum"] == "with":
        m &= df["mom3h"] >= 0
    if cfg["revision"] == "with":
        m &= df["dp"] >= 0.03
    if cfg["top_only"]:
        m &= df["is_top"] if cfg["side"] == "yes" else (df["is_top"] | (df["side"] == "no"))
    sub = df[m]
    # one trade per event: the first tick that qualifies (best edge on ties)
    return sub.drop_duplicates("ev", keep="first")


def stats(pnl: np.ndarray, days: int):
    n = len(pnl)
    if n == 0:
        return dict(n=0)
    w = pnl > 0
    eq = np.cumsum(pnl)
    dd = float(np.max(np.maximum.accumulate(np.concatenate([[0], eq])) - np.concatenate([[0], eq])))
    return dict(n=n, win=float(w.mean()), pnl=float(pnl.sum()), avg=float(pnl.mean()),
                avg_win=float(pnl[w].mean()) if w.any() else 0.0,
                avg_loss=float(pnl[~w].mean()) if (~w).any() else 0.0,
                roi=float(pnl.sum() / (STAKE * n)), max_dd=dd, per_day=n / max(days, 1),
                tstat=float(pnl.mean() / (pnl.std(ddof=1) / math.sqrt(n))) if n > 2 and pnl.std() > 0 else 0.0)


def run_grid(df, split):
    df = df.sort_values(["ev", "ts", "edge"], ascending=[True, True, False]).reset_index(drop=True)
    train, test = df[df["day"] < split], df[df["day"] >= split]
    d_train = max(1, (split - df["day"].min()).days)
    d_test = max(1, (df["day"].max() - split).days + 1)
    keys = list(GRID)
    out = []
    entry_keys = [k for k in keys if k not in ("tp", "sl")]
    for combo in itertools.product(*(GRID[k] for k in entry_keys)):
        cfg = dict(zip(entry_keys, combo))
        if cfg["top_only"] and cfg["side"] == "no":
            continue
        tr, te = pick_trades(train, cfg), pick_trades(test, cfg)
        for tp, sl in itertools.product(TPS, SLS):
            col = f"pnl_{tp}_{sl}"
            s_tr, s_te = stats(tr[col].to_numpy(), d_train), stats(te[col].to_numpy(), d_test)
            out.append({**cfg, "tp": tp, "sl": sl,
                        **{f"tr_{k}": v for k, v in s_tr.items()}, **{f"te_{k}": v for k, v in s_te.items()}})
    return pd.DataFrame(out)


# ---------------------------------------------------------------- monte carlo
def monte_carlo(pnl: np.ndarray, n_trades: int, n_paths: int, bankroll: float = 100.0, chunk: int = 20000):
    """Bootstrap seasons of n_trades. Returns distribution summary."""
    finals, dds, ruin = [], [], 0
    for s in range(0, n_paths, chunk):
        k = min(chunk, n_paths - s)
        draws = pnl[RNG.integers(0, len(pnl), size=(k, n_trades))]
        eq = np.cumsum(draws, axis=1)
        finals.append(eq[:, -1])
        peak = np.maximum.accumulate(np.concatenate([np.zeros((k, 1)), eq], axis=1), axis=1)[:, 1:]
        dds.append((peak - eq).max(axis=1))
        ruin += int(((bankroll + eq) < STAKE).any(axis=1).sum())
    f, d = np.concatenate(finals), np.concatenate(dds)
    return dict(paths=n_paths, trades=n_trades, mean=float(f.mean()), p5=float(np.percentile(f, 5)),
                p50=float(np.percentile(f, 50)), p95=float(np.percentile(f, 95)), prob_profit=float((f > 0).mean()),
                dd_p50=float(np.median(d)), dd_p95=float(np.percentile(d, 95)), ruin=ruin / n_paths)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--slip", type=float, default=0.01)
    ap.add_argument("--split", default="2026-08-01")
    ap.add_argument("--min-train-trades", type=int, default=60)
    ap.add_argument("--mc-paths", type=int, default=10000, help="paths per setup in the grid-wide MC")
    ap.add_argument("--mc-top-paths", type=int, default=1_000_000, help="paths per finalist")
    a = ap.parse_args()
    split = date.fromisoformat(a.split)
    out_dir = DATA / "results"
    out_dir.mkdir(parents=True, exist_ok=True)

    t = time.time()
    evs, nbm = load_events(), load_nbm()
    bias = Bias(evs, nbm)
    sa, sb, mae, n_cal = calibrate(evs, nbm, bias, split)
    print(f"events {len(evs)}  NBM stations {len(nbm)}  calibration on {n_cal} train forecasts: "
          f"MAE {mae:.2f}F  sigma = {sa}*XND + {sb}   ({time.time() - t:.0f}s)", flush=True)

    opp_path = out_dir / f"opps_slip{a.slip}.pkl"
    df = opportunities(evs, nbm, bias, sa, sb, a.slip)
    df.to_pickle(opp_path)
    print(f"opportunities in band: {len(df)} rows over {df['ev'].nunique()} events ({time.time() - t:.0f}s)", flush=True)

    g = run_grid(df, split)
    g.to_csv(out_dir / f"grid_slip{a.slip}.csv", index=False)
    print(f"grid setups: {len(g)} ({time.time() - t:.0f}s)", flush=True)

    # Monte Carlo over every setup with enough trades (train results only -> no peeking)
    df_s = df.sort_values(["ev", "ts", "edge"], ascending=[True, True, False]).reset_index(drop=True)
    train = df_s[df_s["day"] < split]
    elig = g[g["tr_n"] >= a.min_train_trades].copy()
    total_paths = 0
    mc_rows = []
    entry_keys = [k for k in GRID if k not in ("tp", "sl")]
    for _, r in elig.iterrows():
        cfg = {k: r[k] for k in entry_keys}
        tr = pick_trades(train, cfg)
        pnl = tr[f"pnl_{r['tp'] if pd.notna(r['tp']) else None}_{r['sl'] if pd.notna(r['sl']) else None}"].to_numpy()
        mc = monte_carlo(pnl, 300, a.mc_paths)
        total_paths += a.mc_paths
        mc_rows.append({**{k: r[k] for k in GRID}, **{f"mc_{k}": v for k, v in mc.items()}})
    mcdf = pd.DataFrame(mc_rows)
    g2 = elig.merge(mcdf, on=list(GRID), how="left")
    # rank on TRAIN only: significance of the mean P&L (t-stat), then MC median
    g2 = g2.sort_values(["tr_tstat", "mc_p50"], ascending=False)
    g2.to_csv(out_dir / f"ranked_slip{a.slip}.csv", index=False)
    print(f"grid-wide Monte Carlo: {len(elig)} setups x {a.mc_paths} seasons x 300 trades = "
          f"{total_paths:,} paths ({time.time() - t:.0f}s)", flush=True)

    finalists = g2.head(10)
    fin = []
    for _, r in finalists.iterrows():
        cfg = {k: r[k] for k in entry_keys}
        col = f"pnl_{r['tp'] if pd.notna(r['tp']) else None}_{r['sl'] if pd.notna(r['sl']) else None}"
        te = pick_trades(df_s[df_s["day"] >= split], cfg)[col].to_numpy()
        mc_te = monte_carlo(te, 300, a.mc_top_paths) if len(te) >= 20 else {}
        total_paths += a.mc_top_paths if mc_te else 0
        fin.append({**{k: r[k] for k in GRID}, **{c: r[c] for c in r.index if c.startswith(("tr_", "te_"))},
                    **{f"mc_test_{k}": v for k, v in mc_te.items()}})
    pd.DataFrame(fin).to_csv(out_dir / f"finalists_slip{a.slip}.csv", index=False)
    print(f"TOTAL simulated paths: {total_paths:,}  ({time.time() - t:.0f}s)")


if __name__ == "__main__":
    main()
