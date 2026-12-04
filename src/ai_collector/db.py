"""Połączenie z SQLite (WAL), inicjalizacja schematu i transakcje BEGIN IMMEDIATE."""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"


def connect(db_path: str | Path) -> sqlite3.Connection:
    """Otwiera bazę w trybie autocommit; transakcje sterujemy jawnie (tx())."""
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


# Kolumny dodane po pierwszym wydaniu — starsze bazy dostają je przy starcie.
MIGRATIONS = {
    "ingest_queue": {
        "next_attempt_at": "TEXT",
        "transient_retries": "INTEGER NOT NULL DEFAULT 0",
    },
}


def init_db(conn: sqlite3.Connection, schema_path: Path = SCHEMA_PATH) -> None:
    conn.executescript(schema_path.read_text(encoding="utf-8"))
    for table, cols in MIGRATIONS.items():
        have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for col, decl in cols.items():
            if col not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")


@contextmanager
def tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Transakcja z blokadą zapisu od razu (BEGIN IMMEDIATE) — bez wyścigów między bot/worker/MCP."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def open_initialized(db_path: str | Path) -> sqlite3.Connection:
    conn = connect(db_path)
    init_db(conn)
    return conn
