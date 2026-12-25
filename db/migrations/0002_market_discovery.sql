-- Step 4: market discovery. Adds columns only (portable ALTER TABLE ... ADD COLUMN).
ALTER TABLE market_ticker_links ADD COLUMN excluded INTEGER NOT NULL DEFAULT 0;
ALTER TABLE market_ticker_links ADD COLUMN exclude_reason TEXT;
ALTER TABLE markets ADD COLUMN mutually_exclusive INTEGER NOT NULL DEFAULT 0;
ALTER TABLE markets ADD COLUMN volume_24h REAL;      -- USD (Kalshi: contracts x price, approximate)
ALTER TABLE markets ADD COLUMN liquidity REAL;       -- USD
ALTER TABLE markets ADD COLUMN open_interest REAL;   -- USD (Polymarket) / contracts (Kalshi)
ALTER TABLE markets ADD COLUMN ref_price_24h REAL;   -- platform's own YES price ~24 h ago (fallback for 24 h change)
ALTER TABLE markets ADD COLUMN outcome_yes TEXT;     -- label of the outcome we track ("Yes", "Up", ...)
