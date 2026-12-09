"""Bez duplikatów (UPSERT po canonical_url) i sprawdzanie, czy w bazie jest już lepsze narzędzie."""
from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field

from ..url_utils import slugify

BETTER_PHRASE = "lepsze narzędzie [{name}] już jest w bazie"


def better_tool_message(name: str) -> str:
    return BETTER_PHRASE.format(name=name)


@dataclass
class ToolRecord:
    canonical_url: str
    name: str
    category: str | None = None
    summary_short: str | None = None
    description_detailed: str | None = None
    use_cases: list[str] = field(default_factory=list)
    tech_stack: list[str] = field(default_factory=list)
    deployment_type: str | None = None
    tags: list[str] = field(default_factory=list)
    github_stars: int | None = None
    github_last_push: str | None = None
    status: str = "active"


@dataclass
class BetterMatch:
    tool_id: int
    name: str
    reason: str

    @property
    def message(self) -> str:
        return better_tool_message(self.name)


def _unique_slug(conn: sqlite3.Connection, base: str, canonical_url: str) -> str:
    slug, n = base, 2
    while True:
        row = conn.execute("SELECT canonical_url FROM tools WHERE slug = ?", (slug,)).fetchone()
        if row is None or row["canonical_url"] == canonical_url:
            return slug
        slug = f"{base}-{n}"
        n += 1


def upsert_tool(conn: sqlite3.Connection, rec: ToolRecord) -> tuple[int, bool]:
    """Wstawia albo aktualizuje narzędzie po canonical_url. Zwraca (id, czy_nowe). Wywołuj w tx()."""
    existed = conn.execute("SELECT id FROM tools WHERE canonical_url = ?", (rec.canonical_url,)).fetchone()
    slug = _unique_slug(conn, slugify(rec.name), rec.canonical_url)
    row = conn.execute(
        """
        INSERT INTO tools (canonical_url, slug, name, category, summary_short, description_detailed,
                           use_cases, tech_stack, deployment_type, tags, github_stars, github_last_push, status)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(canonical_url) DO UPDATE SET
            name                 = excluded.name,
            category             = COALESCE(excluded.category, tools.category),
            summary_short        = COALESCE(excluded.summary_short, tools.summary_short),
            description_detailed = COALESCE(excluded.description_detailed, tools.description_detailed),
            use_cases            = CASE WHEN excluded.use_cases  != '[]' THEN excluded.use_cases  ELSE tools.use_cases END,
            tech_stack           = CASE WHEN excluded.tech_stack != '[]' THEN excluded.tech_stack ELSE tools.tech_stack END,
            deployment_type      = COALESCE(excluded.deployment_type, tools.deployment_type),
            tags                 = CASE WHEN excluded.tags       != '[]' THEN excluded.tags       ELSE tools.tags END,
            github_stars         = COALESCE(excluded.github_stars, tools.github_stars),
            github_last_push     = COALESCE(excluded.github_last_push, tools.github_last_push),
            status               = CASE WHEN tools.status = 'archived' THEN tools.status ELSE excluded.status END,
            updated_at           = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
        RETURNING id
        """,
        (
            rec.canonical_url, slug, rec.name, rec.category, rec.summary_short, rec.description_detailed,
            json.dumps(rec.use_cases, ensure_ascii=False), json.dumps(rec.tech_stack, ensure_ascii=False),
            rec.deployment_type, json.dumps([t.lower() for t in rec.tags], ensure_ascii=False),
            rec.github_stars, rec.github_last_push, rec.status,
        ),
    ).fetchone()
    return int(row["id"]), existed is None


def add_link(conn: sqlite3.Connection, tool_id: int, url: str, link_type: str) -> None:
    conn.execute(
        "INSERT INTO tool_links (tool_id, url, link_type) VALUES (?, ?, ?) "
        "ON CONFLICT(tool_id, url) DO UPDATE SET link_type = excluded.link_type",
        (tool_id, url, link_type),
    )


def upsert_source(conn: sqlite3.Connection, *, source_url: str, platform: str, title: str | None,
                  author_handle: str | None, raw_description: str | None, transcript: str | None) -> int:
    row = conn.execute(
        """
        INSERT INTO sources (source_url, platform, title, author_handle, raw_description, transcript)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(source_url) DO UPDATE SET
            title = COALESCE(excluded.title, sources.title),
            author_handle = COALESCE(excluded.author_handle, sources.author_handle),
            raw_description = COALESCE(excluded.raw_description, sources.raw_description),
            transcript = COALESCE(excluded.transcript, sources.transcript),
            processed_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
        RETURNING id
        """,
        (source_url, platform, title, author_handle, raw_description, transcript),
    ).fetchone()
    return int(row["id"])


