"""Turn script.json into a tagged MP3 with Kokoro (subprocess in venv-tts) + ffmpeg."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Dict, Optional

import requests

WORKER = Path(__file__).with_name("tts_worker.py")


def voice_episode(workdir: Path, voices: Dict[str, str], tts_python: str,
                  title: str, artist: str, cover_url: Optional[str]) -> Path:
    mp3 = workdir / "english.mp3"
    if mp3.exists() and mp3.stat().st_size > 10_000:
        return mp3
    if not Path(tts_python).exists():
        raise RuntimeError(f"TTS venv missing: {tts_python} (see README: english audio setup)")

    wav = workdir / "english.wav"
    voices_path = workdir / "voices.json"
    voices_path.write_text(json.dumps(voices))
    subprocess.run([tts_python, str(WORKER), str(workdir / "script.json"), str(voices_path),
                    str(wav)], check=True)

    cover = _download_cover(cover_url, workdir)
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(wav)]
    if cover:
        cmd += ["-i", str(cover), "-map", "0:a", "-map", "1:v", "-c:v", "mjpeg",
                "-disposition:v", "attached_pic"]
    cmd += ["-c:a", "libmp3lame", "-b:a", "64k", "-ac", "1", "-id3v2_version", "3",
            "-metadata", f"title={title}", "-metadata", f"artist={artist}",
            "-metadata", "album=Your Episodes in English", "-metadata", "genre=Podcast",
            str(mp3)]
    subprocess.run(cmd, check=True)
    wav.unlink(missing_ok=True)
    return mp3


def _download_cover(url: Optional[str], workdir: Path) -> Optional[Path]:
    if not url:
        return None
    path = workdir / "cover.jpg"
    if path.exists():
        return path
    try:
        r = requests.get(url, timeout=30)
        r.raise_for_status()
        path.write_bytes(r.content)
        return path
    except Exception as e:
        print(f"   ⚠️ cover download failed: {e}")
        return None
