"""GitHub REST API: metadane repozytorium, README i wyszukiwanie repozytoriów po nazwie narzędzia."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from urllib.parse import quote, urlsplit

import httpx

from ..url_utils import github_repo_from_url

log = logging.getLogger(__name__)
API = "https://api.github.com"
MAX_README_CHARS = 30_000


@dataclass
class RepoInfo:
    full_name: str
    html_url: str
    description: str | None = None
    stars: int = 0
    pushed_at: str | None = None
    homepage: str | None = None
    language: str | None = None
    topics: list[str] = field(default_factory=list)
    archived: bool = False
    readme: str | None = None
    default_branch: str | None = None
    subpath: str | None = None      # folder w repo (np. skill w większym repozytorium)
    found_via: str | None = None    # "code-search" / "web", gdy repo znalezione bez linku i nie po nazwie

    @property
    def location_url(self) -> str:
        """Adres repo albo konkretnego folderu (dla skilla w większym repozytorium)."""
        if self.subpath:
            return f"{self.html_url.rstrip('/')}/tree/{self.default_branch or 'HEAD'}/{self.subpath}"
        return self.html_url

    @classmethod
    def from_api(cls, d: dict) -> "RepoInfo":
        return cls(
            full_name=d["full_name"],
            html_url=d["html_url"],
            description=d.get("description"),
            stars=int(d.get("stargazers_count") or 0),
            pushed_at=d.get("pushed_at"),
            homepage=d.get("homepage") or None,
            language=d.get("language"),
            topics=list(d.get("topics") or []),
            archived=bool(d.get("archived")),
            default_branch=d.get("default_branch") or None,
        )

    def brief(self) -> str:
        return (f"{self.full_name}{'/' + self.subpath if self.subpath else ''} ★{self.stars} · {self.language or '-'} · push {self.pushed_at or '-'}"
                f"{' · ARCHIWUM' if self.archived else ''}\n  {self.description or ''}")


_DOC_FILES = ("SKILL.md", "README.md", "readme.md", "Skill.md")


def parse_github_location(url: str) -> tuple[str, str, str | None] | None:
    """(owner, repo, ścieżka folderu albo None) z linku GitHub, także /tree/<ref>/<ścieżka> i /blob/..."""
    parsed = github_repo_from_url(url)
    if not parsed:
        return None
    segs = [s for s in urlsplit(url if "://" in url else "https://" + url).path.split("/") if s]
    path = None
    if len(segs) > 4 and segs[2] in ("tree", "blob"):
        parts = segs[4:]
        if segs[2] == "blob" and parts and "." in parts[-1]:
            parts = parts[:-1]  # plik (np. SKILL.md) → jego folder
        path = "/".join(parts) or None
    if path and (".." in path.split("/") or not re.fullmatch(r"[\w.\-/@+ %]+", path)):
        path = None
    return parsed[0], parsed[1], path


class GitHubClient:
    def __init__(self, token: str = "", http: httpx.Client | None = None):
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
                   "User-Agent": "ai-tools-collector"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self.has_token = bool(token)
        self.http = http or httpx.Client(base_url=API, timeout=30, headers=headers, follow_redirects=True)

    def get_repo(self, owner: str, repo: str, with_readme: bool = True) -> RepoInfo | None:
        r = self.http.get(f"/repos/{owner}/{repo}")
        if r.status_code == 404:
            return None
        r.raise_for_status()
        info = RepoInfo.from_api(r.json())
        if with_readme:
            info.readme = self.get_readme(*info.full_name.split("/", 1))
        return info

    def get_repo_by_url(self, url: str, with_readme: bool = True) -> RepoInfo | None:
        parsed = github_repo_from_url(url)
        return self.get_repo(*parsed, with_readme=with_readme) if parsed else None

    def get_readme(self, owner: str, repo: str) -> str | None:
        r = self.http.get(f"/repos/{owner}/{repo}/readme", headers={"Accept": "application/vnd.github.raw+json"})
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.text[:MAX_README_CHARS]

    def search_repos_raw(self, q: str, limit: int = 5) -> list[RepoInfo]:
        """Wyszukiwanie repozytoriów dokładnie tym zapytaniem (np. 'user:cloudflare audit')."""
        r = self.http.get("/search/repositories", params={"q": q, "sort": "stars", "order": "desc", "per_page": limit})
        if r.status_code in (403, 422, 429):
            log.warning("GitHub search %s: %s", r.status_code, r.text[:200])
            return []
        r.raise_for_status()
        return [RepoInfo.from_api(i) for i in r.json().get("items", [])][:limit]

    def owner_exists(self, login: str) -> bool:
        if not re.fullmatch(r"[A-Za-z0-9-]{2,39}", login):
            return False
        return self.http.get(f"/users/{login}").status_code == 200

    def search_repos(self, query: str, limit: int = 6) -> list[RepoInfo]:
        """Szuka repozytoriów po nazwie narzędzia (najpierw dopasowanie w nazwie, potem ogólne)."""
        results: dict[str, RepoInfo] = {}
        for q in (f"{query} in:name", query):
            r = self.http.get("/search/repositories", params={"q": q, "sort": "stars", "order": "desc",
                                                               "per_page": limit})
            if r.status_code in (403, 422, 429):
                log.warning("GitHub search %s: %s", r.status_code, r.text[:200])
                break
            r.raise_for_status()
            for item in r.json().get("items", []):
                results.setdefault(item["full_name"], RepoInfo.from_api(item))
            if len(results) >= limit:
                break
        return sorted(results.values(), key=lambda x: x.stars, reverse=True)[:limit]

    def path_doc(self, owner: str, repo: str, path: str) -> str | None:
        """Treść SKILL.md/README.md z folderu (albo samego pliku); None, gdy ścieżki nie ma."""
        r = self.http.get(f"/repos/{owner}/{repo}/contents/{quote(path)}")
        if r.status_code == 404:
            return None
        r.raise_for_status()
        data = r.json()
        if isinstance(data, dict):  # pojedynczy plik
            files = [data]
        else:
            names = {i.get("name"): i for i in data if i.get("type") == "file"}
            files = [names[n] for n in _DOC_FILES if n in names]
            if not files:
                return ""  # folder istnieje, ale bez opisu
        raw = self.http.get(f"/repos/{owner}/{repo}/contents/{quote(files[0]['path'])}",
                            headers={"Accept": "application/vnd.github.raw+json"})
        return raw.text[:MAX_README_CHARS] if raw.status_code == 200 else ""

    def search_code(self, query: str, limit: int = 8) -> list[tuple[str, str]]:
        """Wyszukiwanie w kodzie (wymaga tokenu GitHub): lista (owner/repo, ścieżka pliku)."""
        if not self.has_token:
            return []
        r = self.http.get("/search/code", params={"q": query, "per_page": limit})
        if r.status_code in (401, 403, 422, 429):
            log.warning("GitHub code search %s: %s", r.status_code, r.text[:200])
            return []
        r.raise_for_status()
        return [(i["repository"]["full_name"], i["path"]) for i in r.json().get("items", [])][:limit]
