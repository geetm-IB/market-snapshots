"""Polymarket discovery (Gamma API, public, no key).

1. /public-search for every ticker keyword (+ sector keywords), active events only, a few pages each.
   Search is fuzzy ("LITE" returns 58 unrelated events), so our own matcher decides.
2. /events?id=..&id=.. to get full events with every market (search results omit volume/liquidity).
3. Normalize, classify, apply overrides, store; initial price tick from bestBid/bestAsk.
"""
from __future__ import annotations

import json
import logging
import sqlite3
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
    num,
    prune_links,
    sector_links,
    sector_matcher,
    store_event,
)
from common.config import load_market_rules, load_tickers
from common.http import HttpClient
from common.timeutil import now_iso, parse_iso, to_iso, utcnow

log = logging.getLogger(__name__)
SOURCE = "polymarket_discovery"
GAMMA = "https://gamma-api.polymarket.com"


def _iso(v: Any) -> str | None:
    if not v:
        return None
    try:
        return to_iso(parse_iso(str(v)))
    except ValueError:
        return None


def _jlist(v: Any) -> list[Any]:
    if isinstance(v, list):
        return v
    try:
        out = json.loads(v or "[]")
        return out if isinstance(out, list) else []
    except (TypeError, ValueError):
        return []


def normalize_event(e: dict[str, Any]) -> NormEvent:
    markets = []
    for m in e.get("markets") or []:
        outcomes = [str(x) for x in _jlist(m.get("outcomes"))]
        tokens = [str(x) for x in _jlist(m.get("clobTokenIds"))]
        prices = [num(x) for x in _jlist(m.get("outcomePrices"))]
        yes_i = next((i for i, o in enumerate(outcomes) if o.lower() == "yes"), 0)
        no_i = 1 - yes_i if len(tokens) == 2 else None
        status = "active"
        if m.get("closed") or e.get("closed"):
            status = "resolved" if (m.get("umaResolutionStatus") or "").lower() == "resolved" else "closed"
        elif m.get("archived") or not m.get("active", True):
            status = "closed"
        price_now = prices[yes_i] if yes_i < len(prices) else None
        change = num(m.get("oneDayPriceChange"))
        cond = m.get("conditionId") or str(m.get("id"))
        markets.append(NormMarket(
            market_id=f"polymarket:{cond}",
            platform_market_id=str(m.get("id")),
            question=m.get("question") or e.get("title") or "",
            outcome_label=m.get("groupItemTitle") or None,
            condition_id=m.get("conditionId"),
            yes_token_id=tokens[yes_i] if yes_i < len(tokens) else None,
            no_token_id=tokens[no_i] if no_i is not None and no_i < len(tokens) else None,
            outcome_yes=outcomes[yes_i] if yes_i < len(outcomes) else "Yes",
            rules=m.get("description"),
            close_time=_iso(m.get("endDate") or e.get("endDate")),
            status=status,
            best_bid=num(m.get("bestBid")),
            best_ask=num(m.get("bestAsk")),
            last_trade=num(m.get("lastTradePrice")),
            # Gamma omits volume24hr when it is zero
            volume_24h=num(m.get("volume24hr")) if m.get("volume24hr") is not None else (num(m.get("volume24hrClob")) or 0.0),
            liquidity=num(m.get("liquidityNum")) if m.get("liquidityNum") is not None else num(m.get("liquidity")),
            ref_price_24h=(price_now - change) if (price_now is not None and change is not None) else None,
            opened_at=_iso(m.get("startDate") or m.get("acceptingOrdersTimestamp") or m.get("createdAt")),
            raw={k: m.get(k) for k in ("id", "slug", "negRisk", "groupItemThreshold", "endDate", "acceptingOrders")},
        ))
    return NormEvent(
        platform="polymarket",
        event_id=f"polymarket:event:{e.get('id')}",
        title=e.get("title") or "",
        url=f"https://polymarket.com/event/{e['slug']}" if e.get("slug") else None,
        description=e.get("description") or "",
        mutually_exclusive=bool(e.get("negRisk")),
        markets=markets,
    )


async def search_event_ids(http: HttpClient, queries: list[str], max_pages: int) -> set[str]:
    ids: set[str] = set()
    for q in queries:
        for page in range(1, max_pages + 1):
            r = await http.get(f"{GAMMA}/public-search", params={
                "q": q, "limit_per_type": 50, "page": page, "events_status": "active",
                "search_profiles": "false", "search_tags": "false"})
            d = r.json()
            ids.update(str(e["id"]) for e in d.get("events") or [] if e.get("id") is not None)
            if not (d.get("pagination") or {}).get("hasMore"):
                break
    return ids


async def fetch_events(http: HttpClient, ids: list[str], chunk: int = 20) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for i in range(0, len(ids), chunk):
        part = ids[i:i + chunk]
        r = await http.get(f"{GAMMA}/events", params=[("id", x) for x in part] + [("limit", str(len(part)))])
        out.extend(r.json() or [])
    return out


async def run(conn: sqlite3.Connection, http: HttpClient) -> int:
    rules = load_market_rules()
    max_pages = int((rules.get("polymarket") or {}).get("max_search_pages", 5))
    queries = sorted({k for t in load_tickers() for k in (*t.keywords, *t.keywords_cs)} | set(rules.get("sector_keywords") or []))
    try:
        ids = await search_event_ids(http, queries, max_pages)
        events = await fetch_events(http, sorted(ids))
    except Exception as exc:
        log.error("polymarket discovery failed: %s", exc)
        health.record_error(conn, SOURCE, exc)
        return 0
    matchers = all_matchers()
    sector = sector_matcher(rules.get("sector_keywords") or [])
    now = now_iso()
    seen: set[str] = set()
    linked = 0
    touched: set[str] = set()
    for raw in events:
        ev = normalize_event(raw)
        is_sector = bool(sector(f"{ev.title} {ev.description}"))
        decisions = apply_overrides(ev, classify_event(ev, matchers) or (sector_links(ev) if is_sector else []))
        if prune_links(conn, ev, decisions):
            touched.update(t.id for t in load_tickers())
        if not decisions and not is_sector:
            continue
        store_event(conn, ev, decisions, now)
        if is_sector and not any(d.classified_by != "sector" for d in decisions):
            conn.execute("UPDATE markets SET raw_json=json_set(COALESCE(raw_json,'{}'), '$.sector', 1) "
                         "WHERE event_id=?", (ev.event_id,))
        seen.update(m.market_id for m in ev.markets)
        linked += sum(1 for d in decisions if not d.excluded)
        touched.update(d.ticker for d in decisions)
    closed = mark_unseen_closed(conn, "polymarket", seen, to_iso(utcnow() - timedelta(hours=1)))
    bump_market_versions(conn, touched)
    conn.commit()
    health.record_ok(conn, SOURCE, linked, expect_rows=True,
                     detail=f"{len(events)} events searched, {linked} active links, {closed} closed")
    log.info("polymarket: %d events, %d links (not excluded), %d marked closed", len(events), linked, closed)
    return linked
