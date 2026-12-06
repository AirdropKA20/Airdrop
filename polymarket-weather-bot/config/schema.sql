-- Polymarket Weather Bot: SQLite schema (Stage 1 design, version 1)
--
-- Conventions
--   * Times are UTC ISO-8601 text: 'YYYY-MM-DDTHH:MM:SS.fffZ' (sorts correctly).
--   * Observation/settlement dates are the station's LOCAL calendar date 'YYYY-MM-DD'.
--   * Prices are probabilities in [0, 1]. Money is USD (pUSD, 6 decimals), stored as
--     REAL rounded to 6 dp by the application. Shares are REAL rounded to 2 dp
--     (CLOB size precision).
--   * Every money-bearing row has mode = 'paper' or 'live'. Paper and live are never
--     summed together: reports filter on mode.
--   * Nothing is deleted. Rows change status; history stays for audit and calibration.
--
-- Open with: PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON; PRAGMA busy_timeout=5000;

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS schema_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
INSERT OR IGNORE INTO schema_meta(key, value) VALUES ('schema_version', '1');

-- ---------------------------------------------------------------------------
-- Reference data
-- ---------------------------------------------------------------------------

-- Settlement stations (loaded from config/stations.json, re-verified by the scanner).
CREATE TABLE IF NOT EXISTS stations (
    city            TEXT PRIMARY KEY,            -- Polymarket slug part, e.g. 'nyc'
    icao            TEXT,                        -- NULL for non-METAR sources
    name            TEXT,
    lat             REAL,
    lon             REAL,
    elev_m          REAL,
    tz              TEXT NOT NULL,               -- IANA zone; defines the local day
    unit            TEXT NOT NULL CHECK (unit IN ('F', 'C')),
    bucket_width    INTEGER NOT NULL,            -- 2 (F markets) or 1 (C markets)
    settlement      TEXT NOT NULL,               -- 'metar_routine' | 'hko_daily_extract' | 'wunderground'
    v1_supported    INTEGER NOT NULL DEFAULT 0,
    updated_at      TEXT NOT NULL
);

-- ---------------------------------------------------------------------------
-- Markets (Gamma API) and their parsed settlement rules
-- ---------------------------------------------------------------------------

-- One row per Polymarket event, e.g. highest-temperature-in-nyc-on-december-6-2026.
CREATE TABLE IF NOT EXISTS events (
    event_id          TEXT PRIMARY KEY,          -- Gamma event id
    slug              TEXT NOT NULL UNIQUE,
    title             TEXT NOT NULL,
    city              TEXT,                      -- parsed from slug
    metric            TEXT CHECK (metric IN ('high', 'low', 'precip', 'other')),
    obs_date          TEXT,                      -- local date the event measures
    unit              TEXT CHECK (unit IN ('F', 'C', 'in', 'mm')),
    station_icao      TEXT,                      -- parsed from THIS event's rules
    resolution_source TEXT,
    rules_text        TEXT NOT NULL,             -- full description, kept verbatim
    rules_hash        TEXT NOT NULL,             -- sha256 of rules_text; a change => re-parse + alert
    rules_parse_ok    INTEGER NOT NULL DEFAULT 0,
    rules_parse_note  TEXT,                      -- why it was rejected, if it was
    neg_risk          INTEGER NOT NULL DEFAULT 0,
    end_date_utc      TEXT,                      -- Gamma endDate (nominal, not the resolution time)
    closed            INTEGER NOT NULL DEFAULT 0,
    first_seen_at     TEXT NOT NULL,
    last_seen_at      TEXT NOT NULL,
    FOREIGN KEY (city) REFERENCES stations(city)
);
CREATE INDEX IF NOT EXISTS ix_events_city_date ON events(city, metric, obs_date);

