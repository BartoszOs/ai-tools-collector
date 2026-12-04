"""Polecenia administracyjne: init-db, export, search, stats, queue, process <url>, enqueue <url>,
failed [--after ID], requeue <id>....

python -m ai_collector.cli <polecenie>
"""
from __future__ import annotations

import argparse
import json
import logging
import sys

from . import ingest_queue as q
from .config import Settings
from .db import open_initialized
from .exporters.markdown import export_all
from .repository import queue_stats, search_tools, tool_count
from .url_utils import normalize_url


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="ai_collector.cli")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init-db")
    sub.add_parser("export")
    sub.add_parser("stats")
    s = sub.add_parser("search")
    s.add_argument("query")
    s.add_argument("-n", type=int, default=10)
    qq = sub.add_parser("queue")
    qq.add_argument("-n", type=int, default=15)
    pr = sub.add_parser("process", help="przetwórz link od razu (bez kolejki)")
    pr.add_argument("url")
    en = sub.add_parser("enqueue", help="dodaj link do kolejki (wynik bez wiadomości Telegram)")
    en.add_argument("url")
    fl = sub.add_parser("failed", help="nieudane zadania jako JSON (id, url, błąd)")
    fl.add_argument("--after", type=int, default=0, help="tylko zadania o id większym niż podane")
    rq = sub.add_parser("requeue", help="ponów nieudane zadania (wynik pójdzie do tego samego czatu)")
    rq.add_argument("ids", type=int, nargs="+")
    a = p.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    st = Settings.from_env()
    conn = open_initialized(st.db_path)

    if a.cmd == "init-db":
        print(f"baza gotowa: {st.db_path} (narzędzi: {tool_count(conn)})")
    elif a.cmd == "export":
        print(export_all(conn, st.md_dir))
    elif a.cmd == "stats":
        print(json.dumps({"tools": tool_count(conn), "queue": queue_stats(conn),
                          "by_status": {r[0]: r[1] for r in conn.execute(
                              "SELECT status, count(*) FROM tools GROUP BY status")}}, ensure_ascii=False))
    elif a.cmd == "search":
        for h in search_tools(conn, a.query, limit=a.n):
            print(f"{h['id']:>4} {h['name']} [{h['category']}] {h['status']} — {h['summary_short']}")
    elif a.cmd == "queue":
        for r in conn.execute("SELECT id, status, attempts, url, error_message FROM ingest_queue "
                              "ORDER BY id DESC LIMIT ?", (a.n,)):
            print(f"#{r['id']} {r['status']:<10} x{r['attempts']} {r['url']}"
                  f"{'  !! ' + r['error_message'][:120] if r['error_message'] else ''}")
    elif a.cmd == "process":
        from .pipeline import Pipeline

        print(Pipeline(st, conn).run(a.url).summary())
    elif a.cmd == "failed":
        rows = conn.execute("SELECT id, url, attempts, error_message, finished_at FROM ingest_queue "
                            "WHERE status='failed' AND id > ? ORDER BY id", (a.after,)).fetchall()
        print(json.dumps([dict(r) for r in rows], ensure_ascii=False, indent=1))
    elif a.cmd == "requeue":
        for jid in a.ids:
            row = conn.execute("SELECT url, chat_id, reply_to_message_id, status FROM ingest_queue WHERE id=?",
                               (jid,)).fetchone()
            if row is None or row["status"] != "failed":
                print(f"#{jid}: pomijam ({'brak' if row is None else row['status']})")
                continue
            new_id, dup = q.enqueue(conn, normalize_url(row["url"]), row["chat_id"], row["reply_to_message_id"])
            print(f"#{jid} → {'już w kolejce' if dup else 'dodano'} #{new_id}")
    elif a.cmd == "enqueue":
        job_id, dup = q.enqueue(conn, normalize_url(a.url))
        print(f"{'już w kolejce' if dup else 'dodano'} #{job_id}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
