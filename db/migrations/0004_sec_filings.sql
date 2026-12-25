-- Step 7: which SEC filings were processed (so filings that produce no events are not refetched). New table only.
CREATE TABLE IF NOT EXISTS sec_filings_seen (
    accession     TEXT PRIMARY KEY,
    cik           TEXT NOT NULL,
    symbol        TEXT NOT NULL,
    form          TEXT NOT NULL,
    accepted_at   TEXT,
    processed_at  TEXT NOT NULL,
    status        TEXT NOT NULL,        -- ok | skipped | error
    n_events      INTEGER NOT NULL DEFAULT 0,
    error         TEXT
);
CREATE INDEX IF NOT EXISTS ix_sec_seen_symbol ON sec_filings_seen(symbol, accepted_at);
