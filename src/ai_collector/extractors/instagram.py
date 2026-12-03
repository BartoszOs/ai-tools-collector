"""Instagram (reels/posty): yt-dlp, a gdy Instagram wymaga logowania — opis z tagów og:* strony.

Bez ciasteczek (YTDLP_COOKIES_FILE) Instagram często blokuje pobieranie; wtedy dostajemy sam opis.
"""
from __future__ import annotations

import logging

from ..url_utils import extract_urls, normalize_url
from .base import ExtractedSource, GenericWebExtractor, YtDlpExtractor

log = logging.getLogger(__name__)


class InstagramExtractor(YtDlpExtractor):
    platform = "instagram"

    def author_of(self, info: dict) -> str | None:
        handle = info.get("uploader_id") or info.get("channel") or info.get("uploader")
        return f"@{handle}" if handle and not str(handle).startswith("@") else handle

    def extract(self, url: str) -> ExtractedSource:
        try:
            return super().extract(url)
        except Exception as exc:  # noqa: BLE001
            log.warning("yt-dlp nie pobrał Instagrama (%s) — próbuję opisu og:*", exc)
            src = GenericWebExtractor(http=self.http).extract(url)
            src.platform = self.platform
            src.url = normalize_url(url)
            src.transcript = None  # tekst strony IG to głównie śmieci interfejsu
            src.candidate_links = [normalize_url(u) for u in extract_urls(src.description)]
            src.notes.append("Instagram bez yt-dlp: tylko opis (dodaj YTDLP_COOKIES_FILE)")
            return src
