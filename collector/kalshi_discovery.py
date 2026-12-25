"""Kalshi discovery (public market data, no key). Kalshi has no public text search, so:

* every run: GET /series (one call, ~18k series), match title + tags, then GET /events?series_ticker=..&status=open
* every `full_scan_hours`: page through ALL open events (~90 pages) to catch outcome-only mentions
  (e.g. "Which companies will be added to the S&P 500?" -> Credo)
Unauthenticated limits are tight (429s at ~4 req/s): requests are spaced (common.http HOST_RATE_LIMITS).
Prices arrive as dollar strings (yes_bid_dollars "0.4500") and sizes as fixed-point strings (volume_24h_fp).
"""
from __future__ import annotations

import logging
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from collector import health
from collector.markets_common import (
    NormEvent,
    NormMarket,
    all_matchers,
    apply_overrides,
    bump_market_versions,
    classify_event,
    mark_unseen_closed,
    mid_of,
    num,
    prune_links,
    sector_links,
    sector_matcher,
    store_event,
)
from common.config import load_market_rules
from common.http import HttpClient
from common.timeutil import now_iso, parse_iso, to_iso, utcnow

log = logging.getLogger(__name__)
SOURCE = "kalshi_discovery"
BASE = "https://external-api.kalshi.com/trade-api/v2"
ACTIVE = {"active", "open", "initialized"}
RESOLVED = {"determined", "settled", "finalized"}


def _iso(v: Any) -> str | None:
    if not v:
        return None
    try:
        return to_iso(parse_iso(str(v)))
    except ValueError:
        return None


def _prev_mid(m: dict[str, Any]) -> float | None:
    """YES midpoint ~24 h ago from previous_yes_bid/ask. previous_price_dollars is the last trade and reads 0
    when nothing traded, which would fake a +90 point move."""
    b, a = num(m.get("previous_yes_bid_dollars")), num(m.get("previous_yes_ask_dollars"))
    if b is not None and a is not None and b > 0 and 0 < a < 1 and a >= b:
        return (a + b) / 2
    return None


def normalize_market(m: dict[str, Any]) -> NormMarket:
    bid = num(m.get("yes_bid_dollars"))
    ask = num(m.get("yes_ask_dollars"))
    if bid is not None and bid <= 0:
        bid = None   # no bids
    if ask is not None and (ask <= 0 or ask >= 1):
        ask = None   # no asks
    last = num(m.get("last_price_dollars"))
    vol_contracts = num(m.get("volume_24h_fp")) or 0.0
    px = mid_of(bid, ask) or last or 0.0
    status_raw = (m.get("status") or "").lower()
    status = "active" if status_raw in ACTIVE else ("resolved" if status_raw in RESOLVED else "closed")
    return NormMarket(
        market_id=f"kalshi:{m['ticker']}",
        platform_market_id=m["ticker"],
        question=m.get("title") or "",
        outcome_label=m.get("yes_sub_title") or None,
        outcome_yes="Yes",
        rules=m.get("rules_primary"),
        close_time=_iso(m.get("close_time")),
        status=status,
        best_bid=bid,
        best_ask=ask,
        last_trade=last,
        volume_24h=vol_contracts * px,            # ≈ USD notional (contracts x price)
        open_interest=num(m.get("open_interest_fp")),  # contracts
        ref_price_24h=_prev_mid(m),
        opened_at=_iso(m.get("open_time") or m.get("created_time")),
        raw={k: m.get(k) for k in ("ticker", "event_ticker", "market_type", "status", "volume_24h_fp",
                                   "open_interest_fp", "price_level_structure")},
    )


def normalize_event(e: dict[str, Any], series: dict[str, Any] | None = None) -> NormEvent:
    s = series or {}
    head_extra = " ".join(x for x in [e.get("sub_title") or "", s.get("title") or "", " ".join(s.get("tags") or [])] if x)
    st = (e.get("series_ticker") or "").lower()
    return NormEvent(
        platform="kalshi",
        event_id=f"kalshi:event:{e['event_ticker']}",
        title=e.get("title") or "",
        url=f"https://kalshi.com/markets/{st}" if st else None,
        head_extra=head_extra,
        mutually_exclusive=bool(e.get("mutually_exclusive")),
        markets=[normalize_market(m) for m in e.get("markets") or []],
    )


