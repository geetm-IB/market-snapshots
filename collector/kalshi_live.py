"""Kalshi live prices: poll GET /markets?tickers=... (public; the WebSocket needs an account)."""
from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass, field

from collector import health
from collector.kalshi_discovery import BASE, normalize_market
from collector.markets_common import insert_tick
from common.http import HttpClient
from common.timeutil import now_iso
from db.db import bump_version

log = logging.getLogger(__name__)
SOURCE = "kalshi_live"


def tracked_tickers(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        """SELECT DISTINCT m.platform_market_id FROM markets m
           WHERE m.platform='kalshi' AND m.status='active' AND (
             EXISTS (SELECT 1 FROM market_ticker_links l WHERE l.market_id=m.market_id AND l.excluded=0)
             OR m.event_id IN (SELECT m2.event_id FROM markets m2 JOIN market_ticker_links l2 ON l2.market_id=m2.market_id
                               WHERE l2.excluded=0 AND l2.kind='multi_outcome'))"""
    ).fetchall()
    return [r[0] for r in rows]


@dataclass
class KalshiLive:
    last: dict[str, tuple] = field(default_factory=dict)

    async def run(self, conn: sqlite3.Connection, http: HttpClient) -> int:
        tickers = tracked_tickers(conn)
        if not tickers:
            health.record_ok(conn, SOURCE, 0, detail="no tracked markets")
            return 0
        ts = now_iso()
        written = 0
        try:
            for i in range(0, len(tickers), 50):
                part = tickers[i:i + 50]
                r = await http.get(f"{BASE}/markets", params={"tickers": ",".join(part)})
                for raw in r.json().get("markets") or []:
                    m = normalize_market(raw)
                    conn.execute(
                        "UPDATE markets SET volume_24h=?, open_interest=?, ref_price_24h=?, status=? WHERE market_id=?",
                        (m.volume_24h, m.open_interest, m.ref_price_24h, m.status, m.market_id))
                    key = (m.best_bid, m.best_ask, m.last_trade)
                    if self.last.get(m.market_id) != key:
                        insert_tick(conn, m.market_id, ts, m.best_bid, m.best_ask, m.last_trade)
                        self.last[m.market_id] = key
                        written += 1
        except Exception as exc:
            log.error("kalshi live poll failed: %s", exc)
            health.record_error(conn, SOURCE, exc)
            conn.commit()
            return written
        if written:
            bump_version(conn, "prices")
        conn.commit()
        health.record_ok(conn, SOURCE, len(tickers), detail=f"{len(tickers)} markets, {written} changed")
        return written
