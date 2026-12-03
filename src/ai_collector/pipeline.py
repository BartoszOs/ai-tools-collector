"""Pełny pipeline: link → treść źródła → nazwy narzędzi → repo GitHub → opis Gemini → porównanie → SQLite → Markdown."""
from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass, field
from typing import Callable

from .config import Settings
from .db import tx
from .enrichers.comparator import BetterMatch, ToolRecord, add_link, check_better, link_source, upsert_source, \
    upsert_tool
from .enrichers.github import GitHubClient, RepoInfo
from .enrichers.llm_analyzer import GeminiAnalyzer, ToolMention, make_whisper_transcriber
from .exporters.markdown import export_all
from .extractors import ExtractedSource, GenericWebExtractor, get_extractor
from .url_utils import detect_platform, github_repo_from_url, normalize_url, slugify

log = logging.getLogger(__name__)
MIN_REPO_CONFIDENCE = 0.6


class PermanentError(Exception):
    """Błąd, którego ponawianie nic nie da (zły link, brak konfiguracji)."""


@dataclass
class ToolOutcome:
    tool_id: int
    name: str
    slug: str
    canonical_url: str
    created: bool
    category: str | None
    summary_short: str | None
    stars: int | None
    better: BetterMatch | None = None
    archived_repo: bool = False


@dataclass
class PipelineResult:
    source_url: str
    platform: str
    title: str | None
    outcomes: list[ToolOutcome] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def better_messages(self) -> list[str]:
        return [o.better.message for o in self.outcomes if o.better]

    def summary(self) -> str:
        head = f"✅ {self.title or self.source_url} ({self.platform})"
        lines = [head]
        if not self.outcomes:
            lines.append("Nie znalazłem w tym źródle żadnego narzędzia do zapisania.")
        for o in self.outcomes:
            state = "nowe" if o.created else "zaktualizowane"
            stars = f" · ★{o.stars}" if o.stars is not None else ""
            lines.append(f"\n• {o.name} — {state} · {o.category or '-'}{stars}")
            if o.summary_short:
                lines.append(f"  {o.summary_short}")
            lines.append(f"  {o.canonical_url}")
            if o.archived_repo:
                lines.append("  ⚠️ repozytorium jest zarchiwizowane")
            if o.better:
                lines.append(f"  ⚠️ {o.better.message} — {o.better.reason}")
        if self.notes:
            lines.append("\nℹ️ " + "\nℹ️ ".join(self.notes))
        return "\n".join(lines)


