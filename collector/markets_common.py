"""Platform-neutral market model, keyword matching, classification and DB upserts (§3.1).

Classification (simple keyword rules; editable patterns in config/market_rules.yaml):
  relevance  direct    the company is named in the event title (all the event's markets are linked)
                       or in an outcome's question (only that market is linked)
             indirect  the company is only named in the description / rules text
  kind       price_level    the question is about the share price / market cap itself (circular for the scenario)
             multi_outcome  one of several mutually exclusive outcomes (Polymarket negRisk, Kalshi mutually_exclusive)
             binary_event   everything else (incl. "by <date>" ladders and KPI "above X" ladders)
  price_level_type  cdf_above | cdf_below | bucket | touch_up | touch_down | updown | mcap | rank   (strike in USD)
Overrides (config/market_overrides.yaml) apply last and win.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from common.config import TickerConfig, load_market_overrides, load_market_rules, load_tickers
from common.timeutil import now_iso
from db.db import bump_version, upsert

log = logging.getLogger(__name__)


@dataclass
class NormMarket:
    market_id: str                 # polymarket:<conditionId> | kalshi:<ticker>
    platform_market_id: str
    question: str
    outcome_label: str | None = None
    condition_id: str | None = None
    yes_token_id: str | None = None
    no_token_id: str | None = None
    outcome_yes: str | None = "Yes"
    rules: str | None = None
    close_time: str | None = None   # UTC ISO
    status: str = "active"          # active | closed | resolved
    best_bid: float | None = None
    best_ask: float | None = None
    last_trade: float | None = None
    volume_24h: float | None = None
    liquidity: float | None = None
    open_interest: float | None = None
    ref_price_24h: float | None = None
    opened_at: str | None = None    # UTC ISO, when the market started trading
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class NormEvent:
    platform: str
    event_id: str                  # polymarket:event:<id> | kalshi:event:<event_ticker>
    title: str
    url: str | None
    head_extra: str = ""           # Kalshi series title, sub-title and tags
    description: str = ""
    mutually_exclusive: bool = False
    markets: list[NormMarket] = field(default_factory=list)


@dataclass(frozen=True)
class LinkDecision:
    market_id: str
    ticker: str
    relevance: str
    kind: str
    excluded: bool
    reason: str | None
    matched_on: str
    classified_by: str = "rule"
    grp: str | None = None
    importance: str = "normal"          # high | normal | low
    importance_reason: str | None = None


# ---------------- keyword matching ----------------

def build_matcher(t: TickerConfig) -> Callable[..., set[str]]:
    """match(text, description=False) -> matched keywords.
    Pure-number keywords ("2330", "000660") never match description/rules text (prices, index levels) and
    never match inside larger numbers ("2,330.00")."""
    ci = [re.escape(k) for k in t.keywords]
    cs_words = [re.escape(k) for k in t.keywords_cs if not k.isdigit()]
    cs_nums = [re.escape(k) for k in t.keywords_cs if k.isdigit()]
    a = re.compile(r"(?<![\w])(" + "|".join(ci) + r")(?![\w])", re.I) if ci else None
    b = re.compile(r"(?<![\w$.])(" + "|".join(cs_words) + r")(?![\w])") if cs_words else None
    n = re.compile(r"(?<![\w$.,])(" + "|".join(cs_nums) + r")(?![\w,]|\.\d)") if cs_nums else None
    ex = [re.compile(re.escape(x), re.I) for x in t.exclude]

    def match(text: str, description: bool = False) -> set[str]:
        if not text or any(e.search(text) for e in ex):
            return set()
        found: set[str] = set()
        for rx in (a, b) if description else (a, b, n):
            if rx:
                found.update(m.group(1) for m in rx.finditer(text))
        return found

    return match


def sector_matcher(keywords: Iterable[str]) -> Callable[[str], set[str]]:
    kws = list(keywords)
    if not kws:
        return lambda _t: set()
    rx = re.compile(r"(?<![\w])(" + "|".join(re.escape(k) for k in kws) + r")s?(?![\w])", re.I)
    return lambda text: {m.group(1).lower() for m in rx.finditer(text or "")}


def all_matchers() -> dict[str, Callable[..., set[str]]]:
    return {t.id: build_matcher(t) for t in load_tickers()}


# ---------------- price-level parsing ----------------

_NUM = r"\$\s?([0-9][0-9,]*(?:\.[0-9]+)?)\s*([kKmMbBtT])?"
_MULT = {"k": 1e3, "m": 1e6, "b": 1e9, "t": 1e12}
_TOUCH_UP = re.compile(r"\bhit\s*\(high\)|\breach(es)?\b|↑", re.I)
_TOUCH_DOWN = re.compile(r"\bhit\s*\(low\)|\bdip(s)? to\b|\bfall(s)? to\b|↓", re.I)
_CDF_ABOVE = re.compile(r"\b(close[sd]?|finish(es)?|settle[sd]?|end(s)?)\b[^?$]{0,60}?\b(at or\s+)?above\b", re.I)
_CDF_BELOW = re.compile(r"\b(close[sd]?|finish(es)?|settle[sd]?|end(s)?)\b[^?$]{0,60}?\bbelow\b", re.I)
_BUCKET = re.compile(r"\b(close[sd]?|finish(es)?|settle[sd]?)\s+(at|between)\b[^?]{0,20}\$", re.I)
_UPDOWN = re.compile(r"\bup or down\b", re.I)
_MCAP = re.compile(r"market cap(italization)?\b", re.I)
_RANK = re.compile(r"\blargest compan(y|ies)\b|\b(second|third|2nd|3rd)[- ]largest\b", re.I)
_PRICE_WORDS = re.compile(r"\b(stock|share) price\b|\bprice of\b.*\b(stock|shares)\b", re.I)


def _money(text: str) -> float | None:
    m = re.search(_NUM, text)
    if not m:
        return None
    v = float(m.group(1).replace(",", ""))
    return v * _MULT.get((m.group(2) or "").lower(), 1.0)


def price_level_info(question: str, outcome_label: str | None, event_title: str) -> tuple[str, float | None] | None:
    """Return (price_level_type, strike_usd) if this market is about the price itself, else None."""
    q = f"{question} {outcome_label or ''}"
    both = f"{q} {event_title}"
    if _RANK.search(both):
        return "rank", None
    if _MCAP.search(both):
        return "mcap", _money(q)
    if _UPDOWN.search(both):
        return "updown", None
    if _BUCKET.search(q):
        return "bucket", _money(q)   # one price range of a distribution ("close at $105-$110")
    if _TOUCH_UP.search(q) and _money(q) is not None:
        return "touch_up", _money(q)
    if _TOUCH_DOWN.search(q) and _money(q) is not None:
        return "touch_down", _money(q)
    if _CDF_ABOVE.search(q):
        strike = _money(q) if _money(q) is not None else _money(event_title)
        # "close above X by <date>" (any close before a date) is a touch-type question, not a CDF at expiry
        kind = "touch_up" if re.search(r"\bby\s+\w+\s+\d", q) else "cdf_above"
        return kind, strike
    if _CDF_BELOW.search(q):
        return "cdf_below", _money(q)
    if _PRICE_WORDS.search(q):
        return "cdf_above", _money(q)
    return None


# ---------------- classification ----------------

@dataclass(frozen=True)
class Rules:
    exclude_any: list[tuple[re.Pattern[str], str]]
    exclude_not_head: list[tuple[re.Pattern[str], str]]
    exclusions_apply_to: frozenset[str]
    low: list[tuple[re.Pattern[str], str]]
    high: list[tuple[re.Pattern[str], str]]


def _rules() -> Rules:
    r = load_market_rules()

    def comp(items: Any) -> list[tuple[re.Pattern[str], str]]:
        return [(re.compile(i["pattern"], re.I), i["reason"]) for i in items or []]

    imp = r.get("importance") or {}
    return Rules(comp(r.get("exclude_any")), comp(r.get("exclude_if_not_head")),
                 frozenset(r.get("exclusions_apply_to") or []), comp(imp.get("low")), comp(imp.get("high")))


def importance_of(text: str, rules: Rules) -> tuple[str, str | None]:
    for rx, why in rules.low:
        if rx.search(text):
            return "low", why
    for rx, why in rules.high:
        if rx.search(text):
            return "high", why
    return "normal", None


def classify_event(ev: NormEvent, matchers: dict[str, Callable[..., set[str]]] | None = None) -> list[LinkDecision]:
    """Rule-based links for one event (before overrides)."""
    matchers = matchers or all_matchers()
    rules = _rules()
    out: list[LinkDecision] = []
    multi = ev.mutually_exclusive and len(ev.markets) > 1
    for ticker, match in matchers.items():
        head = match(f"{ev.title} {ev.head_extra}")
        targets: list[tuple[NormMarket, str, set[str]]] = []
        if head:
            targets = [(m, "direct", head) for m in ev.markets]
        else:
            for m in ev.markets:
                hit = match(f"{m.question} {m.outcome_label or ''}")
                if hit:
                    targets.append((m, "direct", hit))
            if not targets:
                desc_hit = match(ev.description, description=True) or set().union(
                    *(match(m.rules or "", description=True) for m in ev.markets))
                if desc_hit:
                    targets = [(m, "indirect", desc_hit) for m in ev.markets]
        for m, relevance, hit in targets:
            noise = next((why for rx, why in rules.exclude_any if rx.search(ev.title)), None)
            if noise is None and not head:
                noise = next((why for rx, why in rules.exclude_not_head if rx.search(ev.title)), None)
            pl = price_level_info(m.question, m.outcome_label, ev.title)
            kind = "price_level" if pl else ("multi_outcome" if multi else "binary_event")
            importance, imp_reason = importance_of(f"{ev.title} {m.question}", rules)
            excluded = noise is not None and ticker in rules.exclusions_apply_to
            if noise is not None and not excluded:   # kept on this tab, but flagged
                importance, imp_reason = "low", noise
            out.append(LinkDecision(m.market_id, ticker, relevance, kind, excluded, noise if excluded else None,
                                    ", ".join(sorted(hit)), importance=importance, importance_reason=imp_reason))
    return out


def sector_links(ev: NormEvent) -> list[LinkDecision]:
    """Links to every tab for a sector-wide question (one that names no tracked company) matching sector_link."""
    cfg = load_market_rules().get("sector_link") or {}
    if not cfg.get("pattern"):
        return []
    hit = re.search(cfg["pattern"], ev.title, re.I)
    if not hit:
        return []
    rules = _rules()
    multi = ev.mutually_exclusive and len(ev.markets) > 1
    out = []
    for m in ev.markets:
        pl = price_level_info(m.question, m.outcome_label, ev.title)
        kind = "price_level" if pl else ("multi_outcome" if multi else "binary_event")
        importance, why = importance_of(f"{ev.title} {m.question}", rules)
        skip = set(cfg.get("skip_tickers") or [])
        out += [LinkDecision(m.market_id, t.id, "indirect", kind, False, None, f"sector: {hit.group(0).lower()}", "sector",
                             cfg.get("group"), importance, why) for t in load_tickers() if t.id not in skip]
    return out


def apply_overrides(ev: NormEvent, decisions: list[LinkDecision], overrides: dict[str, list[dict[str, Any]]] | None = None
                    ) -> list[LinkDecision]:
    ov = overrides if overrides is not None else load_market_overrides()
    by_key = {(d.market_id, d.ticker): d for d in decisions}
    ids_of = {m.market_id for m in ev.markets}

    def targets(o: dict[str, Any]) -> list[str]:
        if o.get("event_id") == ev.event_id:
            return sorted(ids_of)
        return [o["market_id"]] if o.get("market_id") in ids_of else []

    def base(mid: str, ticker: str) -> LinkDecision:
        if (mid, ticker) in by_key:
            return by_key[(mid, ticker)]
        m = next(x for x in ev.markets if x.market_id == mid)
        pl = price_level_info(m.question, m.outcome_label, ev.title)
        kind = "price_level" if pl else ("multi_outcome" if ev.mutually_exclusive and len(ev.markets) > 1 else "binary_event")
        imp, why = importance_of(f"{ev.title} {m.question}", _rules())
        return LinkDecision(mid, ticker, "indirect", kind, False, None, "override", importance=imp, importance_reason=why)

    for o in ov.get("include", []):
        for mid in targets(o):
            d = base(mid, o["ticker"])
            by_key[(mid, o["ticker"])] = LinkDecision(
                mid, o["ticker"], o.get("relevance", d.relevance), o.get("kind", d.kind), False, None,
                d.matched_on, "override", o.get("group", d.grp), o.get("importance", d.importance),
                o.get("importance_reason", "manual override") if "importance" in o else d.importance_reason)
    for o in ov.get("set", []):
        for mid in targets(o):
            if (mid, o["ticker"]) in by_key:
                d = by_key[(mid, o["ticker"])]
                by_key[(mid, o["ticker"])] = LinkDecision(
                    mid, d.ticker, o.get("relevance", d.relevance), o.get("kind", d.kind), d.excluded, d.reason,
                    d.matched_on, "override", o.get("group", d.grp), o.get("importance", d.importance),
                    o.get("importance_reason", "manual override") if "importance" in o else d.importance_reason)
    for o in ov.get("exclude", []):
        for mid in targets(o):
            if (mid, o["ticker"]) in by_key:
                d = by_key[(mid, o["ticker"])]
                by_key[(mid, o["ticker"])] = LinkDecision(
                    mid, d.ticker, d.relevance, d.kind, True, "manual override", d.matched_on, "override", d.grp,
                    d.importance, d.importance_reason)
    return list(by_key.values())


# ---------------- persistence ----------------

def mid_of(bid: float | None, ask: float | None) -> float | None:
    """Bid-ask midpoint. An empty side means no orders there: bid 0 / ask 1."""
    if bid is None and ask is None:
        return None
    b = bid if bid is not None else 0.0
    a = ask if ask is not None else 1.0
    return (b + a) / 2 if a >= b else None


def store_event(conn: sqlite3.Connection, ev: NormEvent, decisions: list[LinkDecision], now: str | None = None) -> None:
    """Upsert every market of the event (siblings too: needed for multi-outcome sums) and its ticker links."""
    now = now or now_iso()
    for m in ev.markets:
        pl = price_level_info(m.question, m.outcome_label, ev.title)
        row = {
            "market_id": m.market_id, "platform": ev.platform, "platform_market_id": m.platform_market_id,
            "condition_id": m.condition_id, "yes_token_id": m.yes_token_id, "no_token_id": m.no_token_id,
            "event_id": ev.event_id, "event_title": ev.title, "question": m.question, "outcome_label": m.outcome_label,
            "rules": (m.rules or "")[:4000] or None, "close_time": m.close_time, "status": m.status, "url": ev.url,
            "price_level_type": pl[0] if pl else None, "strike": pl[1] if pl else None,
            "strike_currency": "USD" if pl and pl[1] is not None else None,
            "mutually_exclusive": int(ev.mutually_exclusive), "volume_24h": m.volume_24h, "liquidity": m.liquidity,
            "open_interest": m.open_interest, "ref_price_24h": m.ref_price_24h, "outcome_yes": m.outcome_yes,
            "opened_at": m.opened_at,
            "first_seen": now, "last_seen": now, "raw_json": json.dumps(m.raw, default=str)[:20000],
        }
        cols = [c for c in row if c != "first_seen"]
        conn.execute(
            f"INSERT INTO markets ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)}) "
            f"ON CONFLICT (market_id) DO UPDATE SET {', '.join(f'{c}=excluded.{c}' for c in cols if c != 'market_id')}",
            list(row.values()),
        )
        if m.best_bid is not None or m.best_ask is not None:
            insert_tick(conn, m.market_id, now, m.best_bid, m.best_ask, m.last_trade, m.volume_24h, m.liquidity,
                        m.open_interest)
    for d in decisions:
        upsert(conn, "market_ticker_links", {
            "market_id": d.market_id, "ticker": d.ticker, "relevance": d.relevance, "kind": d.kind, "grp": d.grp,
            "classified_by": d.classified_by, "matched_on": d.matched_on, "excluded": int(d.excluded),
            "exclude_reason": d.reason, "importance": d.importance, "importance_reason": d.importance_reason,
            "updated_at": now,
        }, ["market_id", "ticker"])


def prune_links(conn: sqlite3.Connection, ev: NormEvent, decisions: list[LinkDecision]) -> int:
    """Delete links of this event's markets that the current rules/overrides no longer produce."""
    keep = {(d.market_id, d.ticker) for d in decisions}
    n = 0
    for m in ev.markets:
        for (ticker,) in conn.execute("SELECT ticker FROM market_ticker_links WHERE market_id=?", (m.market_id,)).fetchall():
            if (m.market_id, ticker) not in keep:
                conn.execute("DELETE FROM market_ticker_links WHERE market_id=? AND ticker=?", (m.market_id, ticker))
                n += 1
    return n


