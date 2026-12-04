"""Wspólna logika ekstraktorów: metadane i napisy przez yt-dlp, opcjonalna transkrypcja audio."""
from __future__ import annotations

import html
import json
import logging
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import httpx

from ..net import safe_get
from ..url_utils import extract_urls, normalize_url

log = logging.getLogger(__name__)

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131 Safari/537.36"
MAX_TRANSCRIPT_CHARS = 60_000
SUB_LANG_PREFERENCE = ("pl", "en", "en-US", "en-GB")


@dataclass
class ExtractedSource:
    url: str
    platform: str
    title: str | None = None
    author_handle: str | None = None
    description: str | None = None
    transcript: str | None = None
    candidate_links: list[str] = field(default_factory=list)
    duration: int | None = None
    notes: list[str] = field(default_factory=list)

    def text_for_llm(self, limit: int = 40_000) -> str:
        parts = [
            f"Platforma: {self.platform}",
            f"URL: {self.url}",
            f"Tytuł: {self.title or '-'}",
            f"Autor: {self.author_handle or '-'}",
            f"Opis:\n{self.description or '-'}",
        ]
        if self.candidate_links:
            parts.append("Linki z opisu:\n" + "\n".join(self.candidate_links[:40]))
        if self.transcript:
            parts.append(f"Transkrypcja:\n{self.transcript}")
        return "\n\n".join(parts)[:limit]


# Funkcja transkrypcji: (ścieżka do pliku audio) -> tekst. Wstrzykiwana z pipeline.
Transcriber = Callable[[Path], str]


def _parse_vtt(text: str) -> str:
    lines, prev = [], None
    for line in text.splitlines():
        line = line.strip()
        if not line or line == "WEBVTT" or "-->" in line or line.isdigit():
            continue
        if line.startswith(("Kind:", "Language:", "NOTE", "STYLE")):
            continue
        line = html.unescape(re.sub(r"<[^>]+>", "", line)).strip()
        if line and line != prev:  # napisy automatyczne powtarzają linie
            lines.append(line)
            prev = line
    return " ".join(lines)


def _parse_json3(text: str) -> str:
    data = json.loads(text)
    events = []
    for ev in data.get("events", []):
        t = "".join(seg.get("utf8", "") for seg in ev.get("segs", []) or [])
        if t.strip():
            events.append(t)
    return re.sub(r"\s+", " ", " ".join(events)).strip()


def _pick_track(tracks: dict) -> tuple[str, list[dict]] | None:
    if not tracks:
        return None
    for lang in SUB_LANG_PREFERENCE:
        if tracks.get(lang):
            return lang, tracks[lang]
    for lang, fmts in tracks.items():
        if lang.split("-")[0] in ("pl", "en") and fmts:
            return lang, fmts
    lang = next(iter(tracks))
    return lang, tracks[lang]


