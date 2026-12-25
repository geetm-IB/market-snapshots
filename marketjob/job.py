"""Market data job: runs on GitHub's servers (public repo market-snapshots), not on your PC.

Your PC's internet provider blocks Polymarket and Kalshi, so this job runs the dashboard's own market code
(discovery, prices, 3/6-month history) every 30 min and writes one file, snapshot.json.gz, that the PC's
collector reads (MARKET_SOURCE=github, collector/market_mirror.py). Read-only market data: no orders, no
wallet, no keys.

    python -m marketjob.job --state state --out out
"""
from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import logging
import os
import sqlite3
import time
from datetime import timedelta
from pathlib import Path

SNAPSHOT_VERSION = 1
HISTORY_EVERY = timedelta(hours=6)       # market_history (3/6-month changes, share comparison)
KALSHI_FULL_EVERY = timedelta(hours=6)   # Kalshi full scan (otherwise the quick series scan)
TICKS_KEEP = timedelta(days=3)           # price ticks kept in the job's own database
TICKS_EXPORT = timedelta(hours=26)       # enough for the dashboard's 1 h / 24 h changes
HEALTH_SOURCES = ("polymarket_discovery", "kalshi_discovery", "polymarket_live", "kalshi_live", "market_history")
MARKET_COLS = ("market_id", "platform", "platform_market_id", "condition_id", "yes_token_id", "no_token_id", "event_id",
               "event_title", "question", "outcome_label", "rules", "close_time", "status", "url", "price_level_type",
               "strike", "strike_currency", "first_seen", "last_seen", "mutually_exclusive", "volume_24h", "liquidity",
               "open_interest", "ref_price_24h", "outcome_yes", "opened_at")
log = logging.getLogger("marketjob")


def _rows(conn: sqlite3.Connection, sql: str, *args: object) -> dict:
    cur = conn.execute(sql, args)
    return {"cols": [d[0] for d in cur.description], "rows": [list(r) for r in cur.fetchall()]}


def export(conn: sqlite3.Connection, out: Path, now_iso: str, ticks_since: str, ran: dict) -> dict:
    linked = "SELECT DISTINCT market_id FROM market_ticker_links"
    marks = ",".join("?" * len(HEALTH_SOURCES))
    snap = {
        "version": SNAPSHOT_VERSION, "generated_at": now_iso, "ran": ran,
        "tables": {
            "markets": _rows(conn, f"SELECT {', '.join(MARKET_COLS)} FROM markets WHERE market_id IN ({linked})"),
            "market_ticker_links": _rows(conn, "SELECT * FROM market_ticker_links"),
            "price_ticks": _rows(conn, f"SELECT * FROM price_ticks WHERE ts >= ? AND market_id IN ({linked})", ticks_since),
            "market_daily": _rows(conn, f"SELECT * FROM market_daily WHERE market_id IN ({linked})"),
            "market_impact": _rows(conn, "SELECT * FROM market_impact"),
            "source_health": _rows(conn, f"SELECT * FROM source_health WHERE source IN ({marks})", *HEALTH_SOURCES),
        },
    }
    out.mkdir(parents=True, exist_ok=True)
    with gzip.open(out / "snapshot.json.gz", "wt", encoding="utf-8") as f:
        json.dump(snap, f, separators=(",", ":"))
    summary = {k: len(v["rows"]) for k, v in snap["tables"].items()}
    (out / "summary.json").write_text(json.dumps({"generated_at": now_iso, "rows": summary, "ran": ran}, indent=1))
    return summary


async def run(state: Path, out: Path) -> dict:
    os.environ.setdefault("DB_PATH", str(state / "markets.db"))
    from collector import health, identifiers, market_history, polymarket_discovery
    from collector.kalshi_discovery import KalshiDiscovery
    from collector.kalshi_live import KalshiLive
    from collector.polymarket_live import PolymarketLive
    from common.http import HttpClient
    from common.timeutil import now_iso, parse_iso, to_iso, utcnow
    from db.db import connect, migrate

    state.mkdir(parents=True, exist_ok=True)
    meta_file = state / "meta.json"
    meta = json.loads(meta_file.read_text()) if meta_file.exists() else {}
    conn = connect(os.environ["DB_PATH"])
    migrate(conn)
    identifiers.sync_config(conn)                   # companies and listings from config/tickers.yaml
    http = HttpClient()
    now = utcnow()
    ran: dict[str, str] = {}

    async def step(name: str, coro) -> None:
        t0 = time.monotonic()
        try:
            n = await coro
            ran[name] = f"ok ({n}) in {time.monotonic() - t0:.0f}s"
        except Exception as e:                      # one source failing must not stop the others
            log.exception("%s failed", name)
            ran[name] = f"failed: {type(e).__name__}: {str(e)[:200]}"
            health.record_error(conn, name, e)

    try:
        await step("polymarket_discovery", polymarket_discovery.run(conn, http))
        kd = KalshiDiscovery()
        last_full = meta.get("kalshi_full_scan")
        full_due = not last_full or now - parse_iso(last_full) > KALSHI_FULL_EVERY
        if not full_due:                            # the class keeps this in memory; carry it across runs
            kd.last_full_scan = time.monotonic()
        await step("kalshi_discovery", kd.run(conn, http, force_full=full_due))
        if full_due and ran["kalshi_discovery"].startswith("ok"):
            meta["kalshi_full_scan"] = to_iso(now)
        await step("kalshi_live", KalshiLive().run(conn, http))
        pm = PolymarketLive()
        await step("polymarket_live", pm.poll_once(conn, http))
        if ran["polymarket_live"].startswith("ok"):
            health.record_ok(conn, "polymarket_live", None, detail="GitHub job: /books poll")
        last_hist = meta.get("market_history")
        if not last_hist or now - parse_iso(last_hist) > HISTORY_EVERY:
            await step("market_history", market_history.run(conn, http))
            if ran["market_history"].startswith("ok"):
                meta["market_history"] = to_iso(now)
        conn.execute("DELETE FROM price_ticks WHERE ts < ?", (to_iso(now - TICKS_KEEP),))
        conn.commit()
        summary = export(conn, out, now_iso(), to_iso(now - TICKS_EXPORT), ran)
    finally:
        await http.aclose()
        conn.execute("VACUUM")
        conn.close()
    meta_file.write_text(json.dumps(meta, indent=1))
    log.info("snapshot: %s | %s", summary, ran)
    return summary


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--state", type=Path, default=Path("state"))
    ap.add_argument("--out", type=Path, default=Path("out"))
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    summary = asyncio.run(run(a.state, a.out))
    if not summary.get("markets"):
        raise SystemExit("no markets in the snapshot")


if __name__ == "__main__":
    main()
