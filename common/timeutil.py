"""All storage is UTC ISO-8601 text ('YYYY-MM-DDTHH:MM:SS.ffffffZ'): sortable, portable to Postgres."""
from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

UTC = UTC
BERLIN = ZoneInfo("Europe/Berlin")


def utcnow() -> datetime:
    return datetime.now(UTC)


def to_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        raise ValueError("naive datetime; all times must be timezone-aware")
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def now_iso() -> str:
    return to_iso(utcnow())


def parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def fmt_berlin(value: str | datetime | None, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    if value is None:
        return "—"
    dt = parse_iso(value) if isinstance(value, str) else value
    return dt.astimezone(BERLIN).strftime(fmt)


def in_window(now: datetime, tz: str, open_hm: str, close_hm: str, weekdays_only: bool) -> bool:
    """True if `now` falls inside [open, close) in the given market time zone."""
    local = now.astimezone(ZoneInfo(tz))
    if weekdays_only and local.weekday() >= 5:
        return False
    hm = local.strftime("%H:%M")
    return open_hm <= hm < close_hm
