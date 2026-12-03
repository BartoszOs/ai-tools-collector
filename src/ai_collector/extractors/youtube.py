"""YouTube: metadane, opis, napisy (ręczne/automatyczne), w razie braku — transkrypcja audio."""
from __future__ import annotations

from .base import YtDlpExtractor


class YouTubeExtractor(YtDlpExtractor):
    platform = "youtube"

    def author_of(self, info: dict) -> str | None:
        return info.get("uploader_id") or info.get("channel_handle") or info.get("channel")
