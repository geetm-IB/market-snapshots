"""3- and 6-month prediction-market changes and what they did to the share price (Prediction markets table).

History (one value per day):
  Polymarket  data-api.polymarket.com/v2/prices-history?tokenId=<YES token>&start&end&bucketSeconds=86400
              (the old CLOB endpoint is retired; at most 15 days per request)
  Kalshi      /series/{series}/markets/{ticker}/candlesticks?period_interval=1440  (daily bid/ask close -> midpoint)
  Shares      yfinance daily closes of the tab's main listing (MRVL + LITE: the company the market is about)
First run fills up to ~6 months (markets younger than that from their start); later runs only add recent days.

Per (market, tab), recomputed each run:
  chg_3m / chg_6m   midpoint now minus the midpoint ~91 / ~182 days ago (or at the market's first day, if younger)
  stock_3m / _6m    share price change over the same window
  corr              correlation of the market's daily moves with the share's daily returns (last 6 months, aligned to
                    trading days; weekend market moves count toward the next trading day); only with 30+ days
  react_up / _down  average share return (that day + next) on days the market rose / fell 10+ points
"""
from __future__ import annotations

import asyncio
import itertools
import logging
import math
import sqlite3
import statistics
from datetime import UTC, date, datetime, timedelta
from typing import Any

from collector import health
from common.config import load_tickers
from common.timeutil import now_iso, utcnow
from db.db import bump_version

log = logging.getLogger(__name__)
SOURCE = "market_history"
PM_HISTORY = "https://data-api.polymarket.com/v2/prices-history"
KALSHI = "https://external-api.kalshi.com/trade-api/v2"
DAYS_BACK = 190
JUMP = 0.10
MIN_DAYS_CORR = 30


# ---------------- pure computation ----------------

def _at_or_before(series: list[tuple[date, float]], d: date) -> float | None:
    v = None
    for day, p in series:
        if day > d:
            break
        v = p
    return v


def window_change(series: list[tuple[date, float]], now_price: float | None, today: date, days: int
                  ) -> tuple[date | None, float | None]:
    """(window start, change in points). Younger market: from its first day."""
    if not series or now_price is None:
        return None, None
    target = today - timedelta(days=days)
    start = target if series[0][0] <= target else series[0][0]
    p0 = _at_or_before(series, start)
    return (start, now_price - p0) if p0 is not None else (None, None)


def stock_change(stock: list[tuple[date, float]], start: date | None) -> float | None:
    if not stock or start is None:
        return None
    s0 = _at_or_before(stock, start) or (stock[0][1] if stock[0][0] > start else None)
    return stock[-1][1] / s0 - 1 if s0 else None


def aligned_moves(series: list[tuple[date, float]], stock: list[tuple[date, float]], since: date
                  ) -> list[tuple[date, float, float]]:
    """[(trading day, market change since the previous trading day, share return)] from `since`."""
    out = []
    for (d0, c0), (d1, c1) in itertools.pairwise(stock):
        if d1 < since:
            continue
        p0, p1 = _at_or_before(series, d0), _at_or_before(series, d1)
        if p0 is None or p1 is None or c0 <= 0:
            continue
        out.append((d1, p1 - p0, c1 / c0 - 1))
    return out


def correlation(moves: list[tuple[date, float, float]]) -> tuple[float | None, int]:
    xs = [m for _, m, _ in moves]
    ys = [r for _, _, r in moves]
    n = len(moves)
    if n < MIN_DAYS_CORR or len(set(xs)) < 3:
        return None, n
    try:
        return statistics.correlation(xs, ys), n
    except statistics.StatisticsError:
        return None, n


def jump_reactions(moves: list[tuple[date, float, float]]) -> tuple[int, int, float | None, float | None]:
    """(# up jumps, # down jumps, avg share return that day + next day after up jumps, after down jumps)."""
    up, down = [], []
    for i, (_, dm, r) in enumerate(moves):
        if abs(dm) < JUMP:
            continue
        nxt = moves[i + 1][2] if i + 1 < len(moves) else 0.0
        (up if dm > 0 else down).append((1 + r) * (1 + nxt) - 1)
    avg = lambda xs: sum(xs) / len(xs) if xs else None  # noqa: E731
    return len(up), len(down), avg(up), avg(down)


