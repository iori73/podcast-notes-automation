"""Persistent state: which saved episodes we've seen and how far each one got.

Statuses: pending → transcribed → translated → voiced → published,
or skipped:<reason> / failed:<reason>. Translation progress is kept per chunk
so a Gemini quota stop resumes where it left off.
"""

from __future__ import annotations

import fcntl
import json
import re
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from .config import DATA_DIR

STATE_PATH = DATA_DIR / "state.json"
LOCK_PATH = DATA_DIR / ".lock"

_JA = re.compile(r"[぀-ヿ㐀-鿿ｦ-ﾟ]")
MAX_ATTEMPTS = 3


def is_japanese(*texts: Optional[str]) -> bool:
    return any(_JA.search(t or "") for t in texts)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class State:
    def __init__(self, path: Path = STATE_PATH):
        self.path = path
        if path.exists():
            self.data = json.loads(path.read_text())
        else:
            self.data = {"initialized_at": None, "episodes": {}}

    @property
    def episodes(self) -> Dict[str, dict]:
        return self.data["episodes"]

    @property
    def initialized(self) -> bool:
        return bool(self.data.get("initialized_at"))

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2))
        tmp.replace(self.path)

    def get(self, episode_id: str) -> Optional[dict]:
        return self.episodes.get(episode_id)

    def upsert(self, episode_id: str, **fields) -> dict:
        ep = self.episodes.setdefault(episode_id, {"id": episode_id, "first_seen": now_iso()})
        ep.update(fields)
        ep["updated_at"] = now_iso()
        return ep

    def register_saved(self, saved: List[dict], backfill: int) -> List[str]:
        """Record the saved-episodes list (newest first). Returns ids newly queued.

        First run: everything currently saved becomes the baseline ("seen"), except
        the `backfill` newest Japanese ones, which get queued. Later runs: any id we
        haven't seen before is a new save; Japanese ones are queued, others skipped.
        """
        queued: List[str] = []
        first_run = not self.initialized
        ja_budget = backfill
        for item in saved:
            eid = item["id"]
            if eid in self.episodes:
                continue
            meta = {k: item.get(k) for k in ("url", "title", "show_name", "snippet")}
            if not is_japanese(item.get("title"), item.get("show_name"), item.get("snippet")):
                self.upsert(eid, status="skipped:not_japanese", **meta)
                continue
            if first_run:
                if ja_budget > 0:
                    ja_budget -= 1
                else:
                    self.upsert(eid, status="skipped:baseline", **meta)
                    continue
            self.upsert(eid, status="pending", attempts=0, **meta)
            queued.append(eid)
        if first_run:
            self.data["initialized_at"] = now_iso()
        return queued

    def work_queue(self) -> List[dict]:
        """Episodes still to process, oldest first-seen first (FIFO)."""
        todo = [
            ep for ep in self.episodes.values()
            if ep.get("status") in ("pending", "transcribed", "translated", "voiced")
            or (str(ep.get("status", "")).startswith("failed:")
                and ep.get("retryable") and ep.get("attempts", 0) < MAX_ATTEMPTS)
        ]
        return sorted(todo, key=lambda e: e.get("first_seen", ""))

    def published(self) -> List[dict]:
        eps = [e for e in self.episodes.values() if e.get("status") == "published"]
        return sorted(eps, key=lambda e: e.get("published_at", ""), reverse=True)


@contextmanager
def run_lock():
    """Refuse to run twice at once (launchd + a manual run)."""
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    fh = open(LOCK_PATH, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        raise SystemExit("Another english_audio run is in progress — exiting.")
    try:
        yield
    finally:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()


def episode_dir(episode_id: str) -> Path:
    d = DATA_DIR / "episodes" / episode_id
    d.mkdir(parents=True, exist_ok=True)
    return d


def iter_ids(items: Iterable[dict]) -> List[str]:
    return [i["id"] for i in items]
