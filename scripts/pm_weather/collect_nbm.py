"""Archive NBM (National Blend of Models) station guidance from AWS open data.

The NBE text bulletin (cycles 01/07/13/19 UTC) gives, per station, the daytime
max temperature (TXN) and its spread (XND, ~1 standard deviation in F) for
the next ~8 days. NBM is a calibrated blend of ~30 models (GFS, ECMWF, NAM,
HRRR, CMC, ensembles...), i.e. the best free, bias-corrected point forecast.

    python -m scripts.pm_weather.collect_nbm --start 2026-01-30 --end 2026-12-04

Writes data/pm_weather/nbm/<YYYYMMDD><CC>.json = {station: [[date, txn, xnd, fhr], ...]}
"""
from __future__ import annotations

import argparse
import json
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

from .common import CITIES, DATA, NBM_S3

CYCLES = (1, 7, 13, 19)


def parse_nbe(lines, stations: set[str], init: datetime) -> dict:
    out: dict[str, list] = {}
    cur, rows = None, {}

    def flush():
        if cur and {"FHR", "TXN", "XND"} <= rows.keys():
            fhr, txn, xnd = rows["FHR"], rows["TXN"], rows["XND"]
            res = []
            for i, h in enumerate(fhr):
                if i >= len(txn) or i >= len(xnd) or not h.isdigit():
                    continue
                valid = init + timedelta(hours=int(h))
                if valid.hour != 0:  # 00Z column = daytime max of the previous local day
                    continue
                try:
                    res.append([(valid - timedelta(days=1)).date().isoformat(), int(txn[i]), int(xnd[i]), int(h)])
                except ValueError:
                    pass
            out[cur] = res

    for raw in lines:
        line = raw.rstrip("\n")
        if "NBE GUIDANCE" in line:
            flush()
            sid = line.split()[0]
            cur, rows = (sid if sid in stations else None), {}
            continue
        if cur is None:
            continue
        tok = line.replace("|", " ").split()
        if tok and tok[0] in ("FHR", "TXN", "XND"):
            rows[tok[0]] = tok[1:]
    flush()
    return out


def fetch(init: datetime) -> str:
    out = DATA / "nbm" / f"{init:%Y%m%d%H}.json"
    if out.exists():
        return "cached"
    url = f"{NBM_S3}/blend.{init:%Y%m%d}/{init:%H}/text/blend_nbetx.t{init:%H}z"
    stations = {s for s, _ in CITIES.values()}
    for _ in range(4):
        try:
            with urllib.request.urlopen(url, timeout=120) as r:
                lines = (b.decode("ascii", "replace") for b in r)
                res = parse_nbe(lines, stations, init)
            break
        except urllib.error.HTTPError as e:
            if e.code in (403, 404):
                return "missing"
        except Exception:
            continue
    else:
        return "error"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(res))
    return "ok"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2026-01-30")
    ap.add_argument("--end", default=date.today().isoformat())
    ap.add_argument("--workers", type=int, default=8)
    a = ap.parse_args()
    s, e = date.fromisoformat(a.start), date.fromisoformat(a.end)
    inits = [datetime(d.year, d.month, d.day, c, tzinfo=timezone.utc)
             for d in (s + timedelta(days=i) for i in range((e - s).days + 1)) for c in CYCLES]
    stats: dict[str, int] = {}
    with ThreadPoolExecutor(a.workers) as ex:
        for n, r in enumerate(ex.map(fetch, inits)):
            stats[r] = stats.get(r, 0) + 1
            if n % 100 == 0:
                print(n, len(inits), stats, flush=True)
    print("done", stats)


if __name__ == "__main__":
    main()