-- One row per outcome bucket (a binary YES/NO market inside the event).
CREATE TABLE IF NOT EXISTS markets (
    condition_id     TEXT PRIMARY KEY,
    market_id        TEXT NOT NULL UNIQUE,       -- Gamma market id
    event_id         TEXT NOT NULL REFERENCES events(event_id),
    question         TEXT NOT NULL,
    bucket_label     TEXT NOT NULL,              -- e.g. '54-55°F', '14°C or higher'
    bucket_lo        REAL,                       -- inclusive, settlement units; NULL = open below
    bucket_hi        REAL,                       -- inclusive, settlement units; NULL = open above
    yes_token_id     TEXT NOT NULL UNIQUE,
    no_token_id      TEXT NOT NULL UNIQUE,
    tick_size        REAL NOT NULL,              -- changes (0.01 <-> 0.001); refreshed each scan
    min_order_size   REAL NOT NULL,              -- shares (5 on every weather book seen)
    fee_rate         REAL NOT NULL DEFAULT 0,    -- feeSchedule.rate (0.01 for weather)
    fee_exponent     REAL NOT NULL DEFAULT 1,
    fee_taker_only   INTEGER NOT NULL DEFAULT 1,
    accepting_orders INTEGER NOT NULL DEFAULT 0,
    closed           INTEGER NOT NULL DEFAULT 0,
    winner           TEXT CHECK (winner IN ('YES', 'NO')),  -- set after resolution
    resolved_at      TEXT,
    updated_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_markets_event ON markets(event_id);

-- Order-book snapshots for markets the bot is evaluating or holding.
-- Builds the executable-price history the public API does not provide.
CREATE TABLE IF NOT EXISTS book_snapshots (
    id              INTEGER PRIMARY KEY,
    ts              TEXT NOT NULL,
    token_id        TEXT NOT NULL,
    best_bid        REAL,
    best_ask        REAL,
    bid_size        REAL,
    ask_size        REAL,
    ask_depth_2c    REAL,                        -- USD offered within +2c of best ask
    bid_depth_2c    REAL,
    book_hash       TEXT,
    levels_json     TEXT                         -- top levels, compact JSON (optional)
);
CREATE INDEX IF NOT EXISTS ix_books_token_ts ON book_snapshots(token_id, ts);

-- ---------------------------------------------------------------------------
-- Weather data
-- ---------------------------------------------------------------------------

-- Each forecast fetch, reduced to the settlement variable for one station/date/metric.
CREATE TABLE IF NOT EXISTS forecasts (
    id              INTEGER PRIMARY KEY,
    fetched_at      TEXT NOT NULL,
    city            TEXT NOT NULL REFERENCES stations(city),
    obs_date        TEXT NOT NULL,
    metric          TEXT NOT NULL CHECK (metric IN ('high', 'low')),
    provider        TEXT NOT NULL,               -- 'open-meteo-ensemble' | 'open-meteo-forecast' | ...
    model           TEXT NOT NULL,               -- 'ecmwf_ifs025', 'gfs025', 'icon_seamless', ...
    run_init_utc    TEXT,                        -- model initialisation time when known
    lead_hours      REAL,                        -- hours from fetch to end of the local day
    unit            TEXT NOT NULL,               -- 'C' internally
    n_members       INTEGER NOT NULL,
    mean            REAL NOT NULL,
    sd              REAL NOT NULL,
    members_json    TEXT                         -- per-member values (needed for calibration)
);
CREATE INDEX IF NOT EXISTS ix_fc_key ON forecasts(city, obs_date, metric, fetched_at);

-- Raw routine/special observations (METAR) used for intraday floors and settlement.
CREATE TABLE IF NOT EXISTS observations (
    station_icao    TEXT NOT NULL,
    obs_time_utc    TEXT NOT NULL,
    report_type     TEXT NOT NULL CHECK (report_type IN ('METAR', 'SPECI')),
    temp_c_tenths   INTEGER,                     -- from the T-group remark, when present
    temp_c_whole    INTEGER,                     -- from the body temp/dew group
    raw             TEXT NOT NULL,
    source          TEXT NOT NULL,               -- 'aviationweather' | 'iem'
    fetched_at      TEXT NOT NULL,
    PRIMARY KEY (station_icao, obs_time_utc, report_type)
);

-- Our reconstruction of each event's qualifying value, compared with the market result.
CREATE TABLE IF NOT EXISTS settlements (
    city            TEXT NOT NULL REFERENCES stations(city),
    obs_date        TEXT NOT NULL,
    metric          TEXT NOT NULL CHECK (metric IN ('high', 'low')),
    value_c         REAL,                        -- qualifying value in C (tenths precision if available)
    value_settle    INTEGER,                     -- converted + rounded to the market unit
    n_reports       INTEGER NOT NULL,
    computed_at     TEXT NOT NULL,
    winning_bucket  TEXT,                        -- from Gamma after resolution
    matches_market  INTEGER,                     -- 1/0 once both are known; 0 => investigate
    PRIMARY KEY (city, obs_date, metric)
);

-- ---------------------------------------------------------------------------
-- Model output and decisions (every evaluation is recorded, traded or not)
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS estimates (
    id              INTEGER PRIMARY KEY,
    ts              TEXT NOT NULL,
    condition_id    TEXT NOT NULL REFERENCES markets(condition_id),
    model_version   TEXT NOT NULL,
    p_yes           REAL NOT NULL,               -- calibrated
    p_yes_raw       REAL,                        -- before calibration
    p_by_model_json TEXT,                        -- per-model-family p_yes (agreement check)
    model_disagree  REAL,                        -- max - min of per-family p_yes
    mu              REAL,                        -- predictive mean of the settlement value
    sigma           REAL,
    observed_so_far REAL,                        -- running high/low already observed, if any
    lead_hours      REAL
);
CREATE INDEX IF NOT EXISTS ix_est_cond_ts ON estimates(condition_id, ts);

CREATE TABLE IF NOT EXISTS signals (
    id              INTEGER PRIMARY KEY,
    ts              TEXT NOT NULL,
    estimate_id     INTEGER REFERENCES estimates(id),
    condition_id    TEXT NOT NULL REFERENCES markets(condition_id),
    action          TEXT NOT NULL CHECK (action IN ('ENTER', 'EXIT', 'HOLD', 'SKIP')),
    outcome         TEXT CHECK (outcome IN ('YES', 'NO')),
    p_fair          REAL,                        -- fair probability of `outcome`
    best_ask        REAL,                        -- executable, from the live book
    vwap            REAL,                        -- average fill price for the intended size
    fee_per_share   REAL,                        -- fee_rate * p * (1 - p) when taking
    slippage        REAL,                        -- vwap - best_ask
    uncertainty_adj REAL,                        -- haircut for forecast uncertainty
    raw_edge        REAL,                        -- p_fair - best_ask
    net_edge        REAL,                        -- p_fair - vwap - fee - uncertainty_adj
    ev_per_dollar   REAL,                        -- net_edge / (vwap + fee)
    size_usd        REAL,
    reason          TEXT,                        -- skip/exit reason codes, comma-separated
    shadow          INTEGER NOT NULL DEFAULT 0   -- 1 = evaluated ignoring bankroll caps (research)
);
CREATE INDEX IF NOT EXISTS ix_sig_ts ON signals(ts);
CREATE INDEX IF NOT EXISTS ix_sig_cond ON signals(condition_id, ts);

-- ---------------------------------------------------------------------------
-- Execution: orders, fills, positions, cash
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS orders (
    client_order_id   TEXT PRIMARY KEY,          -- deterministic idempotency key, set BEFORE submit
    exchange_order_id TEXT UNIQUE,               -- CLOB order id (live) / synthetic (paper)
    mode              TEXT NOT NULL CHECK (mode IN ('paper', 'live')),
    signal_id         INTEGER REFERENCES signals(id),
    condition_id      TEXT NOT NULL REFERENCES markets(condition_id),
    token_id          TEXT NOT NULL,
    outcome           TEXT NOT NULL CHECK (outcome IN ('YES', 'NO')),
    side              TEXT NOT NULL CHECK (side IN ('BUY', 'SELL')),
    order_type        TEXT NOT NULL CHECK (order_type IN ('GTC', 'GTD', 'FOK', 'FAK')),
    post_only         INTEGER NOT NULL DEFAULT 0,
    price             REAL NOT NULL CHECK (price > 0 AND price < 1),
    size_shares       REAL NOT NULL CHECK (size_shares > 0),
    expires_at        TEXT,                      -- GTD only
    status            TEXT NOT NULL CHECK (status IN (
                          'PENDING_SUBMIT', 'OPEN', 'PARTIAL', 'FILLED',
                          'CANCEL_PENDING', 'CANCELLED', 'EXPIRED', 'REJECTED', 'UNKNOWN')),
    filled_shares     REAL NOT NULL DEFAULT 0,
    avg_fill_price    REAL,
    error             TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_orders_status ON orders(mode, status);

-- Duplicate-order protection: at most one working order per token and side per mode.
-- 'UNKNOWN' counts as working until reconciliation proves otherwise.
CREATE UNIQUE INDEX IF NOT EXISTS ux_one_working_order
    ON orders(mode, token_id, side)
    WHERE status IN ('PENDING_SUBMIT', 'OPEN', 'PARTIAL', 'CANCEL_PENDING', 'UNKNOWN');

CREATE TABLE IF NOT EXISTS fills (
    fill_id          TEXT PRIMARY KEY,           -- CLOB trade id (live) / synthetic (paper)
    client_order_id  TEXT NOT NULL REFERENCES orders(client_order_id),
    mode             TEXT NOT NULL CHECK (mode IN ('paper', 'live')),
    ts               TEXT NOT NULL,
    price            REAL NOT NULL,
    size_shares      REAL NOT NULL CHECK (size_shares > 0),
    fee_usd          REAL NOT NULL DEFAULT 0,
    liquidity        TEXT CHECK (liquidity IN ('MAKER', 'TAKER')),
    tx_hash          TEXT
);
CREATE INDEX IF NOT EXISTS ix_fills_order ON fills(client_order_id);

CREATE TABLE IF NOT EXISTS positions (
    mode             TEXT NOT NULL CHECK (mode IN ('paper', 'live')),
    token_id         TEXT NOT NULL,
    condition_id     TEXT NOT NULL REFERENCES markets(condition_id),
    outcome          TEXT NOT NULL CHECK (outcome IN ('YES', 'NO')),
    shares           REAL NOT NULL DEFAULT 0,
    cost_usd         REAL NOT NULL DEFAULT 0,    -- remaining cost basis incl. entry fees
    fees_usd         REAL NOT NULL DEFAULT 0,
    realized_pnl_usd REAL NOT NULL DEFAULT 0,
    status           TEXT NOT NULL CHECK (status IN ('OPEN', 'CLOSED', 'RESOLVED')),
    opened_at        TEXT NOT NULL,
    closed_at        TEXT,
    entry_signal_id  INTEGER REFERENCES signals(id),
    last_reconciled  TEXT,                       -- live: last match with Data API /v2/positions
    PRIMARY KEY (mode, token_id)
);

-- Append-only cash ledger. Balance(mode) = SUM(amount_usd).
CREATE TABLE IF NOT EXISTS ledger (
    id          INTEGER PRIMARY KEY,
    ts          TEXT NOT NULL,
    mode        TEXT NOT NULL CHECK (mode IN ('paper', 'live')),
    kind        TEXT NOT NULL CHECK (kind IN (
                    'DEPOSIT', 'WITHDRAW', 'BUY', 'SELL', 'FEE', 'REDEEM', 'REBATE', 'ADJUST')),
    amount_usd  REAL NOT NULL,                   -- + into cash, - out of cash
    ref         TEXT,                            -- fill_id / condition_id / note
    note        TEXT
);
CREATE INDEX IF NOT EXISTS ix_ledger_mode_ts ON ledger(mode, ts);

-- End-of-day equity snapshots (local reporting timezone set in config).
CREATE TABLE IF NOT EXISTS daily_equity (
    day             TEXT NOT NULL,
    mode            TEXT NOT NULL CHECK (mode IN ('paper', 'live')),
    cash_usd        REAL NOT NULL,
    positions_mark  REAL NOT NULL,               -- marked at best bid (what could be sold now)
    equity_usd      REAL NOT NULL,
    realized_pnl    REAL NOT NULL,
    fees_usd        REAL NOT NULL,
    n_trades        INTEGER NOT NULL,
    PRIMARY KEY (day, mode)
);

-- ---------------------------------------------------------------------------
-- Operations
-- ---------------------------------------------------------------------------

-- Key/value runtime state: paused, stopped, kill switch, telegram update offset, ...
CREATE TABLE IF NOT EXISTS bot_state (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS risk_events (
    id      INTEGER PRIMARY KEY,
    ts      TEXT NOT NULL,
    mode    TEXT NOT NULL,
    kind    TEXT NOT NULL,                       -- 'DAILY_LOSS', 'EXPOSURE', 'STALE_DATA', 'RULES_CHANGED', ...
    detail  TEXT,
    action  TEXT                                 -- 'PAUSE_ENTRIES', 'CANCEL_ALL', 'ALERT', ...
);

-- Outbox for Telegram: written first, sent with retries, so alerts survive outages.
CREATE TABLE IF NOT EXISTS notifications (
    id        INTEGER PRIMARY KEY,
    ts        TEXT NOT NULL,
    kind      TEXT NOT NULL,
    text      TEXT NOT NULL,
    sent_at   TEXT,
    attempts  INTEGER NOT NULL DEFAULT 0,
    error     TEXT
);
CREATE INDEX IF NOT EXISTS ix_notif_unsent ON notifications(sent_at) WHERE sent_at IS NULL;

-- Per-provider daily call counts (Open-Meteo free tier: 10,000/day).
CREATE TABLE IF NOT EXISTS api_usage (
    provider  TEXT NOT NULL,
    day       TEXT NOT NULL,
    calls     INTEGER NOT NULL DEFAULT 0,
    errors    INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (provider, day)
);

CREATE TABLE IF NOT EXISTS calibration_runs (
    id             INTEGER PRIMARY KEY,
    fitted_at      TEXT NOT NULL,
    model_version  TEXT NOT NULL,
    train_start    TEXT NOT NULL,
    train_end      TEXT NOT NULL,
    test_start     TEXT,
    test_end       TEXT,
    n_test         INTEGER,
    brier          REAL,
    log_loss       REAL,
    market_brier   REAL,                         -- same events, scored on market prices
    params_json    TEXT NOT NULL,
    reliability_json TEXT                        -- bins: predicted mean, observed freq, n
);

CREATE TABLE IF NOT EXISTS backtest_runs (
    id            INTEGER PRIMARY KEY,
    created_at    TEXT NOT NULL,
    code_version  TEXT,
    period_start  TEXT NOT NULL,
    period_end    TEXT NOT NULL,
    split         TEXT NOT NULL,                 -- 'train' | 'validation' | 'test'
    params_json   TEXT NOT NULL,
    metrics_json  TEXT NOT NULL
);
