-- Your own model figures (read from your Excel models), shown next to the analyst consensus. New table only.
CREATE TABLE IF NOT EXISTS model_estimates (
    company     TEXT NOT NULL,          -- key in config/models.yaml (NVDA, TSM, MRVL, LITE, ...)
    ticker      TEXT NOT NULL,          -- dashboard tab
    metric      TEXT NOT NULL,          -- revenue | eps
    period      TEXT NOT NULL,          -- FY2027 (fiscal year, named by the calendar year it ends in) | CY2026
    value       REAL NOT NULL,          -- absolute currency units (revenue) or per share (EPS)
    currency    TEXT,
    source      TEXT,                   -- file / sheet / row, for the tooltip
    fetched_at  TEXT NOT NULL,
    PRIMARY KEY (company, metric, period)
);
CREATE INDEX IF NOT EXISTS ix_model_estimates_ticker ON model_estimates(ticker);
