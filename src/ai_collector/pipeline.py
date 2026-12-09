"""Pełny pipeline: link → treść źródła → nazwy narzędzi → repo GitHub → opis Gemini → porównanie → SQLite → Markdown."""
from __future__ import annotations

import logging
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Callable

from .config import Settings
from .db import tx
from .enrichers.comparator import BetterMatch, ToolRecord, add_link, check_better_many, link_source, upsert_source, \
    upsert_tool
from .enrichers.github import GitHubClient, RepoInfo, parse_github_location
from .enrichers.llm_analyzer import GeminiAnalyzer, ToolAnalysis, ToolInput, ToolMention, \
    make_whisper_transcriber
from .exporters.markdown import export_all
from .extractors import ExtractedSource, GenericWebExtractor, get_extractor
from .url_utils import detect_platform, github_repo_from_url, normalize_url, slugify

log = logging.getLogger(__name__)
MIN_REPO_CONFIDENCE = 0.6
DEEP_SEARCH_CONFIDENCE = 0.75  # bez linku i nie po nazwie — wymagamy większej pewności
_VIA = {"web": "znalezione przez wyszukiwarkę", "code-search": "znalezione w kodzie GitHub (SKILL.md)",
        "github-search": "znalezione szerszym wyszukiwaniem GitHub"}
_STOP_WORDS = {"skill", "skills", "claude", "code", "plugin", "the", "for", "and", "tool", "agent", "mcp",
               "server", "with", "app", "open", "source"}


