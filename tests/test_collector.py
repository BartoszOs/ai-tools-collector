"""Testy bez sieci i bez sekretów: URL-e, baza, wyszukiwanie, porównanie, kolejka, eksport, pipeline, MCP."""
from __future__ import annotations

import asyncio
import importlib
import json
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from ai_collector import ingest_queue as q
from ai_collector.config import Settings
from ai_collector.db import open_initialized, tx
from ai_collector.enrichers.comparator import ToolRecord, better_tool_message, check_better, find_candidates, \
    upsert_tool
from ai_collector.enrichers.github import RepoInfo
from ai_collector.enrichers.llm_analyzer import ComparisonVerdict, RepoChoice, ToolAnalysis, ToolMention
from ai_collector.exporters.markdown import export_all
from ai_collector.extractors import ExtractedSource
from ai_collector.pipeline import Pipeline
from ai_collector.repository import get_tool, list_tools, search_tools
from ai_collector.url_utils import detect_platform, extract_urls, github_repo_from_url, normalize_url


@pytest.fixture
def conn(tmp_path):
    c = open_initialized(tmp_path / "t.db")
    yield c
    c.close()


# --- url_utils -------------------------------------------------------------------------------

@pytest.mark.parametrize("url,platform", [
    ("https://youtu.be/abc123", "youtube"),
    ("https://m.youtube.com/shorts/xyz", "youtube"),
    ("https://www.instagram.com/reel/C1/?igsh=xx", "instagram"),
    ("https://vm.tiktok.com/ZM123/", "tiktok"),
    ("https://github.com/ollama/ollama", "github"),
    ("https://example.com/tool", "other"),
])
def test_detect_platform(url, platform):
    assert detect_platform(url) == platform


def test_normalize_url():
    assert normalize_url("https://youtu.be/abc?si=TRACK") == "https://www.youtube.com/watch?v=abc"
    assert normalize_url("https://www.youtube.com/shorts/abc?feature=share") == "https://www.youtube.com/watch?v=abc"
    assert normalize_url("https://GitHub.com/Ollama/Ollama.git/tree/main?tab=readme") == "https://github.com/ollama/ollama"
    assert normalize_url("https://www.instagram.com/reel/C1x/?igsh=abc&utm_source=ig") == "https://instagram.com/reel/C1x"
    assert normalize_url("example.com/a/?utm_source=x&id=5#frag") == "https://example.com/a?id=5"


def test_extract_urls():
    text = "Zobacz https://github.com/a/b. oraz github.com/c/d, i (https://x.io/p?utm_medium=y)!"
    assert extract_urls(text) == ["https://github.com/a/b", "https://github.com/c/d", "https://x.io/p?utm_medium=y"]
    assert github_repo_from_url("https://github.com/features/copilot") is None
    assert github_repo_from_url("github.com/a/b") == ("a", "b")


# --- baza, upsert, wyszukiwanie --------------------------------------------------------------

def _rec(url="https://github.com/a/whisperx", name="WhisperX", **kw):
    base = dict(canonical_url=url, name=name, category="speech-to-text", summary_short="Szybka transkrypcja",
                use_cases=["transkrypcja podcastów", "napisy do filmów"], tech_stack=["Python"],
                deployment_type="self-hosted", tags=["whisper", "asr", "transcription"], github_stars=10000)
    base.update(kw)
    return ToolRecord(**base)


def test_upsert_no_duplicates(conn):
    with tx(conn):
        id1, created1 = upsert_tool(conn, _rec())
    with tx(conn):
        id2, created2 = upsert_tool(conn, _rec(summary_short="Nowy opis", github_stars=12000, tags=[]))
    assert (id1, created1, created2) == (id2, True, False)
    t = get_tool(conn, id1)
    assert t["summary_short"] == "Nowy opis" and t["github_stars"] == 12000
    assert t["tags"] == ["whisper", "asr", "transcription"]  # pusta lista nie kasuje tagów
    assert conn.execute("SELECT count(*) FROM tools").fetchone()[0] == 1


def test_slug_collision(conn):
    with tx(conn):
        upsert_tool(conn, _rec())
        upsert_tool(conn, _rec(url="https://github.com/b/whisperx"))
    assert {r[0] for r in conn.execute("SELECT slug FROM tools")} == {"whisperx", "whisperx-2"}