@dataclass
class KalshiDiscovery:
    series: dict[str, dict[str, Any]] = field(default_factory=dict)
    series_at: float = 0.0
    last_full_scan: float = 0.0

    async def _series(self, http: HttpClient) -> dict[str, dict[str, Any]]:
        if not self.series or time.monotonic() - self.series_at > 6 * 3600:
            r = await http.get(f"{BASE}/series", timeout=120)
            self.series = {s["ticker"]: s for s in r.json().get("series") or []}
            self.series_at = time.monotonic()
        return self.series

    async def _events(self, http: HttpClient, partial_ok: bool = False, **params: Any) -> list[dict[str, Any]]:
        """All open events (paged). partial_ok: if a page still fails after retries, return what was fetched."""
        out: list[dict[str, Any]] = []
        cursor = ""
        while True:
            q = {"status": "open", "with_nested_markets": "true", "limit": 200, **params}
            if cursor:
                q["cursor"] = cursor
            try:
                d = (await http.get(f"{BASE}/events", params=q, timeout=60)).json()
            except Exception as exc:
                if partial_ok and out:
                    log.warning("kalshi scan stopped after %d events (%s); using them, rest next run", len(out), exc)
                    return out
                raise
            out.extend(d.get("events") or [])
            cursor = d.get("cursor") or ""
            if not cursor:
                return out

    async def run(self, conn: sqlite3.Connection, http: HttpClient, force_full: bool = False) -> int:
        rules = load_market_rules()
        kcfg = rules.get("kalshi") or {}
        matchers = all_matchers()
        sector = sector_matcher(rules.get("sector_keywords") or [])
        try:
            series = await self._series(http)
            wanted = [tk for tk, s in series.items()
                      if any(m(f"{s.get('title') or ''} {' '.join(s.get('tags') or [])}") for m in matchers.values())]
            events: dict[str, dict[str, Any]] = {}
            failed: list[str] = []
            for tk in wanted:
                try:
                    for e in await self._events(http, series_ticker=tk):
                        events[e["event_ticker"]] = e
                except Exception as exc:  # one series (e.g. rate-limited) must not abort the run; retried next run
                    log.warning("kalshi series %s skipped: %s", tk, exc)
                    failed.append(tk)
            if failed and len(failed) == len(wanted):
                raise RuntimeError(f"all {len(failed)} matching series failed")
            full_due = force_full or time.monotonic() - self.last_full_scan > float(kcfg.get("full_scan_hours", 6)) * 3600
            if full_due:
                t0 = time.monotonic()
                for e in await self._events(http, partial_ok=True):
                    events.setdefault(e["event_ticker"], e)
                self.last_full_scan = time.monotonic()
                log.info("kalshi full scan: %d open events in %.0fs", len(events), time.monotonic() - t0)
        except Exception as exc:
            log.error("kalshi discovery failed: %s", exc)
            health.record_error(conn, SOURCE, exc)
            return 0
        now = now_iso()
        seen: set[str] = set()
        linked = 0
        touched: set[str] = set()
        for raw in events.values():
            ev = normalize_event(raw, series.get(raw.get("series_ticker") or ""))
            is_sector = bool(sector(f"{ev.title} {ev.head_extra}"))
            decisions = apply_overrides(ev, classify_event(ev, matchers) or (sector_links(ev) if is_sector else []))
            if prune_links(conn, ev, decisions):
                touched.update(matchers)
            if not decisions and not is_sector:
                continue
            store_event(conn, ev, decisions, now)
            if is_sector and not any(d.classified_by != "sector" for d in decisions):
                conn.execute("UPDATE markets SET raw_json=json_set(COALESCE(raw_json,'{}'), '$.sector', 1) "
                             "WHERE event_id=?", (ev.event_id,))
            seen.update(m.market_id for m in ev.markets)
            linked += sum(1 for d in decisions if not d.excluded)
            touched.update(d.ticker for d in decisions)
        closed = mark_unseen_closed(conn, "kalshi", seen, to_iso(utcnow() - timedelta(hours=1)))
        bump_market_versions(conn, touched)
        conn.commit()
        health.record_ok(conn, SOURCE, linked, expect_rows=True,
                         detail=f"{len(wanted)} series, {len(events)} events checked, {linked} active links")
        log.info("kalshi: %d matching series, %d events checked, %d links, %d closed", len(wanted), len(events), linked, closed)
        return linked
