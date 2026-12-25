-- 3- and 6-month market changes and their link to the share price. New column + new tables only.
ALTER TABLE markets ADD COLUMN opened_at TEXT;                -- when the market started trading (UTC)

CREATE TABLE IF NOT EXISTS market_daily (                     -- one midpoint per market per UTC day (platform history)
    market_id  TEXT NOT NULL,
    day        TEXT NOT NULL,          -- YYYY-MM-DD
    price      REAL NOT NULL,          -- probability 0..1
    PRIMARY KEY (market_id, day)
);

CREATE TABLE IF NOT EXISTS stock_daily (                      -- daily closes of each tab's main listing
    symbol     TEXT NOT NULL,
    day        TEXT NOT NULL,
    close      REAL NOT NULL,
    PRIMARY KEY (symbol, day)
);

CREATE TABLE IF NOT EXISTS market_impact (                    -- computed daily per (market, tab)
    market_id      TEXT NOT NULL,
    ticker         TEXT NOT NULL,
    symbol         TEXT,               -- the share listing compared
    since_3m       TEXT,               -- start day of the 3-month window (later if the market is younger)
    chg_3m         REAL,               -- market midpoint change, probability points (0..1 scale)
    stock_3m       REAL,               -- share price change over the same window (fraction)
    since_6m       TEXT,
    chg_6m         REAL,
    stock_6m       REAL,
    corr           REAL,               -- correlation of daily market moves and daily share returns (6 months)
    n_days         INTEGER,            -- overlapping days used for corr
    jumps_up       INTEGER,            -- days the market rose 10+ pt
    jumps_down     INTEGER,
    react_up       REAL,               -- average share return on those days (same day + next day)
    react_down     REAL,
    updated_at     TEXT NOT NULL,
    PRIMARY KEY (market_id, ticker)
);
