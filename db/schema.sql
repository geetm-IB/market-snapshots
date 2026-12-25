-- Watchlist dashboard schema, version 1.
-- Portability rules (SQLite now, Postgres later):
--   * timestamps are UTC ISO-8601 TEXT ('YYYY-MM-DDTHH:MM:SS.ffffffZ'), sortable as text
--   * booleans are INTEGER 0/1
--   * no AUTOINCREMENT / SQLite-only types; ids are TEXT (source ids or hashes)
--   * JSON blobs stored as TEXT
--   * "group" is reserved, so the column is called grp

CREATE TABLE IF NOT EXISTS schema_migrations (
    version     INTEGER PRIMARY KEY,
    applied_at  TEXT NOT NULL
);

-- One row per dashboard tab (config/tickers.yaml mirrored + resolved identifiers)
CREATE TABLE IF NOT EXISTS tickers (
    ticker            TEXT PRIMARY KEY,      -- tab id, e.g. NVDA, SK_HYNIX, MRVL_LITE
    tab_label         TEXT NOT NULL,
    display_name      TEXT NOT NULL,
    sort_order        INTEGER NOT NULL,
    dart_corp_code    TEXT,                  -- resolved from OpenDART corpCode.xml
    twse_code         TEXT,
    afm_issuer        TEXT,
    news_folder       TEXT NOT NULL,
    config_json       TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);

