"""Facebook (rolki, filmy, linki share/r/ i fb.watch): yt-dlp — zwykłe pobranie strony Facebook odrzuca (400)."""
from __future__ import annotations

import re

from .base import ExtractedSource, YtDlpExtractor

# yt-dlp daje tytuł w stylu „435 reactions · 69 shares | <opis> | <autor>”
_STATS_RE = re.compile(r"^[\d.,\sKMk]+(views|reactions|wyświetleń|reakcji)[^|]*\|\s*", re.I)


class FacebookExtractor(YtDlpExtractor):
    platform = "facebook"

    def author_of(self, info: dict) -> str | None:
        return info.get("uploader") or info.get("channel") or info.get("uploader_id")

    def extract(self, url: str) -> ExtractedSource:
        src = super().extract(url)
        if src.title:
            title = _STATS_RE.sub("", src.title)
            if src.author_handle and title.endswith(f"| {src.author_handle}"):
                title = title[: -len(src.author_handle) - 2].rstrip(" |")
            src.title = title[:200] or src.title
        return src
