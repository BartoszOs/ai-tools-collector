"""Wyszukiwarka internetowa bez klucza API (DuckDuckGo HTML) — do szukania repozytoriów bez linku w źródle."""
from __future__ import annotations

import html
import logging
import re
from urllib.parse import parse_qs, urlsplit

import httpx

log = logging.getLogger(__name__)
ENDPOINT = "https://html.duckduckgo.com/html/"
UA = "Mozilla/5.0 (X11; Linux x86_64; rv:130.0) Gecko/20100101 Firefox/130.0"
_RESULT_RE = re.compile(r'<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>', re.S)
_TAG_RE = re.compile(r"<[^>]+>")


def _target(href: str) -> str | None:
    href = html.unescape(href)
    if href.startswith("//"):
        href = "https:" + href
    parts = urlsplit(href)
    if parts.netloc.endswith("duckduckgo.com"):
        uddg = parse_qs(parts.query).get("uddg")
        return uddg[0] if uddg else None
    return href if parts.scheme in ("http", "https") else None


def parse_results(page: str, limit: int = 10) -> list[tuple[str, str]]:
    out, seen = [], set()
    for href, title in _RESULT_RE.findall(page):
        url = _target(href)
        if not url or "duckduckgo.com/y.js" in url or url in seen:
            continue
        seen.add(url)
        out.append((url, html.unescape(_TAG_RE.sub("", title)).strip()))
        if len(out) >= limit:
            break
    return out


def search_web(query: str, limit: int = 10, http: httpx.Client | None = None) -> list[tuple[str, str]]:
    """Lista (adres, tytuł); pusta przy błędzie — szukanie w sieci jest tylko dodatkiem."""
    client = http or httpx.Client(timeout=20, headers={"User-Agent": UA}, follow_redirects=True)
    try:
        r = client.get(ENDPOINT, params={"q": query})
        if r.status_code != 200:
            log.warning("wyszukiwarka %s dla %r", r.status_code, query)
            return []
        return parse_results(r.text, limit)
    except httpx.HTTPError as exc:
        log.warning("wyszukiwarka niedostępna (%r): %s", query, exc)
        return []
    finally:
        if http is None:
            client.close()
