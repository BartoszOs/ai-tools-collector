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
    conn.execute("UPDATE ingest_queue SET started_at='2000-01-01T00:00:00Z'")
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