def test_search_and_list(conn):
    with tx(conn):
        upsert_tool(conn, _rec())
        upsert_tool(conn, _rec(url="https://github.com/c/ragflow", name="RAGFlow", category="rag",
                               summary_short="RAG na dokumentach PDF", tags=["rag", "pdf"], use_cases=["czat z PDF"]))
    hits = search_tools(conn, "rag pdf")
    assert [h["name"] for h in hits] == ["RAGFlow"]
    assert search_tools(conn, "whisper")[0]["name"] == "WhisperX"
    assert search_tools(conn, "") == []
    # brak narzędzia ze wszystkimi słowami → najlepsze częściowe trafienia, nic zupełnie obcego
    assert search_tools(conn, "whisper kubernetes")[0]["name"] == "WhisperX"
    assert search_tools(conn, "kubernetes terraform") == []
    assert len(list_tools(conn, category="rag")) == 1
    assert len(list_tools(conn, tag="asr")) == 1
    assert get_tool(conn, "ragflow")["category"] == "rag"


# --- porównanie ------------------------------------------------------------------------------

class FakeAnalyzer:
    def __init__(self, better_id=None):
        self.better_id = better_id
        self.compared = []

    def compare(self, new, cands):
        self.compared.append((new, cands))
        return ComparisonVerdict(better_tool_id=self.better_id, reason="dojrzalszy i aktywniej rozwijany")

    def identify_tools(self, text, max_tools=5):
        return [ToolMention(name="TinyASR", context="szybka transkrypcja lokalnie")]

    def choose_repo(self, name, context, briefs):
        return RepoChoice(full_name="x/tinyasr", confidence=0.9, reason="nazwa")

    def analyze_tool(self, name, ctx, repo_brief, readme, page_text=None):
        return ToolAnalysis(name="TinyASR", category="speech-to-text", summary_short="Mała transkrypcja",
                            description_detailed="Opis.", use_cases=["transkrypcja podcastów"],
                            tech_stack=["Python"], deployment_type="self-hosted", tags=["asr", "whisper"])


def test_better_tool_detection(conn):
    with tx(conn):
        best_id, _ = upsert_tool(conn, _rec())
    new = _rec(url="https://github.com/x/tinyasr", name="TinyASR", github_stars=40)
    assert [r["id"] for r in find_candidates(conn, category=new.category, tags=new.tags, use_cases=new.use_cases,
                                             exclude_url=new.canonical_url)] == [best_id]
    match = check_better(conn, FakeAnalyzer(better_id=best_id), new)
    assert match and match.message == "lepsze narzędzie [WhisperX] już jest w bazie"
    assert better_tool_message("X") == "lepsze narzędzie [X] już jest w bazie"
    assert check_better(conn, FakeAnalyzer(better_id=None), new) is None
    assert check_better(conn, FakeAnalyzer(better_id=999), new) is None  # id spoza kandydatów


def test_no_candidates_skips_llm(conn):
    fa = FakeAnalyzer(better_id=1)
    assert check_better(conn, fa, _rec(category="other", tags=["zzz"])) is None
    assert fa.compared == []


# --- kolejka ---------------------------------------------------------------------------------

def test_queue_lifecycle(conn):
    jid, dup = q.enqueue(conn, "https://youtu.be/a", 1, 2)
    assert not dup and q.enqueue(conn, "https://youtu.be/a")[1] is True
    job = q.claim_next(conn)
    assert job.id == jid and job.attempts == 1 and q.claim_next(conn) is None
    q.fail(conn, jid, "timeout", retry=True)
    assert q.claim_next(conn) is None  # odczekanie przed ponowieniem
    conn.execute("UPDATE ingest_queue SET next_attempt_at='2000-01-01T00:00:00Z'")
    job = q.claim_next(conn)
    assert job.attempts == 2
    assert q.reset_stale(conn) == 1
    job = q.claim_next(conn)
    q.finish(conn, job.id, "ok")
    assert conn.execute("SELECT status, result_summary FROM ingest_queue").fetchone()[:] == ("done", "ok")
    jid2, _ = q.enqueue(conn, "https://youtu.be/b")
    conn.execute("UPDATE ingest_queue SET status='processing', attempts=3 WHERE id=?", (jid2,))
    assert q.reset_stale(conn, 3) == 0
    assert conn.execute("SELECT status FROM ingest_queue WHERE id=?", (jid2,)).fetchone()[0] == "failed"


# --- eksport Markdown ------------------------------------------------------------------------

def test_markdown_export(conn, tmp_path):
    with tx(conn):
        upsert_tool(conn, _rec(name='Tool: "quoted"\nnewline'))
    out = tmp_path / "md"
    assert export_all(conn, out)["written"] == 1
    text = next(out.glob("*.md")).read_text()
    front = yaml.safe_load(text.split("---\n")[1])
    assert front["name"] == 'Tool: "quoted"\nnewline' and front["tags"] == ["whisper", "asr", "transcription"]
    assert export_all(conn, out) == {"written": 0, "unchanged": 1, "removed": 0}
    conn.execute("DELETE FROM tools")
    assert export_all(conn, out)["removed"] == 1


# --- pipeline end-to-end (bez sieci) ---------------------------------------------------------

