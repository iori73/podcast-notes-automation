"""Settings for the English-audio pipeline (config.yaml `english_audio:` section)."""

from __future__ import annotations

import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Optional

import yaml

PROJECT_DIR = Path(__file__).resolve().parents[2]
CONFIG_PATH = PROJECT_DIR / "config" / "config.yaml"
DATA_DIR = PROJECT_DIR / "data" / "english_audio"

DEFAULT_VOICES = {
    "narrator": "bf_emma",
    "S1": "am_michael",
    "S2": "af_heart",
    "S3": "bm_george",
    "S4": "af_bella",
}


@dataclass
class R2Config:
    account_id: str = ""
    access_key_id: str = ""
    secret_access_key: str = ""
    bucket: str = ""
    public_base_url: str = ""  # e.g. https://pub-xxxx.r2.dev

    @property
    def enabled(self) -> bool:
        return all([self.account_id, self.access_key_id, self.secret_access_key,
                    self.bucket, self.public_base_url])


@dataclass
class EnglishAudioConfig:
    feed_token: str = ""
    max_per_run: int = 3
    initial_backfill: int = 3
    max_duration_min: int = 150
    keep_items: int = 40
    whisper_model: str = "medium"
    chunk_chars: int = 4000
    voices: Dict[str, str] = field(default_factory=lambda: dict(DEFAULT_VOICES))
    tts_python: str = str(PROJECT_DIR / "venv-tts" / "bin" / "python")
    browser_profile: str = str(DATA_DIR / "browser-profile")
    # Optional: also copy each finished episode into a synced folder, e.g.
    # "~/Library/Mobile Documents/com~apple~CloudDocs/Podcasts EN" (iCloud Drive).
    # Off by default: iCloud storage was full on 2026-12-08, so copies never synced.
    copy_dir: str = ""
    r2: R2Config = field(default_factory=R2Config)
    llm_backend: Optional[str] = None

    @property
    def feed_prefix(self) -> str:
        return self.feed_token


def load() -> EnglishAudioConfig:
    raw = {}
    if CONFIG_PATH.exists():
        raw = (yaml.safe_load(CONFIG_PATH.read_text()) or {}).get("english_audio") or {}
    cfg = EnglishAudioConfig()
    for key in ("max_per_run", "initial_backfill", "max_duration_min", "keep_items",
                "whisper_model", "chunk_chars", "tts_python", "browser_profile",
                "llm_backend", "copy_dir"):
        if raw.get(key) is not None:
            setattr(cfg, key, raw[key])
    cfg.voices.update(raw.get("voices") or {})
    cfg.r2 = R2Config(**{k: str(v) for k, v in (raw.get("r2") or {}).items()
                         if k in R2Config.__dataclass_fields__})
    cfg.feed_token = str(raw.get("feed_token") or _persisted_token())
    return cfg


def _persisted_token() -> str:
    """Random path segment so the feed URL can't be guessed. Kept in data/ if
    config.yaml doesn't pin one, so it survives across runs."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    path = DATA_DIR / "feed_token"
    if path.exists():
        return path.read_text().strip()
    token = secrets.token_hex(16)
    path.write_text(token)
    return token
