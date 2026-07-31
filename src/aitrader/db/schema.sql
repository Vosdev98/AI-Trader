-- AI-Trader local store. Idempotent: safe to run on every startup.

PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

-- Discovered tokens (identity / first-seen).
CREATE TABLE IF NOT EXISTS tokens (
    address      TEXT PRIMARY KEY,
    chain        TEXT NOT NULL DEFAULT 'sol',
    symbol       TEXT,
    name         TEXT,
    dev_address  TEXT,
    first_seen_ts REAL NOT NULL,
    last_seen_ts  REAL NOT NULL
);

-- Point-in-time merged snapshot of a token (overview + security + dev + stage).
CREATE TABLE IF NOT EXISTS snapshots (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    address            TEXT NOT NULL,
    ts                 REAL NOT NULL,
    price_usd          REAL,
    liquidity_usd      REAL,
    market_cap_usd     REAL,
    holder_count       INTEGER,
    top_10_holder_pct  REAL,
    dev_holding_pct    REAL,
    is_honeypot        INTEGER,
    mint_renounced     INTEGER,
    freeze_renounced   INTEGER,
    lp_burned          INTEGER,
    buy_tax            REAL,
    sell_tax           REAL,
    dev_prior_rugs     INTEGER,
    smart_money_holders INTEGER,
    kol_holders        INTEGER,
    stage              TEXT,
    FOREIGN KEY (address) REFERENCES tokens(address)
);
CREATE INDEX IF NOT EXISTS idx_snapshots_addr_ts ON snapshots(address, ts);

-- Raw market signals (smart-money buy/exit, KOL call, price surge).
CREATE TABLE IF NOT EXISTS signals (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_type    TEXT NOT NULL,
    token_address  TEXT NOT NULL,
    wallet_address TEXT,
    signal_ts      INTEGER,
    price_usd      REAL,
    ingested_ts    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_signals_token ON signals(token_address, signal_ts);
CREATE INDEX IF NOT EXISTS idx_signals_type ON signals(signal_type, signal_ts);

-- OHLCV candles for forward price tracking.
CREATE TABLE IF NOT EXISTS klines (
    address  TEXT NOT NULL,
    time     INTEGER NOT NULL,
    open     REAL NOT NULL,
    high     REAL NOT NULL,
    low      REAL NOT NULL,
    close    REAL NOT NULL,
    volume   REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (address, time)
);

-- A run = one competition session. Archived (never deleted) when the book is cleared.
CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    label       TEXT,
    started_at  REAL NOT NULL,
    ended_at    REAL,
    status      TEXT NOT NULL DEFAULT 'active'    -- 'active' | 'archived'
);

-- Paper (and later live) trades. Every trade belongs to a run (run_id); the active run's
-- trades are the live competition, archived runs are kept for history.
CREATE TABLE IF NOT EXISTS trades (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id         INTEGER NOT NULL DEFAULT 1,       -- FK-ish to runs.id (first run is id 1)
    config_name    TEXT NOT NULL,
    address        TEXT NOT NULL,
    mode           TEXT NOT NULL DEFAULT 'paper',   -- 'paper' | 'live'
    status         TEXT NOT NULL DEFAULT 'open',     -- 'open' | 'closed' | 'abandoned' (no forward data)
    signal_ts      REAL,
    entry_ts       REAL,
    entry_price    REAL,
    fill_price     REAL,                              -- after latency+slippage
    size_usd       REAL,
    stop_price     REAL,
    liquidity_usd  REAL,                              -- entry-time pool liquidity (for slippage at settle)
    exit_ts        REAL,
    exit_price     REAL,
    exit_reason    TEXT,                              -- tp/stop/time/sm_exit
    gross_pnl_usd  REAL,
    fees_usd       REAL,
    net_pnl_usd    REAL,
    hold_seconds   REAL,
    -- live drift bookkeeping
    predicted_fill_price REAL,
    actual_fill_price    REAL
);
CREATE INDEX IF NOT EXISTS idx_trades_config ON trades(config_name, status);
-- NOTE: the idx_trades_run(run_id, status) index is created in Store._apply_schema AFTER the
-- run_id column migration — an old DB won't have run_id yet when this script first runs.

-- SCAN LOG: every candidate seen in every discovery cycle, with its stats at that instant.
-- This is the permanent research corpus — the raw material for mining feature -> outcome
-- edges and refining strategies over time. NOT tied to a run's lifecycle: never cleared on
-- New Run (each row keeps the run_id that was active only as context). One row per (coin, cycle).
CREATE TABLE IF NOT EXISTS scans (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    ts                REAL NOT NULL,        -- when this scan was taken (unix seconds)
    run_id            INTEGER,              -- run active at scan time (context only)
    address           TEXT NOT NULL,
    symbol            TEXT,
    name              TEXT,
    source            TEXT,                 -- discovery lane (e.g. trending:swaps, trenches:completed)
    stage             TEXT,                 -- on-curve stage if any
    price_usd         REAL,
    market_cap_usd    REAL,
    liquidity_usd     REAL,
    top_10_holder_pct REAL,
    bundler_pct       REAL,
    sniper_pct        REAL,
    bot_degen_pct     REAL,
    dev_hold_pct      REAL,
    dex_paid          INTEGER,              -- 0/1/NULL
    migrated          INTEGER,
    age_hours         REAL,
    kol_count         REAL,
    smart_wallets     REAL,
    price_change_5m   REAL,
    buy_share         REAL,
    swaps             REAL,
    progress          REAL,
    is_honeypot       INTEGER,
    raw               TEXT                  -- full features dict as JSON (future-proof)
);
CREATE INDEX IF NOT EXISTS idx_scans_addr_ts ON scans(address, ts);
CREATE INDEX IF NOT EXISTS idx_scans_ts ON scans(ts);

-- Per-config expectancy (recomputed by the expectancy tracker).
CREATE TABLE IF NOT EXISTS expectancy (
    config_name        TEXT PRIMARY KEY,
    trade_count        INTEGER NOT NULL DEFAULT 0,
    win_rate           REAL,
    avg_win_usd        REAL,
    avg_loss_usd       REAL,
    expectancy_usd     REAL,
    profit_factor      REAL,
    max_drawdown_usd   REAL,
    median_hold_seconds REAL,
    status             TEXT,        -- 'INSUFFICIENT' | 'TRUSTED' | 'FAILING'
    updated_ts         REAL NOT NULL
);

-- Small key/value store (e.g. the live runner's per-config signal cursor).
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- Audit log of EVERY GMGN API call for cost/rate accounting. No secrets stored.
CREATE TABLE IF NOT EXISTS api_calls (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL NOT NULL,
    endpoint    TEXT NOT NULL,
    params_json TEXT,
    status      INTEGER,
    latency_ms  REAL,
    source      TEXT,         -- 'network' | 'cache' | 'fixture'
    ok          INTEGER,
    attempts    INTEGER,
    error       TEXT
);
CREATE INDEX IF NOT EXISTS idx_api_calls_ts ON api_calls(ts);
CREATE INDEX IF NOT EXISTS idx_api_calls_endpoint ON api_calls(endpoint, ts);
