"""Zapytania odczytu: wyszukiwanie, lista i pełny rekord narzędzia (dla MCP, bota i eksportu)."""
from __future__ import annotations

import json
import re
import sqlite3

JSON_FIELDS = ("use_cases", "tech_stack", "tags")


def row_to_dict(row: sqlite3.Row) -> dict:
    d = dict(row)
    for f in JSON_FIELDS:
        if f in d:
            try:
                d[f] = json.loads(d[f] or "[]")
            except json.JSONDecodeError:
                d[f] = []
    return d


def get_tool(conn: sqlite3.Connection, key: str | int, with_relations: bool = True) -> dict | None:
    """Szuka po id, slugu, canonical_url lub dokładnej nazwie (bez względu na wielkość liter)."""
    key_s = str(key).strip()
    row = None
    if key_s.isdigit():
        row = conn.execute("SELECT * FROM tools WHERE id = ?", (int(key_s),)).fetchone()
    if row is None:
        row = conn.execute(
            "SELECT * FROM tools WHERE slug = ? OR canonical_url = ? OR lower(name) = lower(?) LIMIT 1",
            (key_s.lower(), key_s, key_s),
        ).fetchone()
    if row is None:
        return None
    d = row_to_dict(row)
    if with_relations:
        d["links"] = [dict(r) for r in conn.execute(
            "SELECT url, link_type FROM tool_links WHERE tool_id = ? ORDER BY link_type, url", (d["id"],))]
        d["sources"] = [dict(r) for r in conn.execute(
            "SELECT s.source_url, s.platform, s.title, s.author_handle, ts.extracted_context, ts.found_at "
            "FROM tool_sources ts JOIN sources s ON s.id = ts.source_id WHERE ts.tool_id = ? "
            "ORDER BY ts.found_at DESC", (d["id"],))]
    return d


def list_tools(conn: sqlite3.Connection, *, category: str | None = None, status: str | None = None,
               tag: str | None = None, limit: int = 50, offset: int = 0) -> list[dict]:
    where, params = [], []
    if category:
        where.append("lower(category) = lower(?)")
        params.append(category)
    if status:
        where.append("status = ?")
        params.append(status)
    if tag:
        where.append("EXISTS (SELECT 1 FROM json_each(tools.tags) j WHERE lower(j.value) = lower(?))")
        params.append(tag)
    sql = ("SELECT id, slug, name, category, summary_short, deployment_type, tags, github_stars, status, "
           "canonical_url, updated_at FROM tools")
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?"
    params += [max(1, min(limit, 500)), max(0, offset)]
    return [row_to_dict(r) for r in conn.execute(sql, params)]


_SEARCH_COLS = {"name": 10, "tags": 6, "category": 5, "summary_short": 4, "use_cases": 3,
                "tech_stack": 2, "description_detailed": 1}


def search_tools(conn: sqlite3.Connection, query: str, *, category: str | None = None,
                 limit: int = 10, include_alternatives: bool = True) -> list[dict]:
    """Wyszukiwanie słowne z wagami (nazwa > tagi > kategoria > opis). Najpierw narzędzia ze wszystkimi słowami;
    gdy takich nie ma, te z największą liczbą pasujących słów."""
    terms = [t for t in re.findall(r"[\w.+#-]+", query.lower()) if len(t) >= 2][:8]
    if not terms:
        return []
    hits = _search(conn, terms, " AND ", category, limit, include_alternatives)
    return hits or (_search(conn, terms, " OR ", category, limit, include_alternatives) if len(terms) > 1 else [])


def _search(conn: sqlite3.Connection, terms: list[str], joiner: str, category: str | None,
            limit: int, include_alternatives: bool) -> list[dict]:
    match, where, score_parts, params_match, params_where, params_score = [], [], [], [], [], []
    for t in terms:
        like = f"%{t}%"
        match.append("(" + " OR ".join(f"lower(coalesce({c},'')) LIKE ?" for c in _SEARCH_COLS) + ")")
        params_match += [like] * len(_SEARCH_COLS)
        for c, w in _SEARCH_COLS.items():
            score_parts.append(f"(CASE WHEN lower(coalesce({c},'')) LIKE ? THEN {w} ELSE 0 END)")
            params_score.append(like)
    where.append("(" + joiner.join(match) + ")")
    params_where += params_match
    if category:
        where.append("lower(category) = lower(?)")
        params_where.append(category)
    if not include_alternatives:
        where.append("status = 'active'")
    else:
        where.append("status != 'archived'")
    sql = (f"SELECT id, slug, name, category, summary_short, deployment_type, tags, github_stars, status, "
           f"canonical_url, ({' + '.join(score_parts)}) AS score FROM tools WHERE {' AND '.join(where)} "
           f"ORDER BY ({' + '.join(match)}) DESC, score DESC, coalesce(github_stars,0) DESC LIMIT ?")
    rows = conn.execute(sql, [*params_score, *params_where, *params_match, max(1, min(limit, 100))]).fetchall()
    return [row_to_dict(r) for r in rows]


def queue_stats(conn: sqlite3.Connection) -> dict[str, int]:
    return {r["status"]: r["n"] for r in conn.execute(
        "SELECT status, count(*) AS n FROM ingest_queue GROUP BY status")}


def tool_count(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT count(*) FROM tools").fetchone()[0]
