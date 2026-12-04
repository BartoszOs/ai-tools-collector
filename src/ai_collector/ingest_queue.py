"""Kolejka linków w SQLite (tabela ingest_queue). Każda zmiana stanu w BEGIN IMMEDIATE."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from .db import tx

NOW = "strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"
RETRY_BASE_SECONDS = 120  # błąd w kodzie/linku: ponowienie po 2, 4, ... min, potem 'failed'
# Błąd przejściowy (przeciążony Gemini, limity, sieć): nie zużywa prób, wraca po 15 min, 1 h, 6 h, 6 h
TRANSIENT_DELAYS = (15 * 60, 60 * 60, 6 * 3600, 6 * 3600)


@dataclass
class Job:
    id: int
    url: str
    chat_id: int | None
    reply_to_message_id: int | None
    attempts: int
    transient_retries: int = 0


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
                  AND (next_attempt_at IS NULL OR next_attempt_at <= {NOW})
                ORDER BY id LIMIT 1""",
            (max_attempts,),
        ).fetchone()
        if row is None:
            return None
        conn.execute(f"UPDATE ingest_queue SET status='processing', attempts=attempts+1, started_at={NOW}, "
                     f"error_message=NULL WHERE id = ?", (row["id"],))
        return Job(id=row["id"], url=row["url"], chat_id=row["chat_id"],
                   reply_to_message_id=row["reply_to_message_id"], attempts=row["attempts"] + 1,
                   transient_retries=row["transient_retries"] or 0)


def finish(conn: sqlite3.Connection, job_id: int, summary: str) -> None:
    with tx(conn):
        conn.execute(f"UPDATE ingest_queue SET status='done', result_summary=?, finished_at={NOW} WHERE id=?",
                     (summary, job_id))


def fail(conn: sqlite3.Connection, job_id: int, error: str, retry: bool) -> None:
    with tx(conn):
        if retry:
            conn.execute("UPDATE ingest_queue SET status='pending', error_message=?, next_attempt_at="
                         "strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '+' || (? * attempts) || ' seconds') WHERE id=?",
                         (error[:2000], RETRY_BASE_SECONDS, job_id))
        else:
            conn.execute(f"UPDATE ingest_queue SET status='failed', error_message=?, finished_at={NOW} WHERE id=?",
                         (error[:2000], job_id))


def postpone(conn: sqlite3.Connection, job_id: int, error: str) -> int | None:
    """Błąd przejściowy: zadanie wraca później i nie zużywa próby. Zwraca opóźnienie (s) albo None,
    gdy limit ponowień przejściowych się wyczerpał (wtedy zostaje zwykłe fail)."""
    with tx(conn):
        row = conn.execute("SELECT transient_retries FROM ingest_queue WHERE id=?", (job_id,)).fetchone()
        n = int(row["transient_retries"] or 0) if row else 0
        if n >= len(TRANSIENT_DELAYS):
            return None
        delay = TRANSIENT_DELAYS[n]
        conn.execute("UPDATE ingest_queue SET status='pending', attempts=MAX(attempts-1, 0), "
                     "transient_retries=transient_retries+1, error_message=?, next_attempt_at="
                     "strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '+' || ? || ' seconds') WHERE id=?",
                     (error[:2000], delay, job_id))
        return delay


def reset_stale(conn: sqlite3.Connection, max_attempts: int = 3) -> int:
    """Po restarcie usługi: przerwane zadania wracają od razu (próba się liczy — limit chroni przed pętlą,
    gdy to właśnie ten link zabija proces, np. brakiem pamięci)."""
    with tx(conn):
        conn.execute(f"UPDATE ingest_queue SET status='failed', finished_at={NOW}, error_message="
                     "'przerwane restartem usługi po ostatniej próbie' WHERE status='processing' AND attempts >= ?",
                     (max_attempts,))
        return conn.execute("UPDATE ingest_queue SET status='pending', started_at=NULL "
                            "WHERE status='processing'").rowcount