class Pipeline:
    def __init__(self, settings: Settings, conn: sqlite3.Connection, analyzer: GeminiAnalyzer | None = None,
                 github: GitHubClient | None = None,
                 extractor_factory: Callable[[str], object] | None = None):
        self.settings = settings
        self.conn = conn
        if analyzer is None:
            if not settings.gemini_api_key:
                raise PermanentError("Brak GEMINI_API_KEY w /etc/ai-tools-collector/env")
            analyzer = GeminiAnalyzer(settings.gemini_api_key, settings.gemini_model)
        self.analyzer = analyzer
        self.github = github or GitHubClient(settings.github_token)
        self.extractor_factory = extractor_factory or self._default_extractor

    # --- konfiguracja ekstraktorów ---------------------------------------------------------

    def _transcriber(self):
        mode = self.settings.audio_transcription
        if mode == "off":
            return None
        if mode in ("auto", "whisper"):
            t = make_whisper_transcriber()
            if t or mode == "whisper":
                return t
        return self.analyzer.transcribe  # auto bez whisper → Gemini

    def _default_extractor(self, platform: str):
        return get_extractor(platform, cookies_file=self.settings.ytdlp_cookies_file,
                             transcriber=self._transcriber(), max_audio_seconds=self.settings.max_audio_seconds)

    # --- kroki ------------------------------------------------------------------------------

    def _resolve_repo(self, m: ToolMention, gh_links: dict[tuple[str, str], str]) -> RepoInfo | None:
        if m.github_url and github_repo_from_url(m.github_url):
            repo = self.github.get_repo_by_url(m.github_url)
            if repo:
                return repo
        want = slugify(m.name)
        for (owner, name), _ in gh_links.items():
            if slugify(name) == want or want in slugify(name) or slugify(name) in want:
                repo = self.github.get_repo(owner, name)
                if repo:
                    return repo
        cands = self.github.search_repos(m.name)
        if not cands:
            return None
        choice = self.analyzer.choose_repo(m.name, m.context, [c.brief() for c in cands])
        if not choice.full_name or choice.confidence < MIN_REPO_CONFIDENCE:
            return None
        if choice.full_name not in {c.full_name for c in cands}:
            return None
        return self.github.get_repo(*choice.full_name.split("/", 1))

    def _page_text(self, url: str) -> str | None:
        try:
            src = GenericWebExtractor().extract(url)
            return f"{src.title or ''}\n{src.description or ''}\n{src.transcript or ''}"
        except Exception as exc:  # noqa: BLE001
            log.info("strona %s niedostępna: %s", url, exc)
            return None

    def run(self, url: str) -> PipelineResult:
        url_n = normalize_url(url)
        platform = detect_platform(url_n)
        log.info("start %s (%s)", url_n, platform)

        resolved: list[tuple[ToolMention, RepoInfo | None]] = []
        if platform == "github":
            repo = self.github.get_repo_by_url(url_n)
            if repo is None:
                raise PermanentError(f"Nie ma takiego repozytorium: {url_n}")
            source = ExtractedSource(url=url_n, platform="github", title=repo.full_name,
                                     author_handle=repo.full_name.split("/")[0], description=repo.description)
            resolved.append((ToolMention(name=repo.full_name.split("/")[1], github_url=repo.html_url,
                                         context=repo.description or ""), repo))
        else:
            source = self.extractor_factory(platform).extract(url_n)
            mentions = self.analyzer.identify_tools(source.text_for_llm(), self.settings.max_tools_per_source)
            gh_links = {}
            for link in source.candidate_links:
                parsed = github_repo_from_url(link)
                if parsed:
                    gh_links.setdefault(parsed, link)
            used = set()
            for m in mentions:
                repo = self._resolve_repo(m, gh_links)
                if repo:
                    used.add(repo.full_name.lower())
                resolved.append((m, repo))
            # repozytoria z opisu, których LLM nie nazwał — też są rekomendacją autora
            for (owner, name), link in gh_links.items():
                if len(resolved) >= self.settings.max_tools_per_source:
                    break
                if f"{owner}/{name}".lower() in used:
                    continue
                repo = self.github.get_repo(owner, name)
                if repo and repo.full_name.lower() not in used:
                    used.add(repo.full_name.lower())
                    resolved.append((ToolMention(name=name, github_url=link, context="link w opisie"), repo))

        # zwykła strona jednego narzędzia: gdy LLM nie podał adresu, sama strona jest jego adresem
        if platform == "other" and len(resolved) == 1:
            m, repo = resolved[0]
            if repo is None and not m.homepage_url:
                resolved[0] = (m.model_copy(update={"homepage_url": source.url}), None)

        result = PipelineResult(source_url=source.url, platform=platform, title=source.title,
                                notes=list(source.notes))
        with tx(self.conn):
            source_id = upsert_source(self.conn, source_url=source.url, platform=platform, title=source.title,
                                      author_handle=source.author_handle, raw_description=source.description,
                                      transcript=source.transcript)

        for m, repo in resolved:
            try:
                outcome = self._store_tool(m, repo, source, source_id)
            except PermanentError as exc:
                result.notes.append(str(exc))
                continue
            if outcome:
                result.outcomes.append(outcome)

        stats = export_all(self.conn, self.settings.md_dir)
        log.info("koniec %s: %d narzędzi, eksport %s", url_n, len(result.outcomes), stats)
        return result

    def _store_tool(self, m: ToolMention, repo: RepoInfo | None, source: ExtractedSource,
                    source_id: int) -> ToolOutcome | None:
        homepage = m.homepage_url or (repo.homepage if repo else None)
        if repo:
            canonical = normalize_url(repo.html_url)
        elif homepage:
            canonical = normalize_url(homepage)
        else:
            raise PermanentError(f"{m.name}: nie znalazłem repozytorium ani strony — pominięto")

        page_text = self._page_text(homepage) if (homepage and not repo) else None
        analysis = self.analyzer.analyze_tool(
            m.name, f"{source.title or ''}\n{m.context}\n\n{source.text_for_llm(6000)}",
            repo.brief() if repo else None, repo.readme if repo else None, page_text,
        )
        rec = ToolRecord(
            canonical_url=canonical, name=analysis.name or m.name, category=analysis.category,
            summary_short=analysis.summary_short, description_detailed=analysis.description_detailed,
            use_cases=analysis.use_cases, tech_stack=analysis.tech_stack,
            deployment_type=analysis.deployment_type, tags=analysis.tags,
            github_stars=repo.stars if repo else None, github_last_push=repo.pushed_at if repo else None,
        )
        better = check_better(self.conn, self.analyzer, rec)
        if better:
            rec.status = "alternative"
        with tx(self.conn):
            tool_id, created = upsert_tool(self.conn, rec)
            if repo:
                add_link(self.conn, tool_id, normalize_url(repo.html_url), "github")
            if homepage:
                add_link(self.conn, tool_id, normalize_url(homepage), "homepage")
            add_link(self.conn, tool_id, source.url, "source")
            link_source(self.conn, tool_id, source_id, m.context)
            slug = self.conn.execute("SELECT slug FROM tools WHERE id = ?", (tool_id,)).fetchone()[0]
        return ToolOutcome(tool_id=tool_id, name=rec.name, slug=slug, canonical_url=canonical, created=created,
                           category=rec.category, summary_short=rec.summary_short, stars=rec.github_stars,
                           better=better, archived_repo=bool(repo and repo.archived))
