"""Episode metadata, original audio and Whisper transcript (all cached per episode)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import List, Optional, Tuple

Segment = Tuple[float, str]


class NoAudio(RuntimeError):
    pass


def fetch_metadata(url: str, hint: dict) -> dict:
    """Spotify metadata. The Web API 403s for this app, so SpotifyClient falls back
    to OpenGraph; fields from the Your Episodes row fill whatever is missing."""
    from spotify import SpotifyClient

    meta = {}
    try:
        meta = SpotifyClient().get_episode_info(url) or {}
    except Exception as e:
        print(f"   ⚠️ Spotify metadata failed: {e}")
    for key in ("title", "show_name"):
        if not meta.get(key) and hint.get(key):
            meta[key] = hint[key]
    meta.setdefault("description", hint.get("snippet", ""))
    meta["url"] = url
    return meta


def fetch_audio(meta: dict, workdir: Path) -> Path:
    """Download the original audio: iTunes/RSS first (also yields show notes), then
    Listen Notes. Mutates meta with show_notes/pub_date when RSS has them."""
    target = workdir / "original.mp3"
    if target.exists() and target.stat().st_size > 100_000:
        return target

    from integrations.itunes_rss import iTunesRSSClient

    itunes = iTunesRSSClient()
    try:
        found = itunes.get_episode_audio(
            show_name=meta.get("show_name", ""),
            episode_title=meta.get("title", ""),
            release_date=meta.get("release_date") or None,
            duration_ms=meta.get("duration_ms") or None,
        )
    except Exception as e:
        print(f"   ⚠️ iTunes/RSS error: {e}")
        found = None
    if found and found.get("audio_url"):
        meta["show_notes"] = found.get("description", "")
        meta["pub_date"] = found.get("pub_date", "")
        if itunes.download_audio(found["audio_url"], str(target)):
            return target

    try:
        from listen_notes import ListenNotesClient

        ln = ListenNotesClient()
        ln.set_language("Japanese")
        ln_url = ln.get_episode_url(meta.get("title", ""), meta.get("show_name"))
        if ln_url:
            path = Path(ln.download_episode(ln_url, meta.get("title", "")))
            check = ln.verify_download(str(path), meta.get("duration_ms"))
            if check.get("valid"):
                path.replace(target)
                return target
    except Exception as e:
        print(f"   ⚠️ Listen Notes error: {e}")

    raise NoAudio("audio not found on iTunes/RSS or Listen Notes")


def transcribe(audio: Path, workdir: Path, model: str) -> List[Segment]:
    """Whisper with language forced to ja (Spotify's language tag is unreliable,
    and auto-detect isn't needed: we only queue Japanese episodes)."""
    cache = workdir / "transcript.json"
    if cache.exists():
        return [tuple(s) for s in json.loads(cache.read_text())]
    from transcriber import WhisperTranscriber

    result = WhisperTranscriber(model_size=model).transcribe(str(audio), language="ja")
    segments = [(round(float(s["start"]), 2), s["text"].strip())
                for s in result.get("segments", []) if s.get("text", "").strip()]
    cache.write_text(json.dumps(segments, ensure_ascii=False))
    return segments


def audio_duration_s(path: Path) -> Optional[float]:
    import subprocess

    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                              "-of", "csv=p=0", str(path)], capture_output=True, text=True,
                             timeout=60)
        return float(out.stdout.strip())
    except Exception:
        return None


def is_japanese_meta(meta: dict) -> bool:
    from .state import is_japanese

    return is_japanese(meta.get("title"), meta.get("show_name"), meta.get("description"))