class YtDlpExtractor:
    """Ekstraktor oparty o yt-dlp (YouTube, TikTok, Instagram i inne wspierane serwisy)."""

    platform = "other"

    def __init__(self, cookies_file: str = "", transcriber: Transcriber | None = None,
                 max_audio_seconds: int = 900, http: httpx.Client | None = None,
                 video_reader: Transcriber | None = None, max_video_seconds: int = 300):
        self.cookies_file = cookies_file
        self.transcriber = transcriber
        self.max_audio_seconds = max_audio_seconds
        self.video_reader = video_reader
        self.max_video_seconds = max_video_seconds
        self.http = http or httpx.Client(timeout=30, follow_redirects=True, headers={"User-Agent": USER_AGENT})

    def _ydl_opts(self, **extra) -> dict:
        opts = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "skip_download": True,
            "noplaylist": True,
            "socket_timeout": 30,
            "extractor_retries": 2,
        }
        if self.cookies_file and Path(self.cookies_file).is_file():
            opts["cookiefile"] = self.cookies_file
        opts.update(extra)
        return opts

    def fetch_info(self, url: str) -> dict:
        import yt_dlp

        with yt_dlp.YoutubeDL(self._ydl_opts()) as ydl:
            return ydl.sanitize_info(ydl.extract_info(url, download=False))

    def fetch_subtitles(self, info: dict) -> str | None:
        for key in ("subtitles", "automatic_captions"):
            picked = _pick_track(info.get(key) or {})
            if not picked:
                continue
            lang, fmts = picked
            by_ext = {f.get("ext"): f for f in fmts if f.get("url")}
            for ext, parser in (("json3", _parse_json3), ("vtt", _parse_vtt)):
                fmt = by_ext.get(ext)
                if not fmt:
                    continue
                try:
                    r = safe_get(self.http, fmt["url"])
                    r.raise_for_status()
                    text = parser(r.text)
                    if text:
                        log.info("napisy %s (%s, %s): %d znaków", key, lang, ext, len(text))
                        return text[:MAX_TRANSCRIPT_CHARS]
                except Exception as exc:  # noqa: BLE001 — napisy są opcjonalne
                    log.warning("nie udało się pobrać napisów %s/%s: %s", lang, ext, exc)
        return None

    def transcribe_audio(self, url: str, duration: int | None) -> str | None:
        if not self.transcriber:
            return None
        if duration and duration > self.max_audio_seconds:
            log.info("pomijam transkrypcję audio: %ss > limit %ss", duration, self.max_audio_seconds)
            return None
        import yt_dlp

        with tempfile.TemporaryDirectory(prefix="aitc-audio-") as tmp:
            opts = self._ydl_opts(
                skip_download=False,
                format="bestaudio[filesize<50M]/bestaudio/best[filesize<80M]/best",
                outtmpl=str(Path(tmp) / "audio.%(ext)s"),
                postprocessors=[{"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "64"}],
            )
            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.download([url])
            files = sorted(Path(tmp).glob("audio.*"))
            if not files:
                return None
            text = self.transcriber(files[0])
            return (text or "").strip()[:MAX_TRANSCRIPT_CHARS] or None

    def read_video(self, url: str, duration: int | None) -> str | None:
        """Krótki film → Gemini: tekst widoczny na ekranie (nazwy, owner/repo, adresy) i mowa."""
        if not self.video_reader:
            return None
        if duration and duration > self.max_video_seconds:
            return None  # brak długości (częste na Instagramie) → limit pilnuje rozmiar pliku w formacie
        import yt_dlp

        with tempfile.TemporaryDirectory(prefix="aitc-video-") as tmp:
            opts = self._ydl_opts(
                skip_download=False,
                # „?” — format bez znanej wysokości/rozmiaru też pasuje (Facebook: „sd”/„hd”); max_filesize ucina duże
                format="best[height<=?720][ext=mp4][filesize<?80M]/best[height<=?720][filesize<?80M]/"
                       "bestvideo[height<=?1280]+bestaudio/worst",
                max_filesize=120 * 1024 * 1024,
                merge_output_format="mp4",
                outtmpl=str(Path(tmp) / "video.%(ext)s"),
            )
            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.download([url])
            files = [f for f in sorted(Path(tmp).glob("video.*")) if f.suffix != ".part"]
            if not files:
                return None
            text = self.video_reader(files[0])
            return (text or "").strip()[:MAX_TRANSCRIPT_CHARS] or None

    def author_of(self, info: dict) -> str | None:
        return info.get("uploader_id") or info.get("channel") or info.get("uploader")

    def extract(self, url: str) -> ExtractedSource:
        info = self.fetch_info(url)
        desc = info.get("description") or ""
        src = ExtractedSource(
            url=normalize_url(url),
            platform=self.platform,
            title=info.get("title") or info.get("fulltitle"),
            author_handle=self.author_of(info),
            description=desc,
            duration=int(info["duration"]) if info.get("duration") else None,
        )
        src.candidate_links = [normalize_url(u) for u in extract_urls(desc)]
        src.transcript = self.fetch_subtitles(info)
        if self.video_reader and (not src.duration or src.duration <= self.max_video_seconds):
            try:
                seen = self.read_video(url, src.duration)
                if seen:
                    src.transcript = (f"{src.transcript}\n\n=== Odczyt wideo ===\n{seen}" if src.transcript
                                      else seen)
                    src.notes.append("odczyt wideo: tekst na ekranie + mowa")
            except Exception as exc:  # noqa: BLE001 — wtedy zostaje samo audio
                log.warning("odczyt wideo nieudany: %s", exc)
                src.notes.append(f"odczyt wideo nieudany: {str(exc)[:200]}")
        if not src.transcript:
            try:
                src.transcript = self.transcribe_audio(url, src.duration)
                if src.transcript:
                    src.notes.append("transkrypcja z audio")
            except Exception as exc:  # noqa: BLE001
                log.warning("transkrypcja audio nieudana: %s", exc)
                src.notes.append(f"transkrypcja audio nieudana: {exc}")
        return src


class GenericWebExtractor:
    """Zwykła strona WWW: tytuł, opis meta, linki i fragment tekstu."""

    platform = "other"

    def __init__(self, http: httpx.Client | None = None, **_):
        self.http = http or httpx.Client(timeout=30, follow_redirects=True, headers={"User-Agent": USER_AGENT})

    def extract(self, url: str) -> ExtractedSource:
        r = safe_get(self.http, url)
        r.raise_for_status()
        page = r.text[:2_000_000]
        title = _meta(page, "og:title") or _tag(page, "title")
        desc = _meta(page, "og:description") or _meta(page, "description") or ""
        body = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", page)
        links = re.findall(r'href=["\'](https?://[^"\'#\s]+)', body)
        text = html.unescape(re.sub(r"\s+", " ", re.sub(r"(?s)<[^>]+>", " ", body))).strip()
        src = ExtractedSource(url=normalize_url(str(r.url)), platform=self.platform, title=title,
                              description=desc, transcript=text[:20_000] or None)
        seen, cands = set(), []
        for u in extract_urls(desc) + links:
            n = normalize_url(u)
            if n not in seen:
                seen.add(n)
                cands.append(n)
        src.candidate_links = cands[:100]
        return src


def _meta(page: str, name: str) -> str | None:
    for pat in (
        rf'<meta[^>]+(?:property|name)=["\']{re.escape(name)}["\'][^>]+content=["\']([^"\']*)',
        rf'<meta[^>]+content=["\']([^"\']*)["\'][^>]+(?:property|name)=["\']{re.escape(name)}["\']',
    ):
        m = re.search(pat, page, re.I)
        if m:
            return html.unescape(m.group(1)).strip() or None
    return None


def _tag(page: str, tag: str) -> str | None:
    m = re.search(rf"<{tag}[^>]*>(.*?)</{tag}>", page, re.I | re.S)
    return html.unescape(m.group(1)).strip() if m else None
