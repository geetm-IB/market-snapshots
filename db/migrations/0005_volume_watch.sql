-- US trading activity of watch-only listings (e.g. SKHY for SK hynix): latest snapshot + unusual-volume alerts.
-- New tables only.
CREATE TABLE IF NOT EXISTS volume_snapshots (
    symbol         TEXT PRIMARY KEY,
    ticker         TEXT NOT NULL,
    ts             TEXT NOT NULL,          -- when computed (UTC)
    session_day    TEXT NOT NULL,          -- exchange-local trading day the numbers refer to
    session_done   INTEGER NOT NULL,       -- 1 = full day, 0 = session in progress
    volume         REAL,                   -- shares traded so far that day
    avg_daily      REAL,                   -- 20-day average daily volume (shares)
    expected       REAL,                   -- shares a normal day has traded by this time of day
    pace           REAL,                   -- volume / expected
    typical_bar    REAL,                   -- median 5-min bar volume of the previous days (shares)
    last_price     REAL,
    prev_close     REAL,
    currency       TEXT
);

CREATE TABLE IF NOT EXISTS volume_alerts (
    alert_id       TEXT PRIMARY KEY,       -- symbol|day|pace  or  symbol|bar-start|burst
    ticker         TEXT NOT NULL,
    symbol         TEXT NOT NULL,
    ts             TEXT NOT NULL,          -- bar start (burst) or first crossing (pace), UTC
    kind           TEXT NOT NULL,          -- pace | burst
    ratio          REAL NOT NULL,          -- x normal
    volume         REAL,                   -- shares (bar, or day so far)
    notional_usd   REAL,                   -- volume x price
    created_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_volume_alerts_ticker ON volume_alerts(ticker, ts);
