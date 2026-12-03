"""Kolejka linków w SQLite (tabela ingest_queue). Każda zmiana stanu w BEGIN IMMEDIATE."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from .db import tx

NOW = "strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"
RETRY_BASE_SECONDS = 120  # ponowienie po 2, 4, ... min


@dataclass
class Job:
    id: int
    url: str
    chat_id: int | None
    reply_to_message_id: int | None
    attempts: int


def enqueue(conn: sqlite3.Connection, url: str, chat_id: int | None = None,
            reply_to_message_id: int | None = None) -> tuple[int, bool]:
    """Dodaje link. Zwraca (id, False) albo (id istniejącego zadania, True), gdy link już czeka/jest w toku."""
    with tx(conn):
        row = conn.execute("SELECT id FROM ingest_queue WHERE url = ? AND status IN ('pending','processing')",
                           (url,)).fetchone()
        if row:
            return int(row["id"]), True
        cur = conn.execute("INSERT INTO ingest_queue (url, chat_id, reply_to_message_id) VALUES (?, ?, ?)",
                           (url, chat_id, reply_to_message_id))
        return int(cur.lastrowid), False


def claim_next(conn: sqlite3.Connection, max_attempts: int = 3) -> Job | None:
    """Atomowo bierze najstarsze gotowe zadanie (z odczekaniem po nieudanych próbach)."""
    with tx(conn):
        row = conn.execute(
            f"""SELECT * FROM ingest_queue
                WHERE status = 'pending' AND attempts < ?
                  AND (attempts = 0 OR started_at IS NULL OR
                       strftime('%s','now') - strftime('%s', started_at) >= ? * attempts)
                ORDER BY id LIMIT 1""",
            (max_attempts, RETRY_BASE_SECONDS),
        ).fetchone()
        if row is None:
            return None
        conn.execute(f"UPDATE ingest_queue SET status='processing', attempts=attempts+1, started_at={NOW}, "
                     f"error_message=NULL WHERE id = ?", (row["id"],))
        return Job(id=row["id"], url=row["url"], chat_id=row["chat_id"],
                   reply_to_message_id=row["reply_to_message_id"], attempts=row["attempts"] + 1)


def finish(conn: sqlite3.Connection, job_id: int, summary: str) -> None:
    with tx(conn):
        conn.execute(f"UPDATE ingest_queue SET status='done', result_summary=?, finished_at={NOW} WHERE id=?",
                     (summary, job_id))


def fail(conn: sqlite3.Connection, job_id: int, error: str, retry: bool) -> None:
    with tx(conn):
        if retry:
            conn.execute("UPDATE ingest_queue SET status='pending', error_message=? WHERE id=?",
                         (error[:2000], job_id))
        else:
            conn.execute(f"UPDATE ingest_queue SET status='failed', error_message=?, finished_at={NOW} WHERE id=?",
                         (error[:2000], job_id))


def reset_stale(conn: sqlite3.Connection, max_attempts: int = 3) -> int:
    """Po restarcie usługi: przerwane zadania wracają od razu (próba się liczy — limit chroni przed pętlą,
    gdy to właśnie ten link zabija proces, np. brakiem pamięci)."""
    with tx(conn):
        conn.execute(f"UPDATE ingest_queue SET status='failed', finished_at={NOW}, error_message="
                     "'przerwane restartem usługi po ostatniej próbie' WHERE status='processing' AND attempts >= ?",
                     (max_attempts,))
        return conn.execute("UPDATE ingest_queue SET status='pending', started_at=NULL "
                            "WHERE status='processing'").rowcount
