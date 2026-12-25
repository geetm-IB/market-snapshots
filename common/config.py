"""Typed loaders for config/*.yaml."""
from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

import yaml

from common.settings import ROOT

CONFIG_DIR = ROOT / "config"


@dataclass(frozen=True)
class Listing:
    symbol: str
    yf: str
    exchange: str
    currency: str
    role: str  # primary | secondary
    sec: bool = False
    tz: str = "America/New_York"  # exchange time zone, for display
    fx: str | None = None  # yfinance FX pair to convert to USD, e.g. TWDUSD=X
    display_name: str | None = None


@dataclass(frozen=True)
class TickerConfig:
    id: str
    tab_label: str
    display_name: str
    news_folder: str
    listings: tuple[Listing, ...]
    keywords: tuple[str, ...] = ()
    keywords_cs: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    twse_code: str | None = None
    dart_stock_code: str | None = None
    afm_issuer: str | None = None
    foreign_private_issuer: bool = False
    note: str | None = None
    # Watch-only listings: not in the price header or scenario maths, but SEC filings and trading volume are tracked.
    watch: tuple[Listing, ...] = ()

    @property
    def primary(self) -> Listing:
        """Main US (or only) listing used for scenario maths."""
        return next(lst for lst in self.listings if lst.role == "primary")

    @property
    def sec_symbols(self) -> list[str]:
        return [lst.symbol for lst in (*self.listings, *self.watch) if lst.sec]


def _read_yaml(name: str) -> dict[str, Any]:
    path = CONFIG_DIR / name
    with path.open(encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def _str_tuple(values: Any) -> tuple[str, ...]:
    return tuple(str(v) for v in (values or []))


def _listing(lst: dict[str, Any]) -> Listing:
    return Listing(
        symbol=str(lst["symbol"]),
        yf=str(lst["yf"]),
        exchange=str(lst["exchange"]),
        currency=str(lst["currency"]),
        role=str(lst["role"]),
        sec=bool(lst.get("sec", False)),
        tz=str(lst.get("tz", "America/New_York")),
        fx=lst.get("fx"),
        display_name=lst.get("display_name"),
    )


@lru_cache(maxsize=1)
def load_tickers() -> tuple[TickerConfig, ...]:
    raw = _read_yaml("tickers.yaml")["tickers"]
    out: list[TickerConfig] = []
    seen: set[str] = set()
    for t in raw:
        if t["id"] in seen:
            raise ValueError(f"duplicate ticker id {t['id']}")
        seen.add(t["id"])
        listings = tuple(_listing(lst) for lst in t["listings"])
        watch = tuple(_listing({**lst, "role": "watch"}) for lst in t.get("watch") or [])
        if not any(lst.role == "primary" for lst in listings):
            raise ValueError(f"{t['id']}: needs at least one primary listing")
        out.append(
            TickerConfig(
                id=t["id"],
                tab_label=t["tab_label"],
                display_name=t["display_name"],
                news_folder=t["news_folder"],
                listings=listings,
                keywords=_str_tuple(t.get("keywords")),
                keywords_cs=_str_tuple(t.get("keywords_cs")),
                exclude=_str_tuple(t.get("exclude")),
                twse_code=str(t["twse_code"]) if t.get("twse_code") else None,
                dart_stock_code=str(t["dart_stock_code"]) if t.get("dart_stock_code") else None,
                afm_issuer=t.get("afm_issuer"),
                foreign_private_issuer=bool(t.get("foreign_private_issuer", False)),
                note=t.get("note"),
                watch=watch,
            )
        )
    return tuple(out)


def ticker_by_id(ticker_id: str) -> TickerConfig:
    for t in load_tickers():
        if t.id == ticker_id:
            return t
    raise KeyError(ticker_id)


@dataclass(frozen=True)
class Schedules:
    raw: dict[str, Any] = field(default_factory=dict)

    def get(self, job: str) -> dict[str, Any]:
        return dict(self.raw.get(job) or {})


@lru_cache(maxsize=1)
def load_schedules() -> Schedules:
    return Schedules(_read_yaml("schedules.yaml"))


@lru_cache(maxsize=1)
def load_anomaly_rules() -> dict[str, Any]:
    return _read_yaml("anomaly_rules.yaml")


def thin_threshold(ticker: str) -> float:
    """24 h volume (USD) below which a market on this tab counts as thin."""
    rules = load_anomaly_rules()
    per = rules.get("thin_market_volume_usd_by_ticker") or {}
    return float(per.get(ticker, rules.get("thin_market_volume_usd", 250)))


def load_market_rules() -> dict[str, Any]:
    """Not cached: edited by hand while the collector runs."""
    return _read_yaml("market_rules.yaml")


def load_market_overrides() -> dict[str, list[dict[str, Any]]]:
    """Not cached: edited by hand while the collector runs."""
    raw = _read_yaml("market_overrides.yaml")
    return {k: list(raw.get(k) or []) for k in ("include", "exclude", "set")}
