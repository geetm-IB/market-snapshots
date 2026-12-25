"""source_health bookkeeping: every job reports success (+ row count) or failure here."""
from __future__ import annotations

import logging
import sqlite3

from common.redact import redact
from common.timeutil import now_iso
from db.db import bump_version

log = logging.getLogger(__name__)

POSSIBLY_BROKEN_AFTER = 3  # consecutive zero-row parses after having seen rows
FAILING_AFTER = 3          # consecutive failures before "failing" (before that: "degraded")


def _ensure(conn: sqlite3.Connection, source: str) -> None:
    conn.execute(
        "INSERT INTO source_health(source, updated_at) VALUES (?, ?) ON CONFLICT (source) DO NOTHING",
        (source, now_iso()),
    )


def record_ok(conn: sqlite3.Connection, source: str, rows: int | None = None, *, expect_rows: bool = False,
              detail: str | None = None) -> None:
    """rows: number of items parsed. expect_rows=True for scrapers where 0 rows may mean a broken parser."""
    _ensure(conn, source)
    row = conn.execute("SELECT zero_row_streak, ever_had_rows FROM source_health WHERE source=?", (source,)).fetchone()
    streak, ever = row["zero_row_streak"], row["ever_had_rows"]
    status = "ok"
    if rows is not None and expect_rows:
        if rows == 0:
            streak += 1
            if ever and streak >= POSSIBLY_BROKEN_AFTER:
                status = "possibly_broken"
                log.warning("%s parsed 0 rows %d times in a row: possibly broken", source, streak)
        else:
            streak, ever = 0, 1
    elif rows:
        ever = 1
    now = now_iso()
    conn.execute(
        """UPDATE source_health SET last_ok=?, consecutive_failures=0, last_row_count=?, zero_row_streak=?,
           ever_had_rows=?, status=?, detail=?, updated_at=? WHERE source=?""",
        (now, rows, streak, ever, status, detail, now, source),
    )
    bump_version(conn, "health")
    conn.commit()


def record_error(conn: sqlite3.Connection, source: str, error: BaseException | str) -> None:
    _ensure(conn, source)
    msg = error if isinstance(error, str) else f"{type(error).__name__}: {error}"
    msg = redact(msg)[:500]       # shown on the dashboard: no keys from URLs
    now = now_iso()
    conn.execute(
        """UPDATE source_health SET last_error=?, last_error_at=?, consecutive_failures=consecutive_failures+1,
           status=CASE WHEN consecutive_failures+1 >= ? THEN 'failing' ELSE 'degraded' END, updated_at=?
           WHERE source=?""",
        (msg, now, FAILING_AFTER, now, source),
    )
    bump_version(conn, "health")
    conn.commit()


def record_disabled(conn: sqlite3.Connection, source: str, reason: str) -> None:
    """Source deliberately off (e.g. missing API key). Not an error."""
    _ensure(conn, source)
    now = now_iso()
    conn.execute(
        "UPDATE source_health SET status='disabled', detail=?, updated_at=? WHERE source=?",
        (reason, now, source),
    )
    bump_version(conn, "health")
    conn.commit()
