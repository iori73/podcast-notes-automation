#!/usr/bin/env python3
"""Saved Japanese Spotify episodes → natural English audio in a private podcast feed.

    python english_audio.py login            # one-time: log in to Spotify in a browser window
    python english_audio.py sync             # check Your Episodes, process new Japanese saves
    python english_audio.py sync --dry-run   # show what would be queued
    python english_audio.py process <spotify episode url> [--no-publish]
    python english_audio.py status           # per-episode state + feed URL
    python english_audio.py republish        # re-upload every published episode + feed (e.g. after R2 setup)

Runs every 3 hours from launchd (server/com.iorikawano.english-audio.plist).
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import traceback
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
os.chdir(PROJECT_DIR)
for p in ("src", "src/integrations", "local_transcriber"):
    sys.path.insert(0, str(PROJECT_DIR / p))

from en_audio import config as cfgmod  # noqa: E402
from en_audio import library, source  # noqa: E402
from en_audio.feed import Publisher, copy_to_folder  # noqa: E402
from en_audio.state import State, episode_dir, now_iso, run_lock  # noqa: E402
from en_audio.translate import ContentBlocked, LLMStopped, Translator  # noqa: E402
from en_audio.voice import voice_episode  # noqa: E402


def notify(title: str, message: str) -> None:
    print(f"🔔 {title}: {message}")
    script = f'display notification {_as(message)} with title {_as(title)}'
    subprocess.run(["osascript", "-e", script], capture_output=True)


def _as(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"')[:200] + '"'


class Runner:
    def __init__(self, cfg, state: State, publish: bool = True):
        self.cfg = cfg
        self.state = state
        self.publish = publish
        self.publisher = Publisher(cfg)
        self._llm = None

    # Lazy: building UnifiedProcessor probes Gemini (spends a request), so only
    # do it when an episode actually needs translating.
    def generate(self, prompt: str, max_tokens: int):
        if self._llm is None:
            from process_unified import UnifiedProcessor

            self._llm = UnifiedProcessor(llm_backend=self.cfg.llm_backend)
            if not self._llm._llm_available():
                raise LLMStopped("no LLM backend available (Gemini quota or LM Studio down)")
        out = self._llm._llm_generate(prompt, temperature=0.4, max_output_tokens=max_tokens)
        if not out and getattr(self._llm, "last_block_reason", None):
            raise ContentBlocked(f"Gemini safety filter: {self._llm.last_block_reason}")
        return out

    def process(self, ep: dict) -> bool:
        """Advance one episode as far as possible. Returns False if the LLM stopped
        (caller should stop for this run)."""
        eid = ep["id"]
        wd = episode_dir(eid)
        print("\n" + "=" * 60 + f"\n🎧 {ep.get('title')}  ({ep.get('show_name')})\n" + "=" * 60)
        try:
            meta = ep.get("meta") or source.fetch_metadata(ep["url"], ep)
            dur_min = (meta.get("duration_ms") or 0) / 60000
            if dur_min > self.cfg.max_duration_min:
                self.state.upsert(eid, status="skipped:too_long", meta=meta)
                notify("English audio: skipped", f"{ep.get('title')} is {dur_min:.0f} min "
                       f"(limit {self.cfg.max_duration_min})")
                return True
            if not source.is_japanese_meta(meta):
                self.state.upsert(eid, status="skipped:not_japanese", meta=meta)
                return True
            self.state.upsert(eid, meta=meta)

            audio = source.fetch_audio(meta, wd)
            segments = source.transcribe(audio, wd, self.cfg.whisper_model)
            self.state.upsert(eid, status="transcribed", meta=meta)
            self.state.save()

            print(f"\n🌐 Translating ({sum(len(t) for _, t in segments)} JA chars)…")
            script = Translator(self.generate, wd, self.cfg.chunk_chars).translate(meta, segments)
            self.state.upsert(eid, status="translated", title_en=script["title_en"],
                              summary=script["summary"])
            self.state.save()

            print("\n🔊 Voicing with Kokoro…")
            mp3 = voice_episode(wd, self.cfg.voices, self.cfg.tts_python,
                                title=f"[EN] {script['title_en']}", artist=script["show_en"],
                                cover_url=meta.get("cover_image_url"))
            self.state.upsert(eid, status="voiced", mp3_bytes=mp3.stat().st_size,
                              duration_s=source.audio_duration_s(mp3))
            self.state.save()

            if self.publish:
                self.publisher.publish_episode(self.state.get(eid), mp3)
                self.state.upsert(eid, status="published", published_at=now_iso(),
                                  title=meta.get("title"), show_name=meta.get("show_name"),
                                  cover_image_url=meta.get("cover_image_url"), url=meta["url"])
                self.publisher.publish_feed(self.state.published())
                try:
                    copy_to_folder(self.state.get(eid), mp3, self.cfg.copy_dir)
                except OSError as e:
                    print(f"   ⚠️ copy to {self.cfg.copy_dir} failed: {e}")
                self.state.save()
                notify("English audio ready", f"[EN] {script['title_en']}")
            else:
                print(f"\n✅ Done (not published): {mp3}")
            return True
        except LLMStopped as e:
            print(f"\n⏸️  {e} — progress saved; will resume on the next run.")
            self.state.save()
            return False
        except source.NoAudio as e:
            self._fail(eid, "no_audio", str(e), notify_user=True)
        except ContentBlocked as e:
            print(f"\n🚫 {e} — skipping this episode for now.")
            self._fail(eid, "blocked", str(e), notify_user=True)
        except Exception as e:
            traceback.print_exc()
            self._fail(eid, "error", f"{type(e).__name__}: {e}", notify_user=False)
        return True

    def _fail(self, eid, reason, detail, notify_user):
        ep = self.state.get(eid) or {}
        attempts = int(ep.get("attempts") or 0) + 1
        self.state.upsert(eid, status=f"failed:{reason}", error=detail, attempts=attempts,
                          retryable=True)
        self.state.save()
        from en_audio.state import MAX_ATTEMPTS

        if attempts >= MAX_ATTEMPTS or notify_user:
            notify("English audio: failed", f"{ep.get('title', eid)} — {reason}")


def cmd_sync(args, cfg):
    with run_lock():
        state = State()
        try:
            saved = library.fetch_saved_episodes(cfg.browser_profile, limit=args.scan)
        except library.NeedsLogin:
            notify("English audio: login needed", "Run: python english_audio.py login")
            return 2
        print(f"📚 Your Episodes: read {len(saved)} items")
        if not saved:
            notify("English audio: nothing read", "Your Episodes page returned 0 items — check the scraper")
            return 1
        if args.dry_run:
            preview = State.__new__(State)
            preview.path, preview.data = state.path, {"initialized_at": state.data.get("initialized_at"),
                                                      "episodes": dict(state.episodes)}
            queued = preview.register_saved(saved, cfg.initial_backfill)
            for eid in queued:
                e = preview.get(eid)
                print(f"   + {e['title']}  ({e['show_name']})")
            print(f"Would queue {len(queued)} episode(s).")
            return 0
        queued = state.register_saved(saved, cfg.initial_backfill)
        state.save()
        print(f"🆕 Newly queued: {len(queued)}")
        return _drain(state, cfg, limit=args.limit or cfg.max_per_run)


def _drain(state, cfg, limit, publish=True):
    runner = Runner(cfg, state, publish=publish)
    done = 0
    for ep in state.work_queue():
        if done >= limit:
            break
        if not runner.process(ep):
            break
        done += 1
    state.save()
    return 0


def cmd_queue(args, cfg):
    """Add episodes to the work queue by URL (no Spotify login needed). They are
    processed oldest-first by `drain` (or by `sync`) in the order given."""
    with run_lock():
        state = State()
        added = 0
        series = getattr(args, "series", None)
        index = sum(1 for e in state.episodes.values() if series and e.get("series") == series)
        for url in args.urls:
            eid = url.split("/episode/")[-1].split("?")[0]
            ep = state.get(eid)
            if ep and ep.get("status") in ("published", "pending", "transcribed",
                                           "translated", "voiced"):
                print(f"   = already {ep['status']}: {eid}")
                continue
            state.upsert(eid, url=f"https://open.spotify.com/episode/{eid}", status="pending",
                         attempts=0, retryable=False, error=None)
            if series:
                index += 1
                state.upsert(eid, series=series, series_index=index)
            added += 1
        state.save()
        print(f"Queued {added} episode(s). Queue length: {len(state.work_queue())}")
        return 0


def cmd_drain(args, cfg):
    """Process the queue until the per-run limit or the Gemini quota stops us;
    unfinished work resumes on the next run."""
    with run_lock():
        state = State()
        todo = state.work_queue()
        print(f"📋 Queue: {len(todo)} episode(s)")
        if not todo:
            return 0
        return _drain(state, cfg, limit=args.limit or cfg.max_per_run)


def cmd_process(args, cfg):
    with run_lock():
        state = State()
        eid = args.url.split("/episode/")[-1].split("?")[0]
        ep = state.get(eid) or state.upsert(eid, url=f"https://open.spotify.com/episode/{eid}",
                                            status="pending", attempts=0)
        ep.setdefault("url", f"https://open.spotify.com/episode/{eid}")
        if args.retranslate:
            _set_aside_translation(eid)
            state.upsert(eid, status="transcribed")
        ok = Runner(cfg, state, publish=not args.no_publish).process(ep)
        state.save()
        if not ok:
            return 3
        return 1 if str(state.get(eid).get("status", "")).startswith("failed:") else 0


def _set_aside_translation(eid: str) -> None:
    """Move the cached translation + audio into a timestamped backup so the next
    run translates and voices again (the transcript is kept)."""
    from datetime import datetime

    wd = episode_dir(eid)
    backup = wd / "previous" / datetime.now().strftime("%Y%m%d-%H%M%S")
    for name in ("brief.json", "chunks", "script.json", "script.md", "english.mp3"):
        src = wd / name
        if src.exists():
            backup.mkdir(parents=True, exist_ok=True)
            src.rename(backup / name)
    print(f"↪️  previous translation moved to {backup}")


def cmd_status(args, cfg):
    state = State()
    pub = Publisher(cfg)
    print(f"Feed URL: {pub.feed_url()}")
    print(f"Storage:  {'Cloudflare R2' if pub.remote else 'local only (R2 not configured)'}")
    print(f"Initialized: {state.data.get('initialized_at') or 'not yet (first sync pending)'}\n")
    rows = sorted(state.episodes.values(), key=lambda e: e.get("updated_at", ""), reverse=True)
    for e in rows:
        if e.get("status", "").startswith("skipped:") and not args.all:
            continue
        print(f"{e.get('status', '?'):<22} {e.get('title', e['id'])[:60]}"
              + (f"  ← {e['error'][:80]}" if e.get("error") and "failed" in e.get("status", "") else ""))
    if not args.all:
        print("\n(skipped episodes hidden; use --all)")
    return 0


def cmd_republish(args, cfg):
    with run_lock():
        state = State()
        pub = Publisher(cfg)
        for ep in state.published():
            mp3 = episode_dir(ep["id"]) / "english.mp3"
            if mp3.exists():
                print(f"⬆️  {ep.get('title')}")
                pub.publish_episode(ep, mp3)
        pub.publish_feed(state.published())
        state.save()
        print(f"Feed: {pub.feed_url()}")
        return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("login")
    s = sub.add_parser("sync")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--limit", type=int, help="max episodes to process this run")
    s.add_argument("--scan", type=int, default=60, help="how many saved episodes to read")
    p = sub.add_parser("process")
    p.add_argument("url")
    p.add_argument("--no-publish", action="store_true")
    p.add_argument("--retranslate", action="store_true",
                   help="redo translation + voice (old ones are moved to previous/)")
    q = sub.add_parser("queue", help="add episode URLs to the queue")
    q.add_argument("urls", nargs="+")
    q.add_argument("--series", help="series name: its episodes go in one sub-folder, numbered")
    d = sub.add_parser("drain", help="process the queue (no Spotify login needed)")
    d.add_argument("--limit", type=int, help="max episodes this run")
    st = sub.add_parser("status")
    st.add_argument("--all", action="store_true")
    sub.add_parser("republish")
    args = ap.parse_args()
    cfg = cfgmod.load()

    if args.cmd == "login":
        ok = library.login(cfg.browser_profile)
        print("✅ Logged in" if ok else "❌ Login not detected")
        return 0 if ok else 1
    return {"sync": cmd_sync, "process": cmd_process, "status": cmd_status,
            "queue": cmd_queue, "drain": cmd_drain,
            "republish": cmd_republish}[args.cmd](args, cfg)


if __name__ == "__main__":
    sys.exit(main())
