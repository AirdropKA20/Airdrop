"""Configuration settings for the BTC 5-min trading bot."""
import os
from pydantic_settings import BaseSettings
from typing import Optional


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    # Database (SQLite for Phase 1, PostgreSQL for production)
    DATABASE_URL: str = "sqlite:///./tradingbot.db"

    # API Keys (optional)
    POLYMARKET_API_KEY: Optional[str] = None

    # Kalshi API
    KALSHI_API_KEY_ID: Optional[str] = None
    KALSHI_PRIVATE_KEY_PATH: Optional[str] = None
    KALSHI_ENABLED: bool = True

    # AI API Keys
    GROQ_API_KEY: Optional[str] = None

    # AI Model Configuration
    GROQ_MODEL: str = "llama-3.1-8b-instant"

    # AI Feature Flags
    AI_LOG_ALL_CALLS: bool = True
    AI_DAILY_BUDGET_USD: float = 1.0

    # Bot settings - BTC 5-MIN TRADING
    SIMULATION_MODE: bool = True
    INITIAL_BANKROLL: float = 10000.0
    KELLY_FRACTION: float = 0.15  # Fractional Kelly

    # BTC 5-min specific settings
    SCAN_INTERVAL_SECONDS: int = 60  # Scan every minute
    SETTLEMENT_INTERVAL_SECONDS: int = 120  # Check settlements every 2 min
    BTC_PRICE_SOURCE: str = "coinbase"
    MIN_EDGE_THRESHOLD: float = 0.02  # 2% edge required — these are 50/50 markets
    MAX_ENTRY_PRICE: float = 0.55  # Enter up to 55c
    MAX_TRADES_PER_WINDOW: int = 1
    MAX_TOTAL_PENDING_TRADES: int = 20

    # Risk management
    DAILY_LOSS_LIMIT: float = 300.0
    MAX_TRADE_SIZE: float = 75.0
    MIN_TIME_REMAINING: int = 60  # Don't trade windows closing in < 60s
    MAX_TIME_REMAINING: int = 1800  # Trade windows up to 30min out

    # Indicator weights for composite signal (must sum to ~1.0)
    WEIGHT_RSI: float = 0.20
    WEIGHT_MOMENTUM: float = 0.35
    WEIGHT_VWAP: float = 0.20
    WEIGHT_SMA: float = 0.15
    WEIGHT_MARKET_SKEW: float = 0.10

    # Volume filter
    MIN_MARKET_VOLUME: float = 100.0  # Low volume for 5-min markets

    # Weather trading settings
    WEATHER_ENABLED: bool = True
    WEATHER_SCAN_INTERVAL_SECONDS: int = 300  # 5 min
    WEATHER_SETTLEMENT_INTERVAL_SECONDS: int = 1800  # 30 min
    WEATHER_MIN_EDGE_THRESHOLD: float = 0.08  # 8% — weather has more signal than 5-min BTC
    WEATHER_MAX_ENTRY_PRICE: float = 0.70
    WEATHER_MAX_TRADE_SIZE: float = 100.0
    WEATHER_CITIES: str = "nyc,chicago,miami,los_angeles,denver"
    # Gaussian width (F) used to "dress" each ensemble member. Smooths the
    # 31-member distribution over 1-2F buckets and widens the raw GFS
    # ensemble, which is typically under-dispersed. Tune via backtest.
    WEATHER_MEMBER_SIGMA_F: float = 2.0
    # Degrees F added to every GFS ensemble member's daily HIGH before pricing.
    # Live check (Nov 2026, 14 station-days across 5 cities): the raw ensemble
    # ran 1.4-2.5F cold vs settled Kalshi highs (coarse grid + hourly sampling
    # misses the peak). Re-measure periodically; lows are not corrected.
    WEATHER_HIGH_BIAS_F: float = 2.0
    # "blend" = multi-model blend calibrated on recent settled results
    # (backend/core/blend.py); "ensemble" = GFS ensemble only.
    WEATHER_MODEL: str = "blend"
    WEATHER_BLEND_MIN_HISTORY: int = 14  # settled days needed before using the blend
    # On the settlement day, condition on the highest temperature already
    # observed at the station (NWS API): the daily high can't end up lower.
    WEATHER_USE_OBSERVED_FLOOR: bool = True
    # The official high can exceed the highest *reported* reading (it counts
    # temperatures between reports). Scale (F) of that upward uncertainty.
    WEATHER_OBS_UNCERTAINTY_F: float = 0.8
    # "focused" (backtest winner, strategy C+D): buy YES only on the bucket the
    # forecast lands in (price <= WEATHER_FOCUSED_MAX_YES), and NO only on
    # buckets at least WEATHER_FOCUSED_NO_DISTANCE_F away from the forecast.
    # "all" = trade any bucket with enough edge.
    WEATHER_STRATEGY: str = "focused"
    WEATHER_FOCUSED_MAX_YES: float = 0.55
    WEATHER_FOCUSED_NO_DISTANCE_F: float = 4.0
    WEATHER_FOCUSED_MAX_NO: float = 0.97      # replaces WEATHER_MAX_ENTRY_PRICE for NO
    WEATHER_FOCUSED_YES_MIN_EDGE: float = 0.05  # replaces WEATHER_MIN_EDGE_THRESHOLD
    WEATHER_FOCUSED_NO_MIN_EDGE: float = 0.02
    # Kalshi taker fee ~ rate * P * (1 - P) per $1 contract
    KALSHI_FEE_RATE: float = 0.07

    class Config:
        env_file = ".env"


settings = Settings()
