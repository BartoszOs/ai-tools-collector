"""Ustawienia z zmiennych środowiskowych (plik /etc/ai-tools-collector/env)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_DB = "/var/lib/ai-tools-collector/ai_tools.db"
DEFAULT_MD = "/var/lib/ai-tools-collector/tools-md"


def _int_set(raw: str) -> frozenset[int]:
    out = set()
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if part:
            out.add(int(part))
    return frozenset(out)


@dataclass(frozen=True)
class Settings:
    db_path: Path = Path(DEFAULT_DB)
    md_dir: Path = Path(DEFAULT_MD)
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    telegram_bot_token: str = ""
    telegram_allowed_chat_ids: frozenset[int] = field(default_factory=frozenset)
    github_token: str = ""
    # auto | whisper | gemini | off — transkrypcja audio, gdy brak napisów
    audio_transcription: str = "auto"
    max_audio_seconds: int = 900
    # auto | off — odczyt krótkich filmów przez Gemini (tekst na ekranie + mowa)
    video_reading: str = "auto"
    max_video_seconds: int = 300
    # low | medium | high | default — rozdzielczość klatek wideo w Gemini (low oszczędza limit)
    video_resolution: str = "low"
    ytdlp_cookies_file: str = ""
    max_tools_per_source: int = 8
    max_attempts: int = 3

    @classmethod
    def from_env(cls) -> "Settings":
        e = os.environ.get
        return cls(
            db_path=Path(e("AI_TOOLS_DB_PATH") or DEFAULT_DB),
            md_dir=Path(e("TOOLS_MD_DIR") or DEFAULT_MD),
            gemini_api_key=(e("GEMINI_API_KEY") or "").strip(),
            gemini_model=(e("GEMINI_MODEL") or "gemini-3.5-flash-lite").strip(),
            telegram_bot_token=(e("TELEGRAM_BOT_TOKEN") or "").strip(),
            telegram_allowed_chat_ids=_int_set(e("TELEGRAM_ALLOWED_CHAT_ID") or ""),
            github_token=(e("GITHUB_TOKEN") or "").strip(),
            audio_transcription=(e("AUDIO_TRANSCRIPTION") or "auto").strip().lower(),
            max_audio_seconds=int(e("MAX_AUDIO_SECONDS") or 900),
            video_reading=(e("VIDEO_READING") or "auto").strip().lower(),
            max_video_seconds=int(e("MAX_VIDEO_SECONDS") or 300),
            video_resolution=(e("VIDEO_RESOLUTION") or "low").strip().lower(),
            ytdlp_cookies_file=(e("YTDLP_COOKIES_FILE") or "").strip(),
            max_tools_per_source=int(e("MAX_TOOLS_PER_SOURCE") or 8),
            max_attempts=int(e("QUEUE_MAX_ATTEMPTS") or 3),
        )

    def missing_for_bot(self) -> list[str]:
        missing = []
        if not self.gemini_api_key:
            missing.append("GEMINI_API_KEY")
        if not self.telegram_bot_token:
            missing.append("TELEGRAM_BOT_TOKEN")
        if not self.telegram_allowed_chat_ids:
            missing.append("TELEGRAM_ALLOWED_CHAT_ID")
        return missing
