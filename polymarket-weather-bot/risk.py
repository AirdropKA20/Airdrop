"""Risk management: position size, exposure, daily limits, pause / kill switch."""
from __future__ import annotations

import math
from datetime import datetime, timezone

from config import DATA

STOP_FILE = DATA / "STOP"  # `touch data/STOP` blocks new entries


def utc_today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


class Risk:
    def __init__(self, cfg, state):
        self.cfg, self.state = cfg, state

    def exposure(self) -> float:
        return sum(p["cost"] for p in self.state["positions"].values())

    def today(self) -> tuple[int, float]:
        d = utc_today()
        opened = sum(1 for p in list(self.state["positions"].values()) + self.state["closed"]
                     if p.get("opened", "")[:10] == d)
        pnl = sum(p.get("pnl", 0.0) for p in self.state["closed"] if p.get("closed_at", "")[:10] == d)
        return opened, pnl

    def size(self, ask: float, min_size: float, ask_size: float):
        """(shares, cost) or (None, reason). Respects Polymarket's minimum order size."""
        shares = math.floor(self.cfg.POSITION_USD / ask * 100) / 100
        shares = max(shares, min_size)
        cost = shares * ask
        if cost > self.cfg.POSITION_USD + 1e-9:
            return None, f"minimum order {min_size:g} shares = ${cost:.2f} > max ${self.cfg.POSITION_USD:.2f}"
        if ask_size < shares:
            return None, f"only {ask_size:g} shares at the ask"
        return (shares, cost), ""

    def can_open(self, cost: float, balance: float | None) -> tuple[bool, str]:
        c = self.cfg
        if STOP_FILE.exists():
            return False, "kill switch (data/STOP)"
        if self.state.get("paused"):
            return False, "paused from Telegram"
        if len(self.state["positions"]) >= c.MAX_POSITIONS:
            return False, f"max {c.MAX_POSITIONS} positions"
        if self.exposure() + cost > c.MAX_EXPOSURE_USD + 1e-9:
            return False, f"exposure would exceed ${c.MAX_EXPOSURE_USD:.2f}"
        opened, pnl = self.today()
        if opened >= c.MAX_TRADES_PER_DAY:
            return False, f"max {c.MAX_TRADES_PER_DAY} trades today"
        if pnl <= -c.DAILY_LOSS_LIMIT:
            return False, f"daily loss limit ${c.DAILY_LOSS_LIMIT:.2f} reached"
        if balance is not None and balance < cost * 1.02:
            return False, f"balance ${balance:.2f} too low"
        return True, "ok"
