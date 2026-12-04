"""Wykrywanie platformy, normalizacja URL-i i wyciąganie linków z tekstu."""
from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

TRACKING_PARAMS = {
    "fbclid", "gclid", "dclid", "msclkid", "yclid", "mc_cid", "mc_eid", "igshid", "igsh",
    "si", "feature", "pp", "ref", "ref_src", "ref_url", "source", "_hsenc", "_hsmi",
    "is_from_webapp", "sender_device", "share_app_id", "share_link_id", "_r", "_t", "utm",
}

_URL_RE = re.compile(r"""(?:https?://|www\.)[^\s<>"'`]+""", re.IGNORECASE)
_BARE_GH_RE = re.compile(r"""(?<![\w/.])github\.com/[\w.-]+/[\w.-]+""", re.IGNORECASE)
_TRAILING = ".,;:!?)]}>'\"»”’…"

# Zamaskowane linki z social mediów, np. "https:// github .com/a/b", "example[.]com", "github (dot) com/a/b".
_SP = r"[ \t\u00a0]*"
_TLDS = ("com|org|net|io|ai|dev|app|co|gg|sh|me|so|xyz|tech|tools|site|cloud|run|ly|be|pl|eu|de|uk|us|tv|"
         "to|page|link|studio|so|gl|is|cc|fm|im|ws|info|blog|space|online|pro|world|chat|bot|build|codes")
_SCHEME_FIX = re.compile(rf"\b(https?){_SP}:{_SP}/{_SP}/{_SP}", re.I)
_BRACKET_DOT = re.compile(rf"{_SP}(?:\[{_SP}(?:\.|dot){_SP}\]|\({_SP}(?:\.|dot){_SP}\)){_SP}", re.I)
_SPACED_HOST = re.compile(
    rf"((?i:https?://|www\.|(?<![\w/.])github)[\w.-]*?){_SP}\.{_SP}({_TLDS})(?=[/:?#\n]|[ \t]*$)", re.M)
_SPACED_SLASH = re.compile(rf"(?<![\w/.])(github\.com){_SP}/{_SP}", re.I)


def deobfuscate(text: str) -> str:
    """Skleja linki rozbite spacjami lub zapisane jako [.] / (dot), żeby dało się je wyciągnąć."""
    text = _SCHEME_FIX.sub(lambda m: m.group(1).lower() + "://", text)
    text = _BRACKET_DOT.sub(".", text)
    for _ in range(5):
        new = _SPACED_HOST.sub(r"\1.\2", text)
        if new == text:
            break
        text = new
    return _SPACED_SLASH.sub(r"\1/", text)

_GH_RESERVED = {
    "features", "pricing", "topics", "collections", "trending", "marketplace", "sponsors",
    "orgs", "settings", "login", "signup", "about", "explore", "search", "apps", "enterprise",
}


def _host(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    for prefix in ("www.", "m.", "mobile."):
        if host.startswith(prefix):
            host = host[len(prefix):]
    return host


def detect_platform(url: str) -> str:
    host = _host(url if "://" in url else "https://" + url)
    if host in ("youtube.com", "youtu.be", "music.youtube.com") or host.endswith(".youtube.com"):
        return "youtube"
    if host == "instagram.com" or host.endswith(".instagram.com") or host == "instagr.am":
        return "instagram"
    if host == "tiktok.com" or host.endswith(".tiktok.com"):
        return "tiktok"
    if host == "github.com":
        return "github"
    if host in ("facebook.com", "fb.watch", "fb.com") or host.endswith(".facebook.com"):
        return "facebook"
    return "other"


def github_repo_from_url(url: str) -> tuple[str, str] | None:
    """Zwraca (owner, repo) dla linku do repozytorium GitHub, inaczej None."""
    if "://" not in url:
        url = "https://" + url
    parts = urlsplit(url)
    if _host(url) != "github.com":
        return None
    segs = [s for s in parts.path.split("/") if s]
    if len(segs) < 2 or segs[0].lower() in _GH_RESERVED:
        return None
    owner, repo = segs[0], segs[1]
    if repo.endswith(".git"):
        repo = repo[:-4]
    if not re.fullmatch(r"[\w.-]+", owner) or not re.fullmatch(r"[\w.-]+", repo):
        return None
    return owner, repo


def normalize_url(url: str) -> str:
    """Kanoniczna postać URL-a: https, mały host bez www/m, bez parametrów śledzących i fragmentu."""
    url = url.strip().strip(_TRAILING)
    if not re.match(r"^[a-z][a-z0-9+.-]*://", url, re.I):
        url = "https://" + url
    parts = urlsplit(url)
    host = _host(url)
    platform = detect_platform(url)

    if platform == "github":
        repo = github_repo_from_url(url)
        if repo:
            return f"https://github.com/{repo[0]}/{repo[1]}".lower()

    if platform == "youtube":
        vid = None
        segs = [s for s in parts.path.split("/") if s]
        q = dict(parse_qsl(parts.query))
        if host == "youtu.be" and segs:
            vid = segs[0]
        elif segs and segs[0] in ("shorts", "embed", "live", "v") and len(segs) > 1:
            vid = segs[1]
        elif q.get("v"):
            vid = q["v"]
        if vid:
            return f"https://www.youtube.com/watch?v={vid}"
        host = "youtube.com"

    query = [
        (k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not k.lower().startswith("utm_") and k.lower() not in TRACKING_PARAMS
    ]
    if platform == "facebook":
        host = "facebook.com" if host in ("facebook.com", "fb.com") or host.endswith(".facebook.com") else host
        keep = {"v", "story_fbid", "id"}  # /watch/?v=…, permalink — reszta (mibextid, rdid…) to śledzenie
        query = [(k, v) for k, v in parse_qsl(parts.query) if k in keep]
    elif platform in ("instagram", "tiktok"):
        query = []  # identyfikator jest w ścieżce; parametry to tylko śledzenie
    path = parts.path or "/"
    if len(path) > 1:
        path = path.rstrip("/")
    netloc = host
    if parts.port and parts.port not in (80, 443):
        netloc = f"{host}:{parts.port}"
    return urlunsplit(("https", netloc, path, urlencode(query), ""))


def extract_urls(text: str | None) -> list[str]:
    """Wszystkie linki z tekstu (także goły `github.com/owner/repo`), bez duplikatów, w kolejności."""
    if not text:
        return []
    text = deobfuscate(text)
    found: list[tuple[int, str]] = []
    for m in _URL_RE.finditer(text):
        found.append((m.start(), m.group(0)))
    for m in _BARE_GH_RE.finditer(text):
        if not any(start <= m.start() < start + len(u) for start, u in found):
            found.append((m.start(), m.group(0)))
    found.sort()
    out, seen = [], set()
    for _, raw in found:
        raw = raw.rstrip(_TRAILING)
        if raw.lower().startswith("www."):
            raw = "https://" + raw
        elif not raw.lower().startswith("http"):
            raw = "https://" + raw
        if raw not in seen:
            seen.add(raw)
            out.append(raw)
    return out


def slugify(text: str) -> str:
    import unicodedata

    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    text = re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-").lower()
    return text[:80] or "tool"
