"""Ekstraktory treści dla platform społecznościowych i zwykłych stron."""
from __future__ import annotations

from .base import ExtractedSource, GenericWebExtractor, Transcriber, YtDlpExtractor
from .facebook import FacebookExtractor
from .instagram import InstagramExtractor
from .tiktok import TikTokExtractor
from .youtube import YouTubeExtractor

EXTRACTORS = {
    "youtube": YouTubeExtractor,
    "tiktok": TikTokExtractor,
    "instagram": InstagramExtractor,
    "facebook": FacebookExtractor,
    "other": GenericWebExtractor,
}


def get_extractor(platform: str, **kwargs):
    cls = EXTRACTORS.get(platform, GenericWebExtractor)
    return cls(**kwargs) if cls is not GenericWebExtractor else cls(http=kwargs.get("http"))


__all__ = ["ExtractedSource", "GenericWebExtractor", "Transcriber", "YtDlpExtractor", "get_extractor", "EXTRACTORS"]