class FakeGitHub:
    def __init__(self):
        self.repo = RepoInfo(full_name="x/tinyasr", html_url="https://github.com/x/tinyasr", description="ASR",
                             stars=40, pushed_at="2026-11-01T00:00:00Z", readme="# TinyASR")

    def get_repo_by_url(self, url, with_readme=True):
        return self.repo if "tinyasr" in url else None

    def get_repo(self, owner, name, with_readme=True):
        return self.repo if name.lower() == "tinyasr" else None

    def search_repos(self, query, limit=6):
        return [self.repo]


class FakeExtractor:
    def extract(self, url):
        return ExtractedSource(url=normalize_url(url), platform="youtube", title="5 narzędzi AI",
                               author_handle="@kanal", description="Polecam TinyASR")


def test_pipeline_end_to_end(conn, tmp_path):
    with tx(conn):
        best_id, _ = upsert_tool(conn, _rec())
    st = replace(Settings(), db_path=tmp_path / "t.db", md_dir=tmp_path / "md")
    pipe = Pipeline(st, conn, analyzer=FakeAnalyzer(better_id=best_id), github=FakeGitHub(),
                    extractor_factory=lambda platform: FakeExtractor())
    res = pipe.run("https://youtu.be/vid?si=abc")
    assert len(res.outcomes) == 1 and res.outcomes[0].created
    assert "lepsze narzędzie [WhisperX] już jest w bazie" in res.summary()
    tool = get_tool(conn, "tinyasr")
    assert tool["status"] == "alternative" and tool["github_stars"] == 40
    assert {l["link_type"] for l in tool["links"]} == {"github", "source"}
    assert tool["sources"][0]["source_url"] == "https://www.youtube.com/watch?v=vid"
    assert (tmp_path / "md" / "tinyasr.md").exists()
    # drugi raz ten sam link → bez duplikatów
    res2 = pipe.run("https://youtu.be/vid")
    assert not res2.outcomes[0].created
    assert conn.execute("SELECT count(*) FROM tools").fetchone()[0] == 2


# --- MCP i bot -------------------------------------------------------------------------------

