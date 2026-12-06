"""Summarise simulate.py output: top setups chosen on TRAIN, their out-of-sample results,
monthly breakdown, and slippage sensitivity.

    python -m scripts.pm_weather.report [--slip 0.01] [--split 2026-08-01] [--top 10]
"""
from __future__ import annotations

import argparse
from datetime import date

import pandas as pd

from .common import DATA
from .simulate import GRID, pick_trades

pd.set_option("display.width", 250)
pd.set_option("display.max_columns", 50)


def col(tp, sl):
    tp = None if pd.isna(tp) else float(tp)
    sl = None if pd.isna(sl) else float(sl)
    return f"pnl_{tp}_{sl}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--slip", type=float, default=0.01)
    ap.add_argument("--split", default="2026-08-01")
    ap.add_argument("--top", type=int, default=10)
    a = ap.parse_args()
    res = DATA / "results"
    split = date.fromisoformat(a.split)
    ranked = pd.read_csv(res / f"ranked_slip{a.slip}.csv")
    fin = pd.read_csv(res / f"finalists_slip{a.slip}.csv")
    df = pd.read_pickle(res / f"opps_slip{a.slip}.pkl").sort_values(
        ["ev", "ts", "edge"], ascending=[True, True, False]).reset_index(drop=True)

    show = ["side", "min_edge", "lead", "max_xnd", "momentum", "top_only", "revision", "tp", "sl",
            "tr_n", "tr_win", "tr_roi", "tr_tstat", "te_n", "te_win", "te_roi", "te_pnl", "te_tstat"]
    print("=== Top setups ranked on TRAIN (t-stat); te_* = out-of-sample ===")
    print(ranked[show].head(a.top).to_string(index=False))

    mc = [c for c in fin.columns if c.startswith("mc_test_")]
    print("\n=== Finalists: Monte Carlo of OUT-OF-SAMPLE trades (300-trade seasons, $100 bankroll) ===")
    print(fin[["side", "min_edge", "lead", "tp", "sl"] + mc].to_string(index=False))

    print("\n=== Best out-of-sample setups among those that were also profitable in train (n>=40 each) ===")
    both = ranked[(ranked.tr_n >= 40) & (ranked.te_n >= 40) & (ranked.tr_roi > 0) & (ranked.te_roi > 0)]
    both = both.assign(min_t=both[["tr_tstat", "te_tstat"]].min(axis=1)).sort_values("min_t", ascending=False)
    print(both[show + ["min_t"]].head(a.top).to_string(index=False))

    best = ranked.iloc[0]
    cfg = {k: best[k] for k in GRID if k not in ("tp", "sl")}
    tr = pick_trades(df, cfg)
    tr = tr.assign(pnl=tr[col(best["tp"], best["sl"])], month=pd.to_datetime(tr["day"]).dt.to_period("M"))
    print("\n=== Train-selected setup, month by month ===")
    print(tr.groupby("month")["pnl"].agg(trades="count", pnl="sum", win=lambda x: (x > 0).mean()).to_string())
    print(tr.groupby("city")["pnl"].agg(trades="count", pnl="sum", win=lambda x: (x > 0).mean()).to_string())


if __name__ == "__main__":
    main()
