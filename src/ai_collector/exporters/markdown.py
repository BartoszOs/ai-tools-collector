"""Eksport narzędzi z SQLite do plików Markdown z frontmatterem YAML (yaml.safe_dump)."""
from __future__ import annotations

import os
import sqlite3
import tempfile
from pathlib import Path

import yaml

from ..repository import get_tool

FRONT_FIELDS = ("id", "name", "slug", "canonical_url", "category", "deployment_type", "status", "tags",
                "tech_stack", "use_cases", "github_stars", "github_last_push", "created_at", "updated_at")


def render_tool(tool: dict) -> str:
    front = {k: tool.get(k) for k in FRONT_FIELDS}
    front["links"] = [{"url": l["url"], "type": l["link_type"]} for l in tool.get("links", [])]
    front["sources"] = [s["source_url"] for s in tool.get("sources", [])]
    fm = yaml.safe_dump(front, allow_unicode=True, sort_keys=False, default_flow_style=False, width=120)
    body = [f"# {tool['name']}", ""]
    if tool.get("summary_short"):
        body += [f"> {tool['summary_short']}", ""]
    if tool.get("description_detailed"):
        body += [tool["description_detailed"], ""]
    if tool.get("use_cases"):
        body += ["## Zastosowania", "", *[f"- {u}" for u in tool["use_cases"]], ""]
    if tool.get("links"):
        body += ["## Linki", "", *[f"- [{l['link_type']}]({l['url']})" for l in tool["links"]], ""]
    if tool.get("sources"):
        body += ["## Źródła", ""]
        for s in tool["sources"]:
            label = s.get("title") or s["source_url"]
            who = f" — {s['author_handle']}" if s.get("author_handle") else ""
            ctx = f": {s['extracted_context']}" if s.get("extracted_context") else ""
            body.append(f"- [{label}]({s['source_url']}) ({s['platform']}{who}){ctx}")
        body.append("")
    return f"---\n{fm}---\n\n" + "\n".join(body)


def _atomic_write(path: Path, text: str) -> bool:
    """Zapisuje tylko, gdy treść się zmieniła. Zwraca True przy zapisie."""
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return False
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".md")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
    return True


def export_tool(conn: sqlite3.Connection, out_dir: Path, key: str | int) -> Path | None:
    tool = get_tool(conn, key)
    if tool is None:
        return None
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{tool['slug']}.md"
    _atomic_write(path, render_tool(tool))
    return path


def export_all(conn: sqlite3.Connection, out_dir: Path) -> dict[str, int]:
    """Pełny eksport; usuwa pliki narzędzi, których nie ma już w bazie. Zwraca liczniki."""
    out_dir.mkdir(parents=True, exist_ok=True)
    written = unchanged = 0
    keep = set()
    for (tool_id,) in conn.execute("SELECT id FROM tools ORDER BY id").fetchall():
        tool = get_tool(conn, tool_id)
        path = out_dir / f"{tool['slug']}.md"
        keep.add(path.name)
        if _atomic_write(path, render_tool(tool)):
            written += 1
        else:
            unchanged += 1
    removed = 0
    for p in out_dir.glob("*.md"):
        if p.name not in keep:
            p.unlink()
            removed += 1
    return {"written": written, "unchanged": unchanged, "removed": removed}
