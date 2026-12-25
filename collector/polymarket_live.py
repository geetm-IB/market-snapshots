"""Polymarket live prices: public market WebSocket, with /books polling as fallback.

wss://ws-subscriptions-clob.polymarket.com/ws/market, subscribe {"type": "market", "assets_ids": [...],
"custom_feature_enabled": true}; client sends "PING" every 10 s. Events used: book (snapshot),
price_change (carries best_bid/best_ask), best_bid_ask, last_trade_price.
Probability = bid-ask midpoint of the YES token. A tick is written when bid/ask/last changes, at most every
`min_tick_seconds` per market. Read-only: no orders, no wallet, no signing.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Any

import websockets

from collector import health
from collector.markets_common import insert_tick, num
from common.http import HttpClient
from common.timeutil import now_iso
from db.db import bump_version

log = logging.getLogger(__name__)
SOURCE = "polymarket_live"
WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
CLOB = "https://clob.polymarket.com"


@dataclass
class Quote:
    bid: float | None = None
    ask: float | None = None
    last: float | None = None


def tracked_tokens(conn: sqlite3.Connection) -> dict[str, str]:
    """YES token -> market_id for active, linked (not excluded) markets plus siblings of linked multi-outcome events."""
    rows = conn.execute(
        """SELECT DISTINCT m.yes_token_id, m.market_id FROM markets m
           WHERE m.platform='polymarket' AND m.status='active' AND m.yes_token_id IS NOT NULL AND (
             EXISTS (SELECT 1 FROM market_ticker_links l WHERE l.market_id=m.market_id AND l.excluded=0)
             OR m.event_id IN (SELECT m2.event_id FROM markets m2 JOIN market_ticker_links l2 ON l2.market_id=m2.market_id
                               WHERE l2.excluded=0 AND l2.kind='multi_outcome'))"""
    ).fetchall()
    return {r[0]: r[1] for r in rows}


def apply_message(msg: Any, quotes: dict[str, Quote], tokens: dict[str, str], traded: set[str] | None = None) -> set[str]:
    """Update quotes from one WS message (object or list). Returns the YES tokens that changed.
    `traded` collects condition ids that just printed a trade (the trades radar polls those first)."""
    changed: set[str] = set()
    for ev in msg if isinstance(msg, list) else [msg]:
        if not isinstance(ev, dict):
            continue
        et = ev.get("event_type")
        if et == "book":
            tok = str(ev.get("asset_id"))
            if tok in tokens:
                bids = [num(x.get("price")) for x in ev.get("bids") or []]
                asks = [num(x.get("price")) for x in ev.get("asks") or []]
                q = quotes.setdefault(tok, Quote())
                new = (max((b for b in bids if b is not None), default=None),
                       min((a for a in asks if a is not None), default=None))
                if (q.bid, q.ask) != new:
                    q.bid, q.ask = new
                    changed.add(tok)
                if ev.get("last_trade_price") is not None:
                    q.last = num(ev.get("last_trade_price"))
        elif et == "price_change":
            for pc in ev.get("price_changes") or []:
                tok = str(pc.get("asset_id"))
                if tok in tokens and ("best_bid" in pc or "best_ask" in pc):
                    q = quotes.setdefault(tok, Quote())
                    new = (num(pc.get("best_bid")), num(pc.get("best_ask")))
                    if (q.bid, q.ask) != new:
                        q.bid, q.ask = new
                        changed.add(tok)
        elif et == "best_bid_ask":
            tok = str(ev.get("asset_id"))
            if tok in tokens:
                q = quotes.setdefault(tok, Quote())
                new = (num(ev.get("best_bid")), num(ev.get("best_ask")))
                if (q.bid, q.ask) != new:
                    q.bid, q.ask = new
                    changed.add(tok)
        elif et == "last_trade_price":
            if traded is not None and ev.get("market"):
                traded.add(str(ev["market"]))   # condition id
            tok = str(ev.get("asset_id"))
            if tok in tokens:
                q = quotes.setdefault(tok, Quote())
                p = num(ev.get("price"))
                if p != q.last:
                    q.last = p
                    changed.add(tok)
    return changed


def _empty_to_none(q: Quote) -> tuple[float | None, float | None]:
    # the WS reports an empty side as 0 (bid) / 1 (ask) or omits it; keep None for "no orders"
    bid = q.bid if q.bid not in (None, 0.0) else None
    ask = q.ask if q.ask not in (None, 1.0) else None
    return bid, ask


@dataclass
class PolymarketLive:
    min_tick_seconds: float = 5.0
    poll_interval: float = 15.0
    quotes: dict[str, Quote] = field(default_factory=dict)
    tokens: dict[str, str] = field(default_factory=dict)
    dirty: set[str] = field(default_factory=set)
    last_written: dict[str, float] = field(default_factory=dict)
    connected: bool = False
    traded: set[str] = field(default_factory=set)  # shared with PolymarketTrades.hot

    def flush(self, conn: sqlite3.Connection) -> int:
        now_m = time.monotonic()
        ts = now_iso()
        written = 0
        for tok in list(self.dirty):
            mid = self.tokens.get(tok)
            if not mid:
                self.dirty.discard(tok)
                continue
            if now_m - self.last_written.get(tok, 0.0) < self.min_tick_seconds:
                continue
            q = self.quotes[tok]
            bid, ask = _empty_to_none(q)
            insert_tick(conn, mid, ts, bid, ask, q.last)
            self.last_written[tok] = now_m
            self.dirty.discard(tok)
            written += 1
        if written:
            bump_version(conn, "prices")
            conn.commit()
        return written

    async def poll_once(self, conn: sqlite3.Connection, http: HttpClient) -> int:
        """Fallback: POST /books for all tracked tokens."""
        self.tokens = tracked_tokens(conn)
        toks = list(self.tokens)
        for i in range(0, len(toks), 100):
            part = toks[i:i + 100]
            r = await http.request("POST", f"{CLOB}/books", json=[{"token_id": t} for t in part])
            books = r.json() or []
            for b in books:
                b = {**b, "event_type": "book"}
                self.dirty |= apply_message(b, self.quotes, self.tokens)
        self.min_tick_seconds, keep = 0.0, self.min_tick_seconds
        try:
            n = self.flush(conn)
        finally:
            self.min_tick_seconds = keep
        return n

    async def service(self, conn: sqlite3.Connection, http: HttpClient, stop: asyncio.Event) -> None:
        """Run forever: WebSocket with reconnect + backoff; poll while disconnected."""
        attempt = 0
        poller = asyncio.create_task(self._poll_while_down(conn, http, stop))
        try:
            while not stop.is_set():
                try:
                    await self._ws_session(conn, stop)
                    attempt = 0
                except Exception as exc:
                    self.connected = False
                    attempt += 1
                    delay = min(300.0, 2.0 ** min(attempt, 8)) * random.uniform(0.5, 1.0)
                    log.warning("polymarket ws dropped (%s); reconnect in %.0fs", exc, delay)
                    health.record_error(conn, SOURCE, f"websocket: {exc}")
                    try:
                        await asyncio.wait_for(stop.wait(), timeout=delay)
                    except TimeoutError:
                        pass
        finally:
            poller.cancel()

    async def _poll_while_down(self, conn: sqlite3.Connection, http: HttpClient, stop: asyncio.Event) -> None:
        while not stop.is_set():
            if not self.connected:
                try:
                    n = await self.poll_once(conn, http)
                    health.record_ok(conn, SOURCE, n, detail="polling fallback (websocket down)")
                except Exception as exc:
                    log.warning("polymarket poll fallback failed: %s", exc)
                    health.record_error(conn, SOURCE, f"poll fallback: {exc}")
            await asyncio.sleep(self.poll_interval)

    async def _ws_session(self, conn: sqlite3.Connection, stop: asyncio.Event) -> None:
        self.tokens = tracked_tokens(conn)
        async with websockets.connect(WS_URL, ping_interval=None, open_timeout=20, close_timeout=2, max_size=2**24) as ws:
            subscribed = set(self.tokens)
            await ws.send(json.dumps({"type": "market", "assets_ids": sorted(subscribed),
                                      "custom_feature_enabled": True}))
            self.connected = True
            health.record_ok(conn, SOURCE, len(subscribed), detail=f"websocket, {len(subscribed)} tokens")
            last_ping = last_reload = last_flush = time.monotonic()
            while not stop.is_set():
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
                    if raw != "PONG":
                        try:
                            self.dirty |= apply_message(json.loads(raw), self.quotes, self.tokens, self.traded)
                        except json.JSONDecodeError:
                            log.debug("non-JSON ws message: %.80s", raw)
                except TimeoutError:
                    pass
                now = time.monotonic()
                if now - last_ping >= 10:
                    await ws.send("PING")
                    last_ping = now
                if now - last_flush >= 1:
                    self.flush(conn)
                    last_flush = now
                if now - last_reload >= 60:  # pick up newly discovered markets
                    self.tokens = tracked_tokens(conn)
                    new = set(self.tokens) - subscribed
                    if new:
                        await ws.send(json.dumps({"operation": "subscribe", "assets_ids": sorted(new),
                                                  "custom_feature_enabled": True}))
                        subscribed |= new
                    health.record_ok(conn, SOURCE, len(subscribed), detail=f"websocket, {len(subscribed)} tokens")
                    last_reload = now