-- One row per listing (a tab can have 2: TSM/2330.TW, ASML/ASML.AS, MRVL/LITE)
CREATE TABLE IF NOT EXISTS listings (
    symbol        TEXT PRIMARY KEY,          -- yfinance symbol
    ticker        TEXT NOT NULL REFERENCES tickers(ticker),
    exchange      TEXT NOT NULL,
    currency      TEXT NOT NULL,
    role          TEXT NOT NULL,             -- primary | secondary
    display_name  TEXT,
    sec_cik       TEXT,                      -- 10-digit, resolved from SEC company_tickers.json
    fx_pair       TEXT,
    updated_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_listings_ticker ON listings(ticker);

CREATE TABLE IF NOT EXISTS quotes (
    symbol            TEXT NOT NULL,
    ts                TEXT NOT NULL,         -- when we fetched it
    as_of             TEXT,                  -- market time of the price, if known
    price             REAL,
    prev_close        REAL,
    day_change_pct    REAL,
    market_cap        REAL,
    enterprise_value  REAL,
    ev_computed       INTEGER NOT NULL DEFAULT 0,
    currency          TEXT,
    PRIMARY KEY (symbol, ts)
);

CREATE TABLE IF NOT EXISTS fx_rates (
    pair   TEXT NOT NULL,                    -- e.g. KRWUSD=X
    ts     TEXT NOT NULL,
    rate   REAL NOT NULL,
    PRIMARY KEY (pair, ts)
);

CREATE TABLE IF NOT EXISTS markets (
    market_id           TEXT PRIMARY KEY,    -- "polymarket:<conditionId>" | "kalshi:<ticker>"
    platform            TEXT NOT NULL,       -- polymarket | kalshi
    platform_market_id  TEXT NOT NULL,       -- Polymarket market id / Kalshi market ticker
    condition_id        TEXT,
    yes_token_id        TEXT,
    no_token_id         TEXT,
    event_id            TEXT,
    event_title         TEXT,
    question            TEXT NOT NULL,
    outcome_label       TEXT,                -- for multi-outcome events: this market's outcome
    rules               TEXT,
    close_time          TEXT,
    status              TEXT NOT NULL,       -- active | closed | resolved
    url                 TEXT,
    price_level_type    TEXT,                -- cdf | touch | NULL
    strike              REAL,
    strike_currency     TEXT,
    first_seen          TEXT NOT NULL,
    last_seen           TEXT NOT NULL,
    raw_json            TEXT
);
CREATE INDEX IF NOT EXISTS ix_markets_event ON markets(event_id);
CREATE INDEX IF NOT EXISTS ix_markets_status ON markets(status);

CREATE TABLE IF NOT EXISTS market_ticker_links (
    market_id     TEXT NOT NULL REFERENCES markets(market_id),
    ticker        TEXT NOT NULL REFERENCES tickers(ticker),
    relevance     TEXT NOT NULL,             -- direct | indirect
    kind          TEXT NOT NULL,             -- price_level | binary_event | multi_outcome
    grp           TEXT,
    classified_by TEXT NOT NULL,             -- rule | gemini | override
    matched_on    TEXT,                      -- keyword(s) that matched
    updated_at    TEXT NOT NULL,
    PRIMARY KEY (market_id, ticker)
);
CREATE INDEX IF NOT EXISTS ix_mtl_ticker ON market_ticker_links(ticker);

CREATE TABLE IF NOT EXISTS price_ticks (
    market_id     TEXT NOT NULL,
    ts            TEXT NOT NULL,
    best_bid      REAL,
    best_ask      REAL,
    mid           REAL,                      -- probability 0..1
    spread        REAL,
    last_trade    REAL,
    volume_24h    REAL,
    liquidity     REAL,
    open_interest REAL,
    is_bar        INTEGER NOT NULL DEFAULT 0, -- 1 = downsampled 1-min bar
    PRIMARY KEY (market_id, ts)
);

-- Trades from both platforms (Kalshi has no wallet)
CREATE TABLE IF NOT EXISTS pm_trades (
    trade_id         TEXT PRIMARY KEY,       -- platform:<id or tx hash + log index>
    platform         TEXT NOT NULL,
    market_id        TEXT NOT NULL,
    wallet           TEXT,
    side             TEXT,                   -- BUY | SELL
    outcome          TEXT,                   -- Yes | No | outcome label
    size             REAL,                   -- shares / contracts
    price            REAL,                   -- 0..1
    notional_usd     REAL,
    potential_payout REAL,                   -- shares x $1
    payout_multiple  REAL,                   -- 1 / price
    ts               TEXT NOT NULL,
    tx_hash          TEXT,
    raw_json         TEXT
);
CREATE INDEX IF NOT EXISTS ix_pm_trades_market_ts ON pm_trades(market_id, ts);
CREATE INDEX IF NOT EXISTS ix_pm_trades_wallet_ts ON pm_trades(wallet, ts);

CREATE TABLE IF NOT EXISTS wallets (
    wallet            TEXT PRIMARY KEY,      -- Polymarket proxy wallet
    first_seen        TEXT,                  -- earliest on-platform activity
    lifetime_trades   INTEGER,
    distinct_markets  INTEGER,
    total_volume_usd  REAL,
    fetched_at        TEXT NOT NULL,
    raw_json          TEXT
);

CREATE TABLE IF NOT EXISTS anomaly_alerts (
    alert_id          TEXT PRIMARY KEY,
    ticker            TEXT NOT NULL,
    platform          TEXT NOT NULL,
    kind              TEXT NOT NULL,         -- wallet | size_only
    market_id         TEXT NOT NULL,
    trade_id          TEXT,
    ts                TEXT NOT NULL,         -- trade time
    outcome           TEXT,
    notional_usd      REAL,
    entry_price       REAL,
    potential_payout  REAL,
    payout_multiple   REAL,
    wallet            TEXT,
    wallet_age_hours  REAL,
    wallet_trades     INTEGER,
    concentration     REAL,
    score             REAL NOT NULL,
    rules_fired       TEXT NOT NULL,         -- JSON list
    created_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_alerts_ticker_ts ON anomaly_alerts(ticker, ts);

CREATE TABLE IF NOT EXISTS alert_states (
    alert_id      TEXT PRIMARY KEY REFERENCES anomaly_alerts(alert_id),
    dismissed_at  TEXT,
    pinned_at     TEXT,
    updated_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS insider_events (
    id               TEXT PRIMARY KEY,       -- hash of source + source_id + line
    ticker           TEXT NOT NULL,
    symbol           TEXT,                   -- which listing (MRVL vs LITE)
    source           TEXT NOT NULL,          -- edgar | dart | twse | afm
    event_type       TEXT NOT NULL,          -- plan | trade | holding_report
    filing_type      TEXT NOT NULL,          -- 4 | 144 | 8-K | dart_plan | dart_ownership | twse_predeclare | afm_mar19
    insider_name     TEXT,
    role             TEXT,
    direction        TEXT,                   -- buy | sell | grant | exercise | gift | other
    transaction_code TEXT,
    shares           REAL,
    price            REAL,
    currency         TEXT,
    value_usd        REAL,
    planned_start    TEXT,
    planned_end      TEXT,
    is_routine       INTEGER NOT NULL DEFAULT 0,
    routine_reason   TEXT,
    plan_status      TEXT,                   -- open | executed | lapsed (plans only)
    linked_event_id  TEXT,                   -- plan <-> trade link
    duplicate_of     TEXT,                   -- cross-source de-dup
    cluster_flag     INTEGER NOT NULL DEFAULT 0,
    trade_date       TEXT,
    published_at     TEXT,
    seen_at          TEXT NOT NULL,
    source_id        TEXT,                   -- accession number / rcept_no / etc.
    url              TEXT,
    raw_json         TEXT
);
CREATE INDEX IF NOT EXISTS ix_insider_ticker_trade ON insider_events(ticker, trade_date);
CREATE INDEX IF NOT EXISTS ix_insider_ticker_pub ON insider_events(ticker, published_at);
CREATE INDEX IF NOT EXISTS ix_insider_source_id ON insider_events(source, source_id);

CREATE TABLE IF NOT EXISTS news_items (
    id               TEXT PRIMARY KEY,       -- sha1(ticker + normalized url)
    ticker           TEXT NOT NULL,
    logged_at        TEXT NOT NULL,          -- file date + entry time, UTC
    category         TEXT,
    materiality      INTEGER,
    sentiment        TEXT,
    headline         TEXT NOT NULL,
    source           TEXT,
    source_date_text TEXT,
    summary          TEXT,
    url              TEXT,
    url_norm         TEXT,
    group_id         TEXT,                   -- near-duplicate cluster (headline similarity, 72 h)
    file_path        TEXT,
    first_seen       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_news_ticker_logged ON news_items(ticker, logged_at);

CREATE TABLE IF NOT EXISTS news_ingest_state (
    file_path    TEXT PRIMARY KEY,
    byte_offset  INTEGER NOT NULL,
    file_size    INTEGER NOT NULL,
    updated_at   TEXT NOT NULL
);

-- My what-if inputs (§3.3). Written by the dashboard.
CREATE TABLE IF NOT EXISTS scenario_inputs (
    ticker        TEXT NOT NULL,
    market_id     TEXT NOT NULL,
    your_pct      REAL,                      -- 0..100, NULL = follow market
    swing         REAL,                      -- $/share (YES price - NO price)
    grp           TEXT,
    group_weight  REAL NOT NULL DEFAULT 1.0,
    include       INTEGER NOT NULL DEFAULT 1,
    updated_at    TEXT NOT NULL,
    PRIMARY KEY (ticker, market_id)
);

-- Cross-signal "lining up" flags (§7), computed by the collector
CREATE TABLE IF NOT EXISTS signals (
    signal_id    TEXT PRIMARY KEY,
    ticker       TEXT NOT NULL,
    ts           TEXT NOT NULL,
    items_json   TEXT NOT NULL,              -- [{type, id, ts, label, url}]
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_signals_ticker_ts ON signals(ticker, ts);

CREATE TABLE IF NOT EXISTS source_health (
    source                TEXT PRIMARY KEY,
    last_ok               TEXT,
    last_error            TEXT,
    last_error_at         TEXT,
    consecutive_failures  INTEGER NOT NULL DEFAULT 0,
    last_row_count        INTEGER,
    zero_row_streak       INTEGER NOT NULL DEFAULT 0,
    ever_had_rows         INTEGER NOT NULL DEFAULT 0,
    status                TEXT NOT NULL DEFAULT 'unknown', -- ok | degraded | failing | possibly_broken | disabled | unknown
    detail                TEXT,
    updated_at            TEXT NOT NULL
);

-- Cheap change detection for the dashboard (§13.4): bumped on every write
CREATE TABLE IF NOT EXISTS data_versions (
    name        TEXT NOT NULL,               -- quotes | markets | alerts | insider | news | signals | health
    ticker      TEXT NOT NULL,               -- '' = global
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (name, ticker)
);

CREATE TABLE IF NOT EXISTS ui_prefs (
    key         TEXT PRIMARY KEY,
    value       TEXT,
    updated_at  TEXT NOT NULL
);
