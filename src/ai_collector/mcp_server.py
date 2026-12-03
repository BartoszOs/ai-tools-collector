"""Serwer MCP (stdio) z bazą narzędzi AI — dla Claude Code i Gemini CLI.

Uruchom: PYTHONPATH=/opt/ai-tools-collector/src .venv/bin/python -m ai_collector.mcp_server
Nie potrzebuje sekretów (nie woła Gemini); stdout jest zarezerwowany dla protokołu MCP.
"""
from __future__ import annotations

import logging
import sys
from contextlib import closing

from mcp.server.mcpserver import MCPServer

from .config import Settings
from .db import open_initialized, tx
from .enrichers.comparator import ToolRecord, add_link, upsert_tool
from .exporters.markdown import export_tool
from .repository import get_tool, list_tools, search_tools, tool_count
from .url_utils import detect_platform, github_repo_from_url, normalize_url

logging.basicConfig(stream=sys.stderr, level=logging.WARNING)
settings = Settings.from_env()

mcp = MCPServer(
    "ai-tools",
    instructions=(
        "Baza narzędzi AI zebranych z YouTube/TikTok/Instagram/GitHub. Zacznij od search_ai_tools "
        "(słowa kluczowe, np. 'rag pdf', 'speech to text'), szczegóły przez get_ai_tool. "
        "status='alternative' oznacza, że w bazie jest lepszy odpowiednik."
    ),
)


def _conn():
    return closing(open_initialized(settings.db_path))


@mcp.tool()
def search_ai_tools(query: str, category: str | None = None, limit: int = 10,
                    only_best: bool = False) -> list[dict]:
    """Szuka narzędzi AI po słowach kluczowych (nazwa, tagi, kategoria, opis, zastosowania).
    only_best=True pomija narzędzia oznaczone jako słabsze alternatywy."""
    with _conn() as c:
        return search_tools(c, query, category=category, limit=limit, include_alternatives=not only_best)


@mcp.tool()
def list_ai_tools(category: str | None = None, tag: str | None = None, status: str | None = None,
                  limit: int = 50, offset: int = 0) -> dict:
    """Lista narzędzi (najnowsze najpierw) z opcjonalnym filtrem kategorii, tagu lub statusu
    (active | alternative | archived). Zwraca też łączną liczbę i dostępne kategorie."""
    with _conn() as c:
        cats = [r[0] for r in c.execute(
            "SELECT category FROM tools WHERE category IS NOT NULL GROUP BY category ORDER BY count(*) DESC")]
        return {"total": tool_count(c), "categories": cats,
                "tools": list_tools(c, category=category, tag=tag, status=status, limit=limit, offset=offset)}


@mcp.tool()
def get_ai_tool(key: str) -> dict:
    """Pełny opis narzędzia z linkami i źródłami. key = id, slug, canonical_url albo dokładna nazwa."""
    with _conn() as c:
        tool = get_tool(c, key)
        if tool is None:
            normalized = normalize_url(key) if "." in key else key
            tool = get_tool(c, normalized)
        return tool or {"error": f"nie znaleziono narzędzia: {key}"}


@mcp.tool()
def add_ai_tool(url: str, name: str, summary_short: str, category: str | None = None,
                description_detailed: str | None = None, use_cases: list[str] | None = None,
                tech_stack: list[str] | None = None, deployment_type: str | None = None,
                tags: list[str] | None = None) -> dict:
    """Dodaje lub aktualizuje narzędzie (bez duplikatów — klucz to znormalizowany URL, najlepiej repo GitHub).
    Gwiazdki i ostatni push uzupełnia z GitHuba, gdy URL to repozytorium."""
    canonical = normalize_url(url)
    stars = last_push = None
    if github_repo_from_url(canonical):
        try:
            from .enrichers.github import GitHubClient

            repo = GitHubClient(settings.github_token).get_repo_by_url(canonical, with_readme=False)
            if repo:
                canonical, stars, last_push = normalize_url(repo.html_url), repo.stars, repo.pushed_at
        except Exception as exc:  # noqa: BLE001 — wzbogacenie jest opcjonalne
            logging.warning("GitHub niedostępny: %s", exc)
    rec = ToolRecord(canonical_url=canonical, name=name, category=category, summary_short=summary_short,
                     description_detailed=description_detailed, use_cases=use_cases or [],
                     tech_stack=tech_stack or [], deployment_type=deployment_type, tags=tags or [],
                     github_stars=stars, github_last_push=last_push)
    with _conn() as c:
        with tx(c):
            tool_id, created = upsert_tool(c, rec)
            link_type = "github" if detect_platform(canonical) == "github" else "homepage"
            add_link(c, tool_id, canonical, link_type)
        try:
            export_tool(c, settings.md_dir, tool_id)
        except OSError as exc:
            logging.warning("eksport Markdown nieudany: %s", exc)
        return {"created": created, "tool": get_tool(c, tool_id)}


def main() -> None:
    mcp.run("stdio")


if __name__ == "__main__":
    main()
