"""TikTok: opis filmu, napisy (jeśli są) i transkrypcja audio — filmy są krótkie, więc audio to główne źródło."""
from __future__ import annotations

from .base import YtDlpExtractor


class TikTokExtractor(YtDlpExtractor):
    platform = "tiktok"

    def author_of(self, info: dict) -> str | None:
        handle = info.get("uploader") or info.get("creator") or info.get("uploader_id")
        return f"@{handle}" if handle and not str(handle).startswith("@") else handle
