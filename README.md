# market-snapshots

Read-only prediction-market data (Polymarket and Kalshi) for a private dashboard.

Every 30 minutes a GitHub Actions job runs `marketjob/job.py`: it finds the markets about the companies in
`config/tickers.yaml`, reads their current prices and 3/6-month history from the platforms' public market-data
APIs, and publishes `snapshot.json.gz` on the `data` branch. Nothing here places orders, connects a wallet or
uses a key.

The code is generated from the dashboard's market modules (`scripts/build_market_job.py` there); change it
there, not here.
