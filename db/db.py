"""SQLite access (WAL mode). Small helpers only; SQL kept portable to Postgres."""
from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from common.timeutil import now_iso

log = logging.getLogger(__name__)

DB_DIR = Path(__file__).resolve().parent
SCHEMA_VERSION = 1


def connect(path: Path | str, *, readonly: bool = False) -> sqlite3.Connection:
    path = Path(path)
    if readonly:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10, check_same_thread=False)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, timeout=30, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=10000")
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    try:
        conn.execute("BEGIN")
        yield conn
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def migrate(conn: sqlite3.Connection) -> int:
    """Apply schema.sql (v1) and any numbered migrations. Returns current version."""
    conn.executescript((DB_DIR / "schema.sql").read_text(encoding="utf-8"))
    applied = {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}
    if SCHEMA_VERSION not in applied:
        conn.execute("INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)", (SCHEMA_VERSION, now_iso()))
        applied.add(SCHEMA_VERSION)
    for f in sorted((DB_DIR / "migrations").glob("[0-9][0-9][0-9][0-9]_*.sql")):
        version = int(f.name[:4])
        if version in applied or version <= SCHEMA_VERSION:
            continue
        log.info("applying migration %s", f.name)
        conn.executescript(f.read_text(encoding="utf-8"))
        conn.execute("INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)", (version, now_iso()))
        applied.add(version)
    conn.commit()
    return max(applied)


_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _check_ident(name: str) -> str:
    if not _IDENT.match(name):
        raise ValueError(f"bad SQL identifier {name!r}")
    return name


def upsert(conn: sqlite3.Connection, table: str, row: Mapping[str, Any], key: Iterable[str]) -> None:
    """INSERT ... ON CONFLICT(key) DO UPDATE (works on SQLite >= 3.24 and Postgres)."""
    cols = [_check_ident(c) for c in row]
    keys = [_check_ident(k) for k in key]
    updates = [c for c in cols if c not in keys]
    sql = (
        f"INSERT INTO {_check_ident(table)} ({', '.join(cols)}) "
        f"VALUES ({', '.join('?' for _ in cols)}) "
        f"ON CONFLICT ({', '.join(keys)}) "
        + (f"DO UPDATE SET {', '.join(f'{c}=excluded.{c}' for c in updates)}" if updates else "DO NOTHING")
    )
    conn.execute(sql, [row[c] for c in cols])


def bump_version(conn: sqlite3.Connection, name: str, ticker: str = "") -> None:
    upsert(conn, "data_versions", {"name": name, "ticker": ticker, "updated_at": now_iso()}, ["name", "ticker"])
