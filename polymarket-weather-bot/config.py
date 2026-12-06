"""Settings: defaults below, overridden by polymarket-weather-bot/.env or the environment.

Every threshold is a hypothesis; the paper wallet and the shadow books measure them.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field, fields
from pathlib import Path

HOME = Path(__file__).resolve().parent
DATA = HOME / "data"
LOGS = HOME / "logs"


def _load_env_file():
    f = HOME / ".env"
    if not f.exists():
        return
    for line in f.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


@dataclass
class Config:
    MODE: str = "paper"                 # paper | live
    PAPER_BALANCE: float = 40.0

    # risk (Polymarket minimum order is 5 shares, i.e. ~$2.30-2.80 at 46-56c)
    POSITION_USD: float = 3.0           # max cost per position
    MAX_POSITIONS: int = 3
    MAX_EXPOSURE_USD: float = 9.0
    DAILY_LOSS_LIMIT: float = 4.0       # no new entries after this realised loss (UTC day)
    MAX_TRADES_PER_DAY: int = 3

    # strategy (defaults = the setup validated on 3,064 settled events)
    ENTRY_EDGE: float = 0.30            # minimum net edge for a real (paper/live) entry
    WATCH_EDGE: float = 0.05
    CONSIDER_EDGE: float = 0.08
    STRONG_EDGE: float = 0.12
    SHADOW_EDGES: str = "0.08,0.12,0.20,0.30"   # hypothetical $3 books to test each threshold
    SIDES: str = "no"                   # no | yes | both
    PRICE_MIN: float = 0.46             # executable ask band
    PRICE_MAX: float = 0.56
    MIN_LEAD_H: float = 24.0            # hours until the target local day ends
    MAX_LEAD_H: float = 80.0
    MAX_SPREAD: float = 0.03
    MIN_PRICE_MOVES_6H: int = 3         # reject stale / placeholder quotes
    UNCERTAINTY_MARGIN: float = 0.02    # deducted from edge on top of fees
    TAKE_PROFIT_PCT: float = 0.40       # sell when position is up 40% (=$2 on $5 in the backtest)

    # forecasts
    SIGMA_A: float = 0.6                # sigma = A * NBM spread + B (fitted Feb-Jul 2026)
    SIGMA_B: float = 1.2
    BIAS_DAYS: int = 30                 # walk-forward station bias window (0 = off)
    REQUIRE_MODEL_AGREEMENT: bool = True
    DISAGREE_F: float = 3.0             # skip if NBM and ECMWF/GFS/ICON mean differ by more

    # loop
    SCAN_MINUTES: int = 10
    DAILY_SUMMARY_HOUR: int = 21        # phone local time

    # telegram
    TELEGRAM_BOT_TOKEN: str = ""
    TELEGRAM_CHAT_ID: str = ""

    # live (only after paper validation)
    LIVE_MIN_PAPER_TRADES: int = 30
    LIVE_OVERRIDE: str = ""             # set to I_ACCEPT_THE_RISK to skip the paper gate
    PM_PRIVATE_KEY: str = field(default="", repr=False)
    PM_FUNDER: str = ""
    PM_SIGNATURE_TYPE: int = 1

    @property
    def shadow_edges(self) -> list[float]:
        return [float(x) for x in self.SHADOW_EDGES.split(",") if x.strip()]

    @property
    def sides(self) -> tuple[str, ...]:
        return ("yes", "no") if self.SIDES == "both" else (self.SIDES,)


def load() -> Config:
    _load_env_file()
    cfg = Config()
    for f in fields(Config):
        v = os.environ.get(f.name)
        if v is None or v == "":
            continue
        t = type(getattr(cfg, f.name))
        if t is bool:
            setattr(cfg, f.name, v.lower() in ("1", "true", "yes", "on"))
        else:
            setattr(cfg, f.name, t(v))
    DATA.mkdir(exist_ok=True)
    LOGS.mkdir(exist_ok=True)
    return cfg
