"""GitHub REST API: metadane repozytorium, README i wyszukiwanie repozytoriów po nazwie narzędzia."""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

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
        )

    def brief(self) -> str:
        return (f"{self.full_name} ★{self.stars} · {self.language or '-'} · push {self.pushed_at or '-'}"
                f"{' · ARCHIWUM' if self.archived else ''}\n  {self.description or ''}")


class GitHubClient:
    def __init__(self, token: str = "", http: httpx.Client | None = None):
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
                   "User-Agent": "ai-tools-collector"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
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