def test_mcp_server_tools(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_TOOLS_DB_PATH", str(tmp_path / "mcp.db"))
    monkeypatch.setenv("TOOLS_MD_DIR", str(tmp_path / "md"))
    import ai_collector.mcp_server as m

    m = importlib.reload(m)
    names = {t.name for t in asyncio.run(m.mcp.list_tools())}
    assert names == {"search_ai_tools", "list_ai_tools", "get_ai_tool", "add_ai_tool"}
    res = m.add_ai_tool(url="https://example.com/tool?utm_source=x", name="Example", summary_short="Test",
                        category="rag", tags=["rag"])
    assert res["created"] and res["tool"]["canonical_url"] == "https://example.com/tool"
    assert m.search_ai_tools("rag")[0]["name"] == "Example"
    assert m.get_ai_tool("example")["name"] == "Example"
    assert m.list_ai_tools()["total"] == 1
    assert (tmp_path / "md" / "example.md").exists()
    out = asyncio.run(m.mcp.call_tool("search_ai_tools", {"query": "example"}))
    assert "Example" in json.dumps(out.model_dump(mode="json"), ensure_ascii=False)


def test_bot_helpers():
    from ai_collector.telegram_bot import split_message

    parts = split_message("a" * 9000 + "\nkoniec", limit=4000)
    assert all(len(p) <= 4000 for p in parts) and "".join(parts).endswith("koniec")


def _update(chat_id: int, text: str, uid: int = 1):
    from datetime import datetime, timezone

    from aiogram.types import Chat, Message, Update, User

    return Update(update_id=uid, message=Message(
        message_id=uid, date=datetime.now(timezone.utc), chat=Chat(id=chat_id, type="private"),
        from_user=User(id=chat_id, is_bot=False, first_name="t"), text=text))


def test_bot_allowlist_enqueues_only_allowed(conn, monkeypatch):
    from types import SimpleNamespace

    from aiogram import Bot, Dispatcher

    from ai_collector.telegram_bot import build_router

    sent = []

    async def fake_call(self, method, request_timeout=None):
        sent.append(method)
        return None

    monkeypatch.setattr(Bot, "__call__", fake_call)
    st = replace(Settings(), telegram_allowed_chat_ids=frozenset({111}))
    worker = SimpleNamespace(wake=asyncio.Event())
    dp = Dispatcher()
    dp.include_router(build_router(st, conn, worker))
    bot = Bot("123456:TESTTOKEN")

    async def run():
        await dp.feed_update(bot, _update(111, "zobacz https://youtu.be/abc?si=x i github.com/a/b", 1))
        await dp.feed_update(bot, _update(999, "https://youtu.be/evil", 2))

    asyncio.run(run())
    rows = conn.execute("SELECT url, chat_id FROM ingest_queue ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [("https://www.youtube.com/watch?v=abc", 111), ("https://github.com/a/b", 111)]
    assert worker.wake.is_set() and len(sent) == 1  # odpowiedź tylko do dozwolonego czatu


def test_bot_discovery_mode(monkeypatch):
    from aiogram import Bot, Dispatcher

    from ai_collector.telegram_bot import build_discovery_router

    sent = []

    async def fake_call(self, method, request_timeout=None):
        sent.append(method)

    monkeypatch.setattr(Bot, "__call__", fake_call)
    dp = Dispatcher()
    dp.include_router(build_discovery_router())
    asyncio.run(dp.feed_update(Bot("123456:TESTTOKEN"), _update(4242, "cześć")))
    assert len(sent) == 1 and "4242" in sent[0].text


def test_pipeline_plain_page_uses_source_url(conn, tmp_path):
    class NoHomepage(FakeAnalyzer):
        def identify_tools(self, text, max_tools=5):
            return [ToolMention(name="PageTool", context="strona narzędzia")]

        def analyze_tool(self, *a, **k):
            return ToolAnalysis(name="PageTool", category="other", summary_short="x", description_detailed="y",
                                use_cases=[], tech_stack=[], deployment_type="saas", tags=["zzz"])

    class NoRepoGitHub(FakeGitHub):
        def search_repos(self, query, limit=6):
            return []

    class PageExtractor:
        def extract(self, url):
            return ExtractedSource(url=normalize_url(url), platform="other", title="PageTool")

    st = replace(Settings(), md_dir=tmp_path / "md")
    pipe = Pipeline(st, conn, analyzer=NoHomepage(), github=NoRepoGitHub(),
                    extractor_factory=lambda p: PageExtractor())
    pipe._page_text = lambda url: None
    res = pipe.run("https://pagetool.example/?utm_source=x")
    assert res.outcomes and res.outcomes[0].canonical_url == "https://pagetool.example/"


# --- ochrona przed SSRF ----------------------------------------------------------------------

def test_safe_get_blocks_private_and_checks_redirects(monkeypatch):
    import httpx
    import pytest as _pt
    from ai_collector import net

    dns = {"public.example": ["93.184.216.34"], "lan.example": ["192.168.1.98"],
           "mixed.example": ["93.184.216.34", "10.0.0.1"], "v6.example": ["::ffff:127.0.0.1"]}
    monkeypatch.setattr(net, "resolve", lambda h: dns.get(h, [h]))
    for bad in ("http://127.0.0.1/", "http://169.254.169.254/latest/meta-data/", "http://lan.example/",
                "http://mixed.example/", "http://v6.example/", "file:///etc/passwd", "ftp://public.example/",
                "http://user:pw@public.example/"):
        with _pt.raises(net.BlockedURL):
            net.check_url(bad)
    net.check_url("https://public.example/page")

    def handler(req):
        if req.url.path == "/go-lan":
            return httpx.Response(302, headers={"location": "http://lan.example/admin"})
        if req.url.path == "/go-ok":
            return httpx.Response(301, headers={"location": "/final"})
        return httpx.Response(200, text="ok")

    http = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    assert net.safe_get(http, "https://public.example/go-ok").text == "ok"
    with _pt.raises(net.BlockedURL):
        net.safe_get(http, "https://public.example/go-lan")


def test_extract_obfuscated_urls():
    from ai_collector.url_utils import deobfuscate

    msg = "Hey there. You can try it here.\n\nhttps:// github .com/nicedreamzapp/claude-code-local"
    assert extract_urls(msg) == ["https://github.com/nicedreamzapp/claude-code-local"]
    assert extract_urls("https:// github .com/nicedreamzapp/claude-code-local") == [
        "https://github.com/nicedreamzapp/claude-code-local"]
    assert extract_urls("repo: github . com/ a/b") == ["https://github.com/a/b"]
    assert extract_urls("strona https : // example [.] ai/tool") == ["https://example.ai/tool"]
    assert extract_urls("https://foo (dot) dev/x i tyle") == ["https://foo.dev/x"]
    assert extract_urls("HTTPS:// tool .io") == ["https://tool.io"]
    # zwykłe zdania bez zmian
    assert deobfuscate("Zobacz https://x.io. me too") == "Zobacz https://x.io. me too"
    assert deobfuscate("Koniec zdania. com dalej") == "Koniec zdania. com dalej"
    assert extract_urls("Zobacz https://github.com/a/b. oraz github.com/c/d") == [
        "https://github.com/a/b", "https://github.com/c/d"]


# --- szukanie skilli bez linku ---------------------------------------------------------------

def test_parse_github_location():
    from ai_collector.enrichers.github import parse_github_location

    assert parse_github_location("https://github.com/org/skills/tree/main/skills/audit") == ("org", "skills", "skills/audit")
    assert parse_github_location("https://github.com/org/skills/blob/main/skills/audit/SKILL.md") == (
        "org", "skills", "skills/audit")
    assert parse_github_location("https://github.com/org/repo") == ("org", "repo", None)
    assert parse_github_location("https://github.com/org/repo/tree/main/../../x") == ("org", "repo", None)


@pytest.fixture(autouse=True)
def _no_web(monkeypatch):
    import ai_collector.enrichers.web_search as ws

    monkeypatch.setattr(ws, "search_web", lambda q, limit=10, http=None: [])


class SkillGitHub(FakeGitHub):
    """Repo 'org/skills' z folderem skills/web-audit i repo 'cloudflare/security-audit-skill'."""

    REPOS = {
        "org/skills": dict(description="Agent skills", stars=900),
        "cloudflare/security-audit-skill": dict(description="A coding-agent skill for security audits", stars=80000),
        "x/unrelated": dict(description="something else", stars=5),
    }

    def __init__(self, code_hits=()):
        super().__init__()
        self.code_hits = list(code_hits)
        self.raw_queries = []

    def search_repos(self, query, limit=6):
        return []

    def get_repo(self, owner, name, with_readme=True):
        key = f"{owner}/{name}".lower()
        if key not in self.REPOS:
            return None
        d = self.REPOS[key]
        return RepoInfo(full_name=key, html_url=f"https://github.com/{key}", stars=d["stars"],
                        description=d["description"], default_branch="main", readme="# readme")

    def path_doc(self, owner, repo, path):
        return "# Web audit skill\nAudits websites." if path == "skills/web-audit" else None

    def search_code(self, query, limit=8):
        return self.code_hits

    def owner_exists(self, login):
        return login in ("cloudflare", "org")

    def search_repos_raw(self, q, limit=5):
        self.raw_queries.append(q)
        if q.startswith("user:cloudflare"):
            return [self.get_repo("cloudflare", "security-audit-skill")]
        return []


class SkillAnalyzer(FakeAnalyzer):
    def __init__(self, choice=None, name="Cloudflare's audit skill"):
        super().__init__()
        self.choice = choice
        self.name = name
        self.briefs = None

    def identify_tools(self, text, max_tools=5):
        return [ToolMention(name=self.name, context="skill do audytu stron")]

    def choose_repo(self, name, context, briefs):
        self.briefs = briefs
        return RepoChoice(full_name=self.choice, confidence=0.9 if self.choice else 0, reason="x")

    def analyze_tool(self, name, ctx, repo_brief, readme, page_text=None):
        self.readme_seen = readme
        return ToolAnalysis(name=name, category="automation", summary_short="s", description_detailed="d",
                            use_cases=[], tech_stack=[], deployment_type="other", tags=["skillx"])


def _skill_pipe(conn, tmp_path, analyzer, github, web=None):
    st = replace(Settings(), md_dir=tmp_path / "md")
    return Pipeline(st, conn, analyzer=analyzer, github=github, extractor_factory=lambda p: FakeExtractor(),
                    web_search=web)


def test_skill_found_by_author_org_search(conn, tmp_path):
    gh = SkillGitHub()
    an = SkillAnalyzer(choice="cloudflare/security-audit-skill")
    res = _skill_pipe(conn, tmp_path, an, gh).run("https://youtu.be/abc")
    assert gh.raw_queries[0] == "user:cloudflare audit"
    assert res.outcomes and res.outcomes[0].canonical_url == "https://github.com/cloudflare/security-audit-skill"
    assert res.outcomes[0].found_via == "github-search" and "nie było linku" in res.summary()


def test_skill_folder_found_by_web_search(conn, tmp_path):
    web = lambda q, limit: [("https://github.com/org/skills/blob/main/skills/web-audit/SKILL.md", "web-audit skill")]
    an = SkillAnalyzer(choice="org/skills/skills/web-audit", name="Web Audit skill")
    res = _skill_pipe(conn, tmp_path, an, SkillGitHub(), web=web).run("https://youtu.be/abc")
    assert any(b.startswith("org/skills/skills/web-audit") for b in an.briefs)
    o = res.outcomes[0]
    assert o.canonical_url == "https://github.com/org/skills/tree/main/skills/web-audit" and o.found_via == "web"
    assert an.readme_seen.startswith("# Web audit skill")  # opis z SKILL.md, nie README całego repo
    links = {(l[0], l[1]) for l in conn.execute("SELECT url, link_type FROM tool_links")}
    assert ("https://github.com/org/skills", "github") in links and (o.canonical_url, "skill") in links


def test_skill_found_by_code_search(conn, tmp_path):
    gh = SkillGitHub(code_hits=[("org/skills", "skills/web-audit/SKILL.md")])
    an = SkillAnalyzer(choice="org/skills/skills/web-audit", name="Web Audit skill")
    res = _skill_pipe(conn, tmp_path, an, gh).run("https://youtu.be/abc")
    assert res.outcomes and res.outcomes[0].found_via == "code-search"


def test_deep_search_rejects_low_confidence_missing_folder_and_unrelated(conn, tmp_path):
    web = lambda q, limit: [("https://github.com/org/skills/tree/main/skills/nope", "x"),
                            ("https://github.com/x/unrelated", "y")]
    for choice in (None, "org/skills/skills/nope", "x/unrelated", "not/in-list"):
        an = SkillAnalyzer(choice=choice, name="Web Audit skill")
        res = _skill_pipe(conn, tmp_path, an, SkillGitHub(), web=web).run("https://youtu.be/abc")
        assert not res.outcomes and "nie znalazłem" in res.summary(), choice


def test_web_search_parser():
    from ai_collector.enrichers.web_search import parse_results

    page = ('<a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fgithub.com%2Fa%2Fb'
            '&amp;rut=x">A <b>B</b></a><a class="result__a" href="https://duckduckgo.com/y.js?ad=1">ad</a>')
    assert parse_results(page) == [("https://github.com/a/b", "A B")]


def test_author_repo_preferred_over_name_match(conn, tmp_path):
    class NameHit(SkillGitHub):
        def search_repos(self, query, limit=6):
            return [self.get_repo("x", "unrelated")]

    class AuthorAnalyzer(SkillAnalyzer):
        def identify_tools(self, text, max_tools=5):
            return [ToolMention(name="security audit skill", context="skill", author="Cloudflare")]

        def choose_repo(self, name, context, briefs):
            pick = "x/unrelated" if briefs[0].startswith("x/unrelated") else "cloudflare/security-audit-skill"
            return RepoChoice(full_name=pick, confidence=0.9, reason="x")

    res = _skill_pipe(conn, tmp_path, AuthorAnalyzer(), NameHit()).run("https://youtu.be/abc")
    assert res.outcomes[0].canonical_url == "https://github.com/cloudflare/security-audit-skill"


def test_video_reading_added_to_transcript(monkeypatch, tmp_path):
    from ai_collector.extractors.base import YtDlpExtractor

    calls = []

    class Ex(YtDlpExtractor):
        platform = "instagram"

        def fetch_info(self, url):
            return {"title": "5 repos", "description": "Comment SOLO", "duration": None}

        def read_video(self, url, duration):
            calls.append(duration)
            return self.video_reader(tmp_path / "v.mp4")

        def transcribe_audio(self, url, duration):
            raise AssertionError("audio niepotrzebne, gdy jest odczyt wideo")

    reader = lambda path: "TEKST NA EKRANIE:\n- Coolify (67.5k)\nMOWA:\n- brak mowy"
    src = Ex(video_reader=reader).extract("https://instagram.com/reel/x")
    assert "Coolify" in src.transcript and calls == [None]
    assert "odczyt wideo: tekst na ekranie + mowa" in src.notes
    # za długi film → bez odczytu wideo
    class Long(Ex):
        def fetch_info(self, url):
            return {"title": "t", "description": "", "duration": 3600}

        def transcribe_audio(self, url, duration):
            return "mowa"

    assert Long(video_reader=reader, max_video_seconds=300).extract("https://youtu.be/x").transcript == "mowa"


def test_facebook_links():
    from ai_collector.extractors import EXTRACTORS
    from ai_collector.extractors.facebook import FacebookExtractor

    assert detect_platform("https://www.facebook.com/share/r/1H5tJTjFTZ/?mibextid=wwXIfr") == "facebook"
    assert detect_platform("https://fb.watch/abc/") == "facebook"
    assert normalize_url("https://www.facebook.com/share/r/1H5tJTjFTZ/?mibextid=wwXIfr") == \
        "https://facebook.com/share/r/1H5tJTjFTZ"
    assert normalize_url("https://m.facebook.com/watch/?v=123&_rdr") == "https://facebook.com/watch?v=123"
    assert EXTRACTORS["facebook"] is FacebookExtractor

    class Ex(FacebookExtractor):
        def fetch_info(self, url):
            return {"title": "435 reactions · 69 shares | Seven GitHub repos | Lucas AI", "uploader": "Lucas AI",
                    "description": "Seven GitHub repos", "duration": 42}

    src = Ex().extract("https://www.facebook.com/share/r/x/?mibextid=1")
    assert src.platform == "facebook" and src.title == "Seven GitHub repos" and src.author_handle == "Lucas AI"


def test_transient_errors_postpone_without_using_attempts(conn):
    import httpx

    from ai_collector import ingest_queue as iq
    from ai_collector.transient import is_transient

    req = httpx.Request("GET", "https://x")
    assert is_transient(httpx.HTTPStatusError("503", request=req, response=httpx.Response(503, request=req)))
    assert not is_transient(httpx.HTTPStatusError("400", request=req, response=httpx.Response(400, request=req)))
    assert is_transient(httpx.ConnectTimeout("t"))
    assert not is_transient(ValueError("bug"))
    try:
        try:
            raise httpx.ReadTimeout("slow")
        except httpx.ReadTimeout as e:
            raise RuntimeError("wrapped") from e
    except RuntimeError as wrapped:
        assert is_transient(wrapped)

    job_id, _ = iq.enqueue(conn, "https://example.com/a")
    job = iq.claim_next(conn)
    assert job.attempts == 1
    assert iq.postpone(conn, job_id, "503") == iq.TRANSIENT_DELAYS[0]
    row = conn.execute("SELECT status, attempts, transient_retries, next_attempt_at FROM ingest_queue").fetchone()
    assert row["status"] == "pending" and row["attempts"] == 0 and row["transient_retries"] == 1
    assert iq.claim_next(conn) is None  # jeszcze nie pora
    conn.execute("UPDATE ingest_queue SET next_attempt_at='2000-01-01T00:00:00Z'")
    assert iq.claim_next(conn).id == job_id
    conn.execute("UPDATE ingest_queue SET transient_retries=?", (len(iq.TRANSIENT_DELAYS),))
    assert iq.postpone(conn, job_id, "503") is None  # limit wyczerpany → zwykłe fail


def test_migration_adds_queue_columns(tmp_path):
    import sqlite3 as s3

    from ai_collector.db import open_initialized

    p = tmp_path / "old.db"
    c = s3.connect(p)
    c.execute("CREATE TABLE ingest_queue (id INTEGER PRIMARY KEY AUTOINCREMENT, url TEXT NOT NULL, chat_id INTEGER, "
              "reply_to_message_id INTEGER, status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL "
              "DEFAULT 0, error_message TEXT, result_summary TEXT, created_at TEXT, started_at TEXT, finished_at TEXT)")
    c.commit()
    c.close()
    conn = open_initialized(p)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(ingest_queue)")}
    assert {"next_attempt_at", "transient_retries"} <= cols


def test_cli_failed_and_requeue(tmp_path, monkeypatch, capsys):
    import json as js

    from ai_collector import cli
    from ai_collector import ingest_queue as iq
    from ai_collector.db import open_initialized

    db = tmp_path / "q.db"
    monkeypatch.setenv("AI_TOOLS_DB_PATH", str(db))
    conn = open_initialized(db)
    jid, _ = iq.enqueue(conn, "https://facebook.com/share/r/x?mibextid=1", 77, 5)
    iq.claim_next(conn)
    iq.fail(conn, jid, "HTTPStatusError 400", retry=False)
    cli.main(["failed", "--after", "0"])
    out = js.loads(capsys.readouterr().out)
    assert out[0]["id"] == jid and "400" in out[0]["error_message"]
    cli.main(["requeue", str(jid)])
    row = conn.execute("SELECT url, chat_id, status FROM ingest_queue ORDER BY id DESC").fetchone()
    assert row["status"] == "pending" and row["chat_id"] == 77 and row["url"] == "https://facebook.com/share/r/x"


# --- oszczędzanie limitu Gemini ---------------------------------------------------------------

class TwoToolGitHub:
    def __init__(self):
        self.repos = {n: RepoInfo(full_name=f"x/{n}", html_url=f"https://github.com/x/{n}", description=n,
                                  stars=5, pushed_at="2026-11-01T00:00:00Z", readme=f"# {n}")
                      for n in ("alpha", "beta")}

    def get_repo(self, owner, name, with_readme=True):
        return self.repos.get(name.lower())

    def search_repos(self, query, limit=6):
        r = self.repos.get(query.lower())
        return [r] if r else []


class BatchAnalyzer(FakeAnalyzer):
    def __init__(self, drop=()):
        super().__init__()
        self.drop = set(drop)
        self.batch_calls = []
        self.single_calls = []

    def identify_tools(self, text, max_tools=5):
        return [ToolMention(name="alpha", github_url="https://github.com/x/alpha", context="a"),
                ToolMention(name="beta", github_url="https://github.com/x/beta", context="b")]

    def _an(self, name):
        return ToolAnalysis(name=name, category=f"cat-{name}", summary_short=name, description_detailed="d",
                            use_cases=[], tech_stack=[], deployment_type="cli", tags=[])

    def analyze_tools(self, source_context, items):
        self.batch_calls.append([i.name for i in items])
        return [None if i.name in self.drop else self._an(i.name) for i in items]

    def analyze_tool(self, name, ctx, repo_brief, readme, page_text=None):
        self.single_calls.append(name)
        return self._an(name)


def test_pipeline_describes_all_tools_in_one_request(conn, tmp_path):
    st = replace(Settings(), md_dir=tmp_path / "md")
    an = BatchAnalyzer()
    res = Pipeline(st, conn, analyzer=an, github=TwoToolGitHub(), extractor_factory=lambda p: FakeExtractor(),
                   web_search=None).run("https://youtu.be/abc")
    assert an.batch_calls == [["alpha", "beta"]] and an.single_calls == []
    assert {o.category for o in res.outcomes} == {"cat-alpha", "cat-beta"}


def test_pipeline_batch_gap_falls_back_to_single(conn, tmp_path):
    st = replace(Settings(), md_dir=tmp_path / "md")
    an = BatchAnalyzer(drop={"beta"})
    res = Pipeline(st, conn, analyzer=an, github=TwoToolGitHub(), extractor_factory=lambda p: FakeExtractor(),
                   web_search=None).run("https://youtu.be/abc")
    assert an.single_calls == ["beta"] and len(res.outcomes) == 2


def test_analyze_tools_maps_by_index_and_video_resolution():
    from types import SimpleNamespace

    from ai_collector.enrichers.llm_analyzer import AnalysisList, GeminiAnalyzer, ToolInput

    seen = {}

    def gen(model, contents, config):
        seen["prompt"] = contents
        seen["config"] = config
        base = dict(category="c", summary_short="s", description_detailed="d", use_cases=[], tech_stack=[],
                    deployment_type="cli", tags=[])
        parsed = AnalysisList(tools=[dict(index=2, name="B", **base), dict(index=9, name="X", **base)])
        return SimpleNamespace(parsed=parsed, text="")

    client = SimpleNamespace(models=SimpleNamespace(generate_content=gen))
    an = GeminiAnalyzer("k", client=client)
    out = an.analyze_tools("src", [ToolInput(name="A"), ToolInput(name="B", readme="r" * 100000)])
    assert out[0] is None and out[1].name == "B" and type(out[1]).__name__ == "ToolAnalysis"
    assert "NARZĘDZIE 2: „B”" in seen["prompt"] and len(seen["prompt"]) < 40000
    assert an.video_resolution == "low"


def test_check_better_many_one_request_and_fallback(conn):
    from ai_collector.enrichers.comparator import check_better_many

    with tx(conn):
        best_id, _ = upsert_tool(conn, _rec())

    class Many(FakeAnalyzer):
        def __init__(self, verdicts):
            super().__init__(better_id=best_id)
            self.verdicts = verdicts
            self.many_calls = 0

        def compare_many(self, pairs):
            self.many_calls += 1
            return self.verdicts[:len(pairs)]

    recs = [_rec(url=f"https://github.com/x/t{i}", name=f"T{i}") for i in range(3)]
    an = Many([ComparisonVerdict(better_tool_id=best_id, reason="r"), ComparisonVerdict(reason="n"), None])
    out = check_better_many(conn, an, recs)
    assert an.many_calls == 1 and len(an.compared) == 1  # trzeci bez werdyktu → pojedynczo
    assert out[0].tool_id == best_id and out[1] is None and out[2].tool_id == best_id
    ids = {r["id"] for r in conn.execute("SELECT id FROM tools")}
    an2 = Many([ComparisonVerdict(better_tool_id=999, reason="spoza listy")] * 3)
    assert check_better_many(conn, an2, recs) == [None, None, None] and ids == {best_id}


def test_llm_usage_log_records_only_counts_and_never_raises(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from ai_collector.enrichers.llm_analyzer import _log_usage

    resp = SimpleNamespace(text="secret", usage_metadata=SimpleNamespace(
        prompt_token_count=100, candidates_token_count=20, thoughts_token_count=None))
    monkeypatch.delenv("LLM_USAGE_LOG", raising=False)
    _log_usage("m", "analysis", resp)
    path = tmp_path / "u.jsonl"
    monkeypatch.setenv("LLM_USAGE_LOG", str(path))
    _log_usage("m", "analysis", resp)
    _log_usage("m", "analysis", SimpleNamespace())
    rows = [json.loads(x) for x in path.read_text().splitlines()]
    assert len(rows) == 1 and (rows[0]["in"], rows[0]["out"], rows[0]["kind"]) == (100, 20, "analysis")
    assert "secret" not in path.read_text()
    monkeypatch.setenv("LLM_USAGE_LOG", str(tmp_path / "missing" / "u.jsonl"))
    _log_usage("m", "analysis", resp)