def link_source(conn: sqlite3.Connection, tool_id: int, source_id: int, context: str | None) -> None:
    conn.execute(
        "INSERT INTO tool_sources (tool_id, source_id, extracted_context) VALUES (?, ?, ?) "
        "ON CONFLICT(tool_id, source_id) DO UPDATE SET extracted_context = excluded.extracted_context",
        (tool_id, source_id, context),
    )


# --- szukanie lepszego odpowiednika ---------------------------------------------------------

_WORD = re.compile(r"[a-ząćęłńóśźż0-9]{4,}", re.I)


def _words(items) -> set[str]:
    return {w.lower() for s in items for w in _WORD.findall(s or "")}


def find_candidates(conn: sqlite3.Connection, *, category: str | None, tags: list[str], use_cases: list[str],
                    exclude_url: str, limit: int = 5) -> list[sqlite3.Row]:
    """Wstępna selekcja w SQLite: ta sama kategoria lub wspólny tag; ranking po pokryciu tagów i zastosowań."""
    tags_l = [t.lower() for t in tags]
    clauses, params = [], []
    if category:
        clauses.append("lower(t.category) = lower(?)")
        params.append(category)
    if tags_l:
        clauses.append(f"EXISTS (SELECT 1 FROM json_each(t.tags) j WHERE lower(j.value) IN "
                       f"({','.join('?' * len(tags_l))}))")
        params.extend(tags_l)
    if not clauses:
        return []
    rows = conn.execute(
        f"SELECT t.* FROM tools t WHERE t.canonical_url != ? AND t.status != 'archived' "
        f"AND ({' OR '.join(clauses)})",
        [exclude_url, *params],
    ).fetchall()
    uc_words = _words(use_cases)

    def score(r: sqlite3.Row) -> float:
        r_tags = {x.lower() for x in json.loads(r["tags"] or "[]")}
        s = 2.0 * len(r_tags & set(tags_l))
        s += 3.0 if category and (r["category"] or "").lower() == category.lower() else 0
        s += 0.5 * len(uc_words & _words(json.loads(r["use_cases"] or "[]")))
        return s

    ranked = sorted(rows, key=score, reverse=True)
    return [r for r in ranked if score(r) >= 3.0][:limit]


def _describe_row(r: sqlite3.Row) -> str:
    return (f"{r['id']}: {r['name']} [{r['category']}] ★{r['github_stars'] or '-'} push {r['github_last_push'] or '-'}"
            f" · {r['summary_short'] or ''} · zastosowania: {', '.join(json.loads(r['use_cases'] or '[]'))}")


def _cands(conn: sqlite3.Connection, rec: ToolRecord) -> list[sqlite3.Row]:
    return find_candidates(conn, category=rec.category, tags=rec.tags, use_cases=rec.use_cases,
                           exclude_url=rec.canonical_url)


def _new_desc(rec: ToolRecord) -> str:
    return (f"{rec.name} [{rec.category}] ★{rec.github_stars or '-'} push {rec.github_last_push or '-'} · "
            f"{rec.summary_short} · zastosowania: {', '.join(rec.use_cases)}")


def _match(cands: list[sqlite3.Row], verdict) -> BetterMatch | None:
    if verdict is None or verdict.better_tool_id is None:
        return None
    hit = {r["id"]: r for r in cands}.get(verdict.better_tool_id)
    if hit is None:  # model wskazał id spoza listy — ignorujemy
        return None
    return BetterMatch(tool_id=hit["id"], name=hit["name"], reason=verdict.reason)


def check_better(conn: sqlite3.Connection, analyzer, rec: ToolRecord) -> BetterMatch | None:
    """Selekcja kandydatów w SQLite + krótka weryfikacja w Gemini. None = brak lepszego w bazie."""
    cands = _cands(conn, rec)
    if not cands:
        return None
    return _match(cands, analyzer.compare(_new_desc(rec), "\n".join(_describe_row(r) for r in cands)))


def check_better_many(conn: sqlite3.Connection, analyzer, recs: list[ToolRecord]) -> list[BetterMatch | None]:
    """Jak check_better dla wielu narzędzi, ale jednym zapytaniem do Gemini (gdy analyzer ma compare_many).

    Brakujące werdykty uzupełnia pojedynczo."""
    cands = [_cands(conn, r) for r in recs]
    todo = [i for i, c in enumerate(cands) if c]
    out: list[BetterMatch | None] = [None] * len(recs)
    many = getattr(analyzer, "compare_many", None)
    if many is None or len(todo) < 2:
        for i in todo:
            out[i] = check_better(conn, analyzer, recs[i])
        return out
    verdicts = many([(_new_desc(recs[i]), "\n".join(_describe_row(r) for r in cands[i])) for i in todo])
    verdicts = list(verdicts) + [None] * (len(todo) - len(verdicts))
    for i, v in zip(todo, verdicts):
        out[i] = _match(cands[i], v) if v is not None else check_better(conn, analyzer, recs[i])
    return out