def impact(series: list[tuple[date, float]], now_price: float | None, stock: list[tuple[date, float]], today: date
           ) -> dict[str, Any]:
    s3, c3 = window_change(series, now_price, today, 91)
    s6, c6 = window_change(series, now_price, today, 182)
    moves = aligned_moves(series, stock, today - timedelta(days=182))
    corr, n = correlation(moves)
    ju, jd, ru, rd = jump_reactions(moves)
    return {"since_3m": s3.isoformat() if s3 else None, "chg_3m": c3, "stock_3m": stock_change(stock, s3),
            "since_6m": s6.isoformat() if s6 else None, "chg_6m": c6, "stock_6m": stock_change(stock, s6),
            "corr": corr, "n_days": n, "jumps_up": ju, "jumps_down": jd, "react_up": ru, "react_down": rd}


# ---------------- fetching ----------------

def _day(ts: int | float) -> date:
    return datetime.fromtimestamp(ts, UTC).date()


async def pm_history(http, token: str, start: date, end: date) -> list[tuple[date, float]]:
    out: dict[date, float] = {}
    s = start
    while s <= end:
        e = min(s + timedelta(days=14), end + timedelta(days=1))
        r = await http.get(PM_HISTORY, params={"tokenId": token, "bucketSeconds": 86400,
                                               "start": int(datetime(s.year, s.month, s.day, tzinfo=UTC).timestamp()),
                                               "end": int(datetime(e.year, e.month, e.day, tzinfo=UTC).timestamp())})
        for pt in (r.json().get("data") or r.json().get("history") or []):
            if pt.get("price") is not None:
                out[_day(pt["timestamp"] if "timestamp" in pt else pt["t"])] = float(pt["price"])
        s = e
    return sorted(out.items())


async def kalshi_history(http, ticker: str, start: date, end: date) -> list[tuple[date, float]]:
    series = ticker.split("-")[0]
    r = await http.get(f"{KALSHI}/series/{series}/markets/{ticker}/candlesticks", params={
        "start_ts": int(datetime(start.year, start.month, start.day, tzinfo=UTC).timestamp()),
        "end_ts": int(datetime(end.year, end.month, end.day, 23, 59, tzinfo=UTC).timestamp()),
        "period_interval": 1440})
    out = []
    for c in r.json().get("candlesticks") or []:
        bid = _f((c.get("yes_bid") or {}).get("close_dollars"))
        ask = _f((c.get("yes_ask") or {}).get("close_dollars"))
        px = (bid + ask) / 2 if bid and ask and 0 < bid <= ask < 1 else _f((c.get("price") or {}).get("close_dollars"))
        if px is not None:
            out.append((_day(c["end_period_ts"] - 1), px))
    return out


def _f(v: Any) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(x) else x


def fetch_stock(symbol: str) -> list[tuple[date, float]]:
    import yfinance as yf
    h = yf.Ticker(symbol).history(period="1y", interval="1d", auto_adjust=False, raise_errors=True)
    return [(ix.date(), float(r["Close"])) for ix, r in h.iterrows() if not math.isnan(r["Close"])]


def stock_symbol(t, matched_on: str | None) -> str:
    """The share a market is compared with: the tab's main listing; MRVL + LITE by the company the market is about."""
    prim = [x for x in t.listings if x.role == "primary"]
    if len(prim) > 1 and matched_on:
        for x in prim:
            if x.symbol.lower() in matched_on.lower() or (x.display_name or "").split()[0].lower() in matched_on.lower():
                return x.symbol
        if "lumentum" in matched_on.lower():
            return next((x.symbol for x in prim if x.symbol == "LITE"), prim[0].symbol)
    return prim[0].symbol


# ---------------- job ----------------

