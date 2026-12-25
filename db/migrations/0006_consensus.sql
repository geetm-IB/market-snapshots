-- Analyst consensus (EPS, revenue) per listing and fiscal period, from Yahoo. New tables only.
CREATE TABLE IF NOT EXISTS consensus (
    symbol       TEXT NOT NULL,
    ticker       TEXT NOT NULL,
    metric       TEXT NOT NULL,          -- eps | revenue
    period       TEXT NOT NULL,          -- 0q | +1q | 0y | +1y (current / next quarter, current / next fiscal year)
    period_end   TEXT,                   -- approximate end of that fiscal period (ISO date)
    avg          REAL,
    low          REAL,
    high         REAL,
    n_analysts   INTEGER,
    year_ago     REAL,                   -- same period a year earlier (actual / estimate as Yahoo reports it)
    growth       REAL,                   -- fraction, e.g. 0.77 = +77 %
    currency     TEXT,
    fetched_at   TEXT NOT NULL,          -- last successful check (UTC)
    changed_at   TEXT,                   -- when avg last changed (UTC)
    prev_avg     REAL,                   -- avg before that change
    PRIMARY KEY (symbol, metric, period)
);
CREATE INDEX IF NOT EXISTS ix_consensus_ticker ON consensus(ticker);

CREATE TABLE IF NOT EXISTS consensus_meta (
    symbol         TEXT PRIMARY KEY,
    ticker         TEXT NOT NULL,
    next_earnings  TEXT,                 -- ISO date of the next earnings report
    fetched_at     TEXT NOT NULL
);