def insert_tick(conn: sqlite3.Connection, market_id: str, ts: str, bid: float | None, ask: float | None,
                last: float | None = None, volume_24h: float | None = None, liquidity: float | None = None,
                open_interest: float | None = None) -> None:
    mid = mid_of(bid, ask)
    spread = (ask - bid) if (bid is not None and ask is not None) else None
    conn.execute(
        "INSERT INTO price_ticks(market_id, ts, best_bid, best_ask, mid, spread, last_trade, volume_24h, liquidity, "
        "open_interest) VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT (market_id, ts) DO NOTHING",
        (market_id, ts, bid, ask, mid, spread, last, volume_24h, liquidity, open_interest),
    )


def mark_unseen_closed(conn: sqlite3.Connection, platform: str, seen: set[str], close_grace_iso: str) -> int:
    """Markets of this platform not returned by discovery and past their close time -> closed (history kept)."""
    rows = conn.execute(
        "SELECT market_id FROM markets WHERE platform=? AND status='active' AND close_time IS NOT NULL AND close_time < ?",
        (platform, close_grace_iso),
    ).fetchall()
    n = 0
    for (mid,) in rows:
        if mid not in seen:
            conn.execute("UPDATE markets SET status='closed' WHERE market_id=?", (mid,))
            n += 1
    return n


def bump_market_versions(conn: sqlite3.Connection, tickers: Iterable[str]) -> None:
    for t in set(tickers):
        bump_version(conn, "markets", t)
    bump_version(conn, "markets")


def num(v: Any) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x
