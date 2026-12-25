-- Importance tier per (market, tab): high | normal | low, with the rule that set it. Columns only.
ALTER TABLE market_ticker_links ADD COLUMN importance TEXT NOT NULL DEFAULT 'normal';
ALTER TABLE market_ticker_links ADD COLUMN importance_reason TEXT;
