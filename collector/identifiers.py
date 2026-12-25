"""Mirror config/tickers.yaml into the DB and resolve external identifiers.

* SEC CIK: https://www.sec.gov/files/company_tickers.json  (needs SEC_USER_AGENT)
* DART corp_code: https://opendart.fss.or.kr/api/corpCode.xml (zip; needs OPENDART_API_KEY)
"""
from __future__ import annotations

import io
import json
import logging
import sqlite3
import zipfile
from dataclasses import asdict
from xml.etree import ElementTree

from collector import health
from common.config import load_tickers
from common.http import HttpClient
from common.settings import Settings
from common.timeutil import now_iso
from db.db import upsert

log = logging.getLogger(__name__)

SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
DART_CORPCODE_URL = "https://opendart.fss.or.kr/api/corpCode.xml"


def sync_config(conn: sqlite3.Connection) -> None:
    """Write tickers + listings from YAML. Keeps already-resolved identifiers."""
    now = now_iso()
    for order, t in enumerate(load_tickers()):
        upsert(conn, "tickers", {
            "ticker": t.id, "tab_label": t.tab_label, "display_name": t.display_name, "sort_order": order,
            "twse_code": t.twse_code, "afm_issuer": t.afm_issuer, "news_folder": t.news_folder,
            "config_json": json.dumps(asdict(t), ensure_ascii=False), "updated_at": now,
        }, ["ticker"])
        for lst in (*t.listings, *t.watch):
            upsert(conn, "listings", {
                "symbol": lst.symbol, "ticker": t.id, "exchange": lst.exchange, "currency": lst.currency,
                "role": lst.role, "display_name": lst.display_name or t.display_name, "fx_pair": lst.fx,
                "updated_at": now,
            }, ["symbol"])
    conn.commit()


def parse_sec_company_tickers(payload: dict) -> dict[str, str]:
    """{"0": {"cik_str": 1045810, "ticker": "NVDA", "title": "..."}, ...} -> {"NVDA": "0001045810"}"""
    out: dict[str, str] = {}
    for row in payload.values():
        out[str(row["ticker"]).upper()] = f"{int(row['cik_str']):010d}"
    return out


def parse_dart_corpcode_zip(blob: bytes) -> dict[str, str]:
    """corpCode.xml zip -> {stock_code: corp_code} for listed companies."""
    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
        name = next(n for n in zf.namelist() if n.lower().endswith(".xml"))
        root = ElementTree.fromstring(zf.read(name))
    out: dict[str, str] = {}
    for item in root.iter("list"):
        stock = (item.findtext("stock_code") or "").strip()
        corp = (item.findtext("corp_code") or "").strip()
        if stock and corp:
            out[stock] = corp
    return out


async def resolve_sec_ciks(conn: sqlite3.Connection, http: HttpClient, settings: Settings) -> int:
    source = "sec_company_tickers"
    if not settings.sec_user_agent:
        health.record_disabled(conn, source, "add SEC_USER_AGENT")
        return 0
    try:
        resp = await http.get(SEC_TICKERS_URL, headers={"User-Agent": settings.sec_user_agent})
        mapping = parse_sec_company_tickers(resp.json())
    except Exception as exc:  # degrade: keep any CIKs cached from an earlier run
        log.error("SEC company_tickers lookup failed: %s", exc)
        health.record_error(conn, source, exc)
        return 0
    found = 0
    for t in load_tickers():
        for sym in t.sec_symbols:
            cik = mapping.get(sym.upper())
            if cik:
                conn.execute("UPDATE listings SET sec_cik=? WHERE symbol=?", (cik, sym))
                found += 1
            else:
                log.warning("no SEC CIK found for %s", sym)
    conn.commit()
    health.record_ok(conn, source, found, expect_rows=True)
    return found


async def resolve_dart_corp_codes(conn: sqlite3.Connection, http: HttpClient, settings: Settings) -> int:
    source = "dart_corpcode"
    if not settings.opendart_api_key:
        health.record_disabled(conn, source, "add OPENDART_API_KEY")
        return 0
    try:
        resp = await http.get(DART_CORPCODE_URL, params={"crtfc_key": settings.opendart_api_key})
        if not resp.content.startswith(b"PK"):  # DART returns an XML/JSON error body instead of a zip
            raise RuntimeError(f"unexpected corpCode response: {resp.text[:200]}")
        mapping = parse_dart_corpcode_zip(resp.content)
    except Exception as exc:
        log.error("DART corpCode lookup failed: %s", exc)
        health.record_error(conn, source, exc)
        return 0
    found = 0
    for t in load_tickers():
        if t.dart_stock_code and (code := mapping.get(t.dart_stock_code)):
            conn.execute("UPDATE tickers SET dart_corp_code=? WHERE ticker=?", (code, t.id))
            found += 1
    conn.commit()
    health.record_ok(conn, source, found, expect_rows=True)
    return found