async def run(conn: sqlite3.Connection, http, max_markets: int | None = None) -> int:
    today = utcnow().date()
    errors: list[str] = []
    tickers = {t.id: t for t in load_tickers()}
    # 1. share prices
    for sym in sorted({x.symbol for t in tickers.values() for x in t.listings if x.role == "primary"}):
        try:
            yf_sym = next(x.yf for t in tickers.values() for x in t.listings if x.symbol == sym)
            rows = await asyncio.to_thread(fetch_stock, yf_sym)
            conn.executemany("INSERT INTO stock_daily(symbol, day, close) VALUES (?,?,?) ON CONFLICT (symbol, day) "
                             "DO UPDATE SET close=excluded.close", [(sym, d.isoformat(), c) for d, c in rows])
            conn.commit()      # never hold the database while waiting on the network
        except Exception as exc:
            errors.append(f"{sym}: {exc}")
    conn.commit()
    # 2. market history (active, linked, not excluded)
    markets = conn.execute("""SELECT DISTINCT m.market_id, m.platform, m.platform_market_id, m.yes_token_id, m.opened_at,
                                     (SELECT MIN(day) FROM market_daily d WHERE d.market_id = m.market_id) first,
                                     (SELECT MAX(day) FROM market_daily d WHERE d.market_id = m.market_id) last
                              FROM markets m JOIN market_ticker_links l ON l.market_id = m.market_id
                              WHERE m.status = 'active' AND l.excluded = 0""").fetchall()
    fetched = 0
    for m in markets[:max_markets] if max_markets else markets:
        opened = (m["opened_at"] or "")[:10]          # unknown start: ask for the whole window (APIs return what exists)
        start = today - timedelta(days=DAYS_BACK)
        if opened and date.fromisoformat(opened) > start:
            start = date.fromisoformat(opened)
        # incremental once the stored history reaches back to the wanted start; otherwise (re)fill the whole window
        if m["last"] and m["first"] and date.fromisoformat(m["first"]) <= start + timedelta(days=3):
            start = max(start, date.fromisoformat(m["last"]) - timedelta(days=2))
        try:
            if m["platform"] == "polymarket" and m["yes_token_id"]:
                pts = await pm_history(http, m["yes_token_id"], start, today)
            elif m["platform"] == "kalshi":
                pts = await kalshi_history(http, m["platform_market_id"], start, today)
            else:
                continue
            conn.executemany("INSERT INTO market_daily(market_id, day, price) VALUES (?,?,?) ON CONFLICT (market_id, day) "
                             "DO UPDATE SET price=excluded.price", [(m["market_id"], d.isoformat(), p) for d, p in pts])
            conn.commit()      # per market: the next one waits on the network (Kalshi can take a minute)
            fetched += 1
        except Exception as exc:  # one market must not stop the others
            errors.append(f"{m['market_id']}: {exc}")
    conn.commit()
    # 3. impact per (market, tab)
    stock: dict[str, list[tuple[date, float]]] = {}
    for sym, day, close in conn.execute("SELECT symbol, day, close FROM stock_daily ORDER BY symbol, day"):
        stock.setdefault(sym, []).append((date.fromisoformat(day), close))
    links = conn.execute("""SELECT l.market_id, l.ticker, l.matched_on,
                                   (SELECT mid FROM price_ticks t WHERE t.market_id = l.market_id ORDER BY ts DESC LIMIT 1) now
                            FROM market_ticker_links l JOIN markets m ON m.market_id = l.market_id
                            WHERE m.status = 'active' AND l.excluded = 0""").fetchall()
    now = now_iso()
    n = 0
    for lk in links:
        series = [(date.fromisoformat(d), p) for d, p in conn.execute(
            "SELECT day, price FROM market_daily WHERE market_id=? ORDER BY day", (lk["market_id"],))]
        if not series or lk["ticker"] not in tickers:
            continue
        sym = stock_symbol(tickers[lk["ticker"]], lk["matched_on"])
        res = impact(series, lk["now"] if lk["now"] is not None else series[-1][1], stock.get(sym, []), today)
        conn.execute(
            """INSERT INTO market_impact(market_id, ticker, symbol, since_3m, chg_3m, stock_3m, since_6m, chg_6m, stock_6m,
                                         corr, n_days, jumps_up, jumps_down, react_up, react_down, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT (market_id, ticker) DO UPDATE SET symbol=excluded.symbol,
               since_3m=excluded.since_3m, chg_3m=excluded.chg_3m, stock_3m=excluded.stock_3m, since_6m=excluded.since_6m,
               chg_6m=excluded.chg_6m, stock_6m=excluded.stock_6m, corr=excluded.corr, n_days=excluded.n_days,
               jumps_up=excluded.jumps_up, jumps_down=excluded.jumps_down, react_up=excluded.react_up,
               react_down=excluded.react_down, updated_at=excluded.updated_at""",
            (lk["market_id"], lk["ticker"], sym, res["since_3m"], res["chg_3m"], res["stock_3m"], res["since_6m"],
             res["chg_6m"], res["stock_6m"], res["corr"], res["n_days"], res["jumps_up"], res["jumps_down"],
             res["react_up"], res["react_down"], now))
        n += 1
    for t in tickers:
        bump_version(conn, "markets", t)
    conn.commit()
    detail = f"{fetched} markets updated, {n} impacts computed" + (f"; {len(errors)} errors: {'; '.join(errors)[:300]}" if errors else "")
    if fetched or n:
        health.record_ok(conn, SOURCE, n, detail=detail)
    else:
        health.record_error(conn, SOURCE, detail)
    conn.commit()
    return n