def _key_words(name: str) -> set[str]:
    words = {w for w in re.split(r"[^a-z0-9]+", slugify(name).replace("-", " ")) if len(w) >= 3}
    return words - _STOP_WORDS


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
    found_via: str | None = None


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
            if o.found_via in _VIA:
                lines.append(f"  🔎 nie było linku — {_VIA[o.found_via]}, warto sprawdzić")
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
                 extractor_factory: Callable[[str], object] | None = None,
                 web_search: Callable[[str, int], list[tuple[str, str]]] | None | bool = True):
        self.settings = settings
        self.conn = conn
        if analyzer is None:
            if not settings.gemini_api_key:
                raise PermanentError("Brak GEMINI_API_KEY w /etc/ai-tools-collector/env")
            analyzer = GeminiAnalyzer(settings.gemini_api_key, settings.gemini_model,
                                      video_resolution=settings.video_resolution)
        self.analyzer = analyzer
        self.github = github or GitHubClient(settings.github_token)
        self.extractor_factory = extractor_factory or self._default_extractor
        if web_search is True:
            from .enrichers.web_search import search_web
            web_search = search_web
        self.web_search = web_search or None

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

    def _video_reader(self):
        if self.settings.video_reading == "off":
            return None
        return getattr(self.analyzer, "read_video", None)

    def _default_extractor(self, platform: str):
        return get_extractor(platform, cookies_file=self.settings.ytdlp_cookies_file,
                             transcriber=self._transcriber(), max_audio_seconds=self.settings.max_audio_seconds,
                             video_reader=self._video_reader(), max_video_seconds=self.settings.max_video_seconds)

    # --- kroki ------------------------------------------------------------------------------

    def _resolve_repo(self, m: ToolMention, gh_links: dict[tuple[str, str], str]
                      ) -> tuple[RepoInfo | None, ToolMention]:
        repo = self._resolve_by_name(m, gh_links)
        if repo and m.author and not m.github_url:
            owner = slugify(m.author).replace("-", "")
            if owner and repo.full_name.split("/")[0].lower().replace("-", "") != owner:
                # po nazwie wyszło repo kogoś innego niż autor ze źródła — sprawdź najpierw u autora
                deep, m2 = self._deep_search(m)
                if deep and deep.full_name.split("/")[0].lower().replace("-", "") == owner:
                    return deep, m2
        if repo or m.homepage_url:
            return repo, m
        return self._deep_search(m)

    def _resolve_by_name(self, m: ToolMention, gh_links: dict[tuple[str, str], str]) -> RepoInfo | None:
        if m.github_url and github_repo_from_url(m.github_url):
            repo = self._repo_at(m.github_url)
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

    def _repo_at(self, url: str, via: str | None = None) -> RepoInfo | None:
        """Repo (i ewentualnie folder w nim) pod adresem GitHub; None, gdy repo lub folder nie istnieje."""
        loc = parse_github_location(url)
        if not loc:
            return None
        owner, name, path = loc
        repo = self.github.get_repo(owner, name)
        if repo is None:
            return None
        if path and hasattr(self.github, "path_doc"):
            doc = self.github.path_doc(*repo.full_name.split("/", 1), path)
            if doc is None:
                return None
            repo.subpath = path
            if doc:
                repo.readme = doc
        repo.found_via = via
        return repo

    def _plausible(self, m: ToolMention, repo: RepoInfo) -> bool:
        """Czy znalezione repo/folder pasuje do nazwy (ochrona przed przypadkowym trafieniem wyszukiwarki).

        Wszystkie znaczące słowa nazwy muszą być w nazwie repo/folderu albo w jego opisie. Dla trafienia z
        wyszukiwania w kodzie (SKILL.md, w którym pada nazwa) wystarczy też treść opisu skilla."""
        words = _key_words(m.name)
        if not words:
            return True
        hay = " ".join([repo.full_name, repo.subpath or "", repo.description or ""]).lower()
        if repo.found_via == "code-search":
            hay += " " + (repo.readme or "")[:3000].lower()
        hay = hay.replace("-", " ").replace("_", " ")
        return all(w in hay for w in words)

    def _deep_search(self, m: ToolMention) -> tuple[RepoInfo | None, ToolMention]:
        """Gdy po nazwie nic nie ma: skill w kodzie GitHub (SKILL.md), potem wyszukiwarka Google przez Gemini."""
        # 1) kod GitHub: plik SKILL.md, w którym pada nazwa (tylko z tokenem GitHub)
        search_code = getattr(self.github, "search_code", None)
        if search_code:
            hits = []
            owner = slugify(m.author or "").replace("-", "")
            if owner:  # najpierw oryginał u autora, potem wszędzie (kopie w zbiorach skilli są częste)
                hits = search_code(f'"{m.name}" filename:SKILL.md user:{owner}')
            if not hits:
                hits = search_code(f'"{m.name}" filename:SKILL.md')
            folders: dict[str, str] = {}
            for full, path in hits:
                folder = path.rsplit("/", 1)[0] if "/" in path else ""
                folders.setdefault(f"{full}/{folder}".rstrip("/"), full)
            if folders:
                briefs = [f"{k} (plik SKILL.md)" for k in folders]
                choice = self.analyzer.choose_repo(m.name, m.context, briefs)
                if choice.full_name in folders and choice.confidence >= MIN_REPO_CONFIDENCE:
                    full = folders[choice.full_name]
                    sub = choice.full_name[len(full) + 1:]
                    url = f"https://github.com/{full}" + (f"/tree/HEAD/{sub}" if sub else "")
                    repo = self._repo_at(url, via="code-search")
                    if repo and self._plausible(m, repo):
                        return repo, m
        # 2) szersze szukanie repozytoriów: słowa kluczowe i organizacja autora, 3) wyszukiwarka internetowa
        cands: dict[str, tuple[str, str]] = {}  # klucz "owner/repo[/folder]" → (adres, sposób)
        brief: dict[str, str] = {}
        for repo in self._github_variants(m):
            cands.setdefault(repo.full_name, (repo.html_url, "github-search"))
            brief.setdefault(repo.full_name, repo.brief())
        if self.web_search:
            for url, title in self.web_search(f"{m.name} site:github.com", 8):
                loc = parse_github_location(url)
                if not loc:
                    continue
                key = f"{loc[0]}/{loc[1]}" + (f"/{loc[2]}" if loc[2] else "")
                cands.setdefault(key, (url, "web"))
                brief.setdefault(key, f"{key} — {title}")
        if not cands:
            return None, m
        keys = list(cands)[:10]
        choice = self.analyzer.choose_repo(m.name, m.context, [brief[k] for k in keys])
        picked = (choice.full_name or "").strip().strip("/")
        if picked not in cands or choice.confidence < DEEP_SEARCH_CONFIDENCE:
            return None, m
        url, via = cands[picked]
        repo = self._repo_at(url, via=via)
        if repo and self._plausible(m, repo):
            log.info("%s: znalezione (%s) → %s", m.name, via, repo.location_url)
            return repo, m
        return None, m

    def _github_variants(self, m: ToolMention) -> list[RepoInfo]:
        """Repozytoria z wyszukiwarki GitHub dla oczyszczonej nazwy i dla organizacji autora."""
        search = getattr(self.github, "search_repos_raw", None)
        if not search:
            return []
        name = re.sub(r"[\'’]s\b", "", m.name)
        words = [w for w in re.split(r"[^\w-]+", name.lower()) if len(w) >= 3]
        owners = []
        if m.author:
            owners.append(m.author)
        owners += [w for w in words if w not in _STOP_WORDS][:2]
        found: list[RepoInfo] = []
        tried = set()
        for owner in owners:
            o = slugify(owner).replace("-", "")
            if not o or o in tried:
                continue
            tried.add(o)
            if self.github.owner_exists(o):
                rest = [w for w in words if w != o and w not in ("skill", "skills", "plugin")]
                found += search(f"user:{o} {' '.join(rest)}".strip(), 5)
                if found:
                    break
        found += search(" ".join(words), 5)
        return found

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
                repo, m = self._resolve_repo(m, gh_links)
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

        prepared = []
        for m, repo in resolved:
            try:
                prepared.append(self._prepare_tool(m, repo))
            except PermanentError as exc:
                result.notes.append(str(exc))
        analyses = self._analyze_batch(prepared, source)
        recs = [self._record(prep, source, a) for prep, a in zip(prepared, analyses)]
        betters = check_better_many(self.conn, self.analyzer, recs)
        for prep, rec, better in zip(prepared, recs, betters):
            try:
                outcome = self._store_tool(prep, rec, better, source, source_id)
            except PermanentError as exc:
                result.notes.append(str(exc))
                continue
            if outcome:
                result.outcomes.append(outcome)

        stats = export_all(self.conn, self.settings.md_dir)
        log.info("koniec %s: %d narzędzi, eksport %s", url_n, len(result.outcomes), stats)
        return result

    def _prepare_tool(self, m: ToolMention, repo: RepoInfo | None) -> dict:
        homepage = m.homepage_url or (repo.homepage if repo else None)
        if repo and repo.subpath:
            canonical = normalize_url(repo.html_url) + "/tree/" + (repo.default_branch or "HEAD") + "/" + repo.subpath
        elif repo:
            canonical = normalize_url(repo.html_url)
        elif homepage:
            canonical = normalize_url(homepage)
        else:
            raise PermanentError(f"{m.name}: nie znalazłem repozytorium ani strony — pominięto")

        page_text = self._page_text(homepage) if (homepage and not repo) else None
        return {"m": m, "repo": repo, "homepage": homepage, "canonical": canonical, "page_text": page_text}

    def _analyze_batch(self, prepared: list[dict], source: ExtractedSource) -> list[ToolAnalysis | None]:
        """Opis wszystkich narzędzi ze źródła jednym zapytaniem; braki uzupełnia _store_tool pojedynczo."""
        batch = getattr(self.analyzer, "analyze_tools", None)
        if batch is None or len(prepared) < 2:
            return [None] * len(prepared)
        items = [ToolInput(name=p["m"].name, context=p["m"].context,
                           repo_brief=p["repo"].brief() if p["repo"] else None,
                           readme=p["repo"].readme if p["repo"] else None, page_text=p["page_text"])
                 for p in prepared]
        try:
            out = batch(f"{source.title or ''}\n\n{source.text_for_llm(6000)}", items)
        except Exception as exc:  # noqa: BLE001 — zapas: opis pojedynczo
            if getattr(exc, "code", None) == 429:
                raise  # wyczerpany limit — pojedyncze zapytania tylko by go dobijały
            log.warning("opis zbiorczy nieudany (%s) — opisuję pojedynczo", exc)
            return [None] * len(prepared)
        missing = sum(a is None for a in out)
        if missing:
            log.info("opis zbiorczy: brak %d z %d — uzupełniam pojedynczo", missing, len(prepared))
        return list(out) + [None] * (len(prepared) - len(out))

    def _record(self, prep: dict, source: ExtractedSource, analysis: ToolAnalysis | None) -> ToolRecord:
        m, repo = prep["m"], prep["repo"]
        if analysis is None:
            analysis = self.analyzer.analyze_tool(
                m.name, f"{source.title or ''}\n{m.context}\n\n{source.text_for_llm(6000)}",
                repo.brief() if repo else None, repo.readme if repo else None, prep["page_text"],
            )
        return ToolRecord(
            canonical_url=prep["canonical"], name=analysis.name or m.name, category=analysis.category,
            summary_short=analysis.summary_short, description_detailed=analysis.description_detailed,
            use_cases=analysis.use_cases, tech_stack=analysis.tech_stack,
            deployment_type=analysis.deployment_type, tags=analysis.tags,
            github_stars=repo.stars if repo else None, github_last_push=repo.pushed_at if repo else None,
        )

    def _store_tool(self, prep: dict, rec: ToolRecord, better: BetterMatch | None, source: ExtractedSource,
                    source_id: int) -> ToolOutcome | None:
        m, repo, homepage, canonical = prep["m"], prep["repo"], prep["homepage"], prep["canonical"]
        if better:
            rec.status = "alternative"
        with tx(self.conn):
            tool_id, created = upsert_tool(self.conn, rec)
            if repo:
                add_link(self.conn, tool_id, normalize_url(repo.html_url), "github")
                if repo.subpath:
                    add_link(self.conn, tool_id, canonical, "skill")
            if homepage:
                add_link(self.conn, tool_id, normalize_url(homepage), "homepage")
            add_link(self.conn, tool_id, source.url, "source")
            link_source(self.conn, tool_id, source_id, m.context)
            slug = self.conn.execute("SELECT slug FROM tools WHERE id = ?", (tool_id,)).fetchone()[0]
        return ToolOutcome(tool_id=tool_id, name=rec.name, slug=slug, canonical_url=canonical, created=created,
                           category=rec.category, summary_short=rec.summary_short, stars=rec.github_stars,
                           better=better, archived_repo=bool(repo and repo.archived),
                           found_via=repo.found_via if repo else None)
