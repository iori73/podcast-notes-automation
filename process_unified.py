#!/usr/bin/env python3
"""
Unified Podcast Processing Script

This script implements the recommended workflow:
1. Listen Notes Search -> Download Audio -> Whisper Transcription
2. Fallback: Browser MCP -> Spotify HTML Extraction (Claude-driven)
3. Claude: Chapter Titles + Summary Generation
4. Notion Upload with Cover Image

Usage:
    python process_unified.py <spotify_url> [options]

Examples:
    # Basic usage - Listen Notes search + Whisper
    python process_unified.py "https://open.spotify.com/episode/xxx"
    
    # With language override
    python process_unified.py "https://open.spotify.com/episode/xxx" --language ja
    
    # Process from local HTML (Spotify "Listen Along" export)
    python process_unified.py "https://open.spotify.com/episode/xxx" --html-file transcript.html
    
    # Process from local audio file (skip Listen Notes)
    python process_unified.py "https://open.spotify.com/episode/xxx" --audio-file episode.mp3
    
    # Skip Notion upload
    python process_unified.py "https://open.spotify.com/episode/xxx" --no-notion

    # Use local LM Studio instead of Gemini (OpenAI-compatible localhost:1234)
    python process_unified.py "https://open.spotify.com/episode/xxx" --llm-backend lmstudio --no-notion
"""

import argparse
import json
import sys
import re
import urllib.error
import urllib.request
from pathlib import Path
from datetime import datetime
from typing import List, Tuple, Optional

# Add src directories to path
sys.path.insert(0, 'src')
sys.path.insert(0, 'src/integrations')
sys.path.insert(0, 'local_transcriber')

from spotify import SpotifyClient
from listen_notes import ListenNotesClient
from notion_client import NotionClient
from integrations.itunes_rss import iTunesRSSClient
from utils import load_config
from verification import TranscriptVerifier
from philosophy import load_philosophy

# Label split must tolerate optional markdown bold around the heading and
# either "**Key Takeaways:**" or "**Key Takeaways**:" (LM Studio does both;
# Gemini usually emits the plain form). Same pattern for Summary.
_KEY_TAKEAWAYS_SPLIT = re.compile(
    r'(?:\*\*|__)?\s*Key Takeaways\s*(?:\*\*|__)?\s*[:：]\s*(?:\*\*|__)?\s*\n',
)
_SUMMARY_LABEL = re.compile(
    r'(?:\*\*|__)?\s*Summary\s*(?:\*\*|__)?\s*[:：]\s*(?:\*\*|__)?\s*\n?',
)


class UnifiedProcessor:
    """Unified podcast processing with multiple fallback options."""
    
    def __init__(self, llm_backend: Optional[str] = None):
        self.spotify_client = SpotifyClient()
        self.listen_notes_client = ListenNotesClient()
        self.notion_client = NotionClient()
        self.itunes_client = iTunesRSSClient()

        self.gemini_client = None
        self.gemini_model_name = None
        self.lmstudio_base_url = "http://localhost:1234/v1"
        self.lmstudio_model = "google/gemma-4-e4b"
        self.llm_backend = self._resolve_llm_backend(llm_backend)
        self._init_llm()
        
        self.episode_info = None
        self.transcript = None
        self.timestamps_raw = []
        self.summary = None
        self.key_takeaways = None
        self.chapters = None
        self.category = None
        self.source = None  # 'whisper', 'spotify_html', 'itunes_rss', or 'manual'
        self.verification = None  # VerificationReport, set by STEP 3.5
        self.editor_note = None  # Model's stated reasoning, logged not published

    @staticmethod
    def _resolve_llm_backend(cli_backend: Optional[str]) -> str:
        """CLI overrides config; default remains gemini for safe parallel rollout."""
        if cli_backend:
            return cli_backend
        try:
            config = load_config()
            configured = ((config.get("llm") or {}).get("backend") or "").strip().lower()
            if configured in ("gemini", "lmstudio"):
                return configured
        except Exception:
            pass
        return "gemini"

    def _init_llm(self) -> None:
        if self.llm_backend == "lmstudio":
            self._init_lmstudio()
        else:
            self._init_gemini()

    def _llm_available(self) -> bool:
        if self.llm_backend == "lmstudio":
            return bool(self.lmstudio_model and self.lmstudio_base_url)
        return bool(self.gemini_client and self.gemini_model_name)

    def _llm_model_label(self) -> Optional[str]:
        if self.llm_backend == "lmstudio":
            return self.lmstudio_model
        return self.gemini_model_name

    def _init_lmstudio(self) -> None:
        """Initialize LM Studio OpenAI-compatible endpoint from config."""
        try:
            config = load_config()
            lm = config.get("lmstudio") or {}
            self.lmstudio_base_url = (lm.get("base_url") or self.lmstudio_base_url).rstrip("/")
            self.lmstudio_model = lm.get("model") or self.lmstudio_model
        except Exception as e:
            print(f"⚠️  WARNING: Could not read lmstudio config ({e}); using defaults.")

        probe = self._lmstudio_generate("Reply with exactly: OK", temperature=0.0, max_tokens=16)
        if probe is None:
            print("⚠️  WARNING: LM Studio not reachable — Summary/Key Takeaways/Timestamps will be PLACEHOLDERS only.")
            print(f"   Expected OpenAI-compatible API at {self.lmstudio_base_url}/chat/completions")
            print("   Tip: load the model with enough context, e.g.")
            print(f"        lms load {self.lmstudio_model} --context-length 16384")
            print("   Default context (4096) returns empty HTTP 200 responses for 8k-char chunks.")
            self.lmstudio_model = None
            return
        print(f"✅ LM Studio initialized: {self.lmstudio_model} @ {self.lmstudio_base_url}")

    def _init_gemini(self):
        """Initialize Gemini client if configured.

        NOTE: Gemini is REQUIRED for Summary / Key Takeaways / Timestamps
        generation when --llm-backend gemini (default). If it fails to
        initialize, the script falls back to placeholder text, producing
        broken Notion pages. We loudly warn here so the failure is visible.
        (Bug fixed 2026-05-03: missing google-genai package caused silent
        placeholder output.)
        """
        self.gemini_client = None
        self.gemini_model_name = None
        try:
            config = load_config()
            api_key = (config.get("gemini") or {}).get("api_key")
            if not api_key:
                print("⚠️  WARNING: Gemini api_key missing in config.yaml — Summary/Key Takeaways/Timestamps will be PLACEHOLDERS only.")
                return

            try:
                from google import genai
            except ImportError:
                print("⚠️  WARNING: `google-genai` package not installed — Summary/Key Takeaways/Timestamps will be PLACEHOLDERS only.")
                print("   Fix: pip install google-genai  (also listed in requirements.txt)")
                return

            client = genai.Client(api_key=api_key)
            for name in ["gemini-2.5-flash", "gemini-3-flash-preview", "gemini-3.1-flash-lite-preview", "gemini-2.5-flash-lite", "gemini-2.0-flash"]:
                try:
                    client.models.generate_content(model=name, contents="ping")
                    self.gemini_client = client
                    self.gemini_model_name = name
                    print(f"✅ Gemini initialized: {name}")
                    break
                except Exception:
                    continue
            if not self.gemini_client:
                print("⚠️  WARNING: All Gemini model probes failed — check API key/quota. Output will be PLACEHOLDERS.")
        except Exception as e:
            print(f"⚠️  WARNING: Gemini init failed: {e}. Output will be PLACEHOLDERS.")
            self.gemini_client = None
            self.gemini_model_name = None

    _gemini_call_times: List[float] = []  # class-level shared rate-limit window (set on UnifiedProcessor)

    def _llm_generate(
        self, prompt: str, temperature: float = 0.7, max_output_tokens: int = 4096
    ) -> Optional[str]:
        """Dispatch to the active LLM backend."""
        if self.llm_backend == "lmstudio":
            return self._lmstudio_generate(prompt, temperature=temperature, max_tokens=max_output_tokens)
        return self._gemini_generate(prompt, temperature=temperature, max_output_tokens=max_output_tokens)

    def _lmstudio_generate(
        self,
        prompt: str,
        temperature: float = 0.7,
        max_tokens: int = 4096,
    ) -> Optional[str]:
        """Generate text via LM Studio's OpenAI-compatible chat completions API."""
        if not self.lmstudio_base_url or not self.lmstudio_model:
            return None

        url = f"{self.lmstudio_base_url}/chat/completions"
        payload = {
            "model": self.lmstudio_model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=300) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            choices = data.get("choices") or []
            if not choices:
                print("⚠️ LM Studio returned no choices (empty response — check context-length)")
                return None
            content = (choices[0].get("message") or {}).get("content")
            if content is None or not str(content).strip():
                print("⚠️ LM Studio returned empty content (HTTP 200). "
                      "Often means the model context length is too small for the prompt.")
                return None
            return str(content).strip()
        except urllib.error.URLError as e:
            print(f"⚠️ LM Studio connection error: {e}")
            return None
        except Exception as e:
            print(f"⚠️ LM Studio error: {e}")
            return None

    def _gemini_generate(
        self, prompt: str, temperature: float = 0.7, max_output_tokens: int = 4096
    ) -> Optional[str]:
        """Generate text via Gemini with retry + rate limiting.

        Free tier limit is 5 RPM for gemini-2.5-flash. We enforce a soft
        rate limit (~13s spacing) and retry on 429/503 with backoff.
        """
        if not self.gemini_client or not self.gemini_model_name:
            return None

        import time as _time
        # Soft rate-limit: ensure ≤4 calls in any 70s window before next call
        now = _time.time()
        recent = [t for t in UnifiedProcessor._gemini_call_times if now - t < 70]
        if len(recent) >= 4:
            wait = 70 - (now - recent[-4])
            if wait > 0:
                _time.sleep(wait)

        max_attempts = 6
        delay = 5.0
        last_err = None
        from google.genai import types as _genai_types
        gen_config = _genai_types.GenerateContentConfig(
            max_output_tokens=max_output_tokens,
            temperature=temperature,
            thinking_config=_genai_types.ThinkingConfig(thinking_budget=0),
            safety_settings=[
                # GEMINI_SAFETY_THRESHOLD=OFF for a one-off rerun of an educational episode
                # the default filter refused (e.g. a history-of-sexuality series).
                _genai_types.SafetySetting(
                    category=c,
                    threshold=__import__("os").environ.get("GEMINI_SAFETY_THRESHOLD", "BLOCK_ONLY_HIGH"))
                for c in ("HARM_CATEGORY_HARASSMENT", "HARM_CATEGORY_HATE_SPEECH",
                          "HARM_CATEGORY_SEXUALLY_EXPLICIT", "HARM_CATEGORY_DANGEROUS_CONTENT")
            ],
        )
        self.last_block_reason = None

        for attempt in range(1, max_attempts + 1):
            try:
                resp = self.gemini_client.models.generate_content(
                    model=self.gemini_model_name, contents=prompt, config=gen_config
                )
                UnifiedProcessor._gemini_call_times.append(_time.time())
                UnifiedProcessor._gemini_call_times = UnifiedProcessor._gemini_call_times[-10:]
                text = getattr(resp, "text", None)
                if text:
                    return text.strip()
                reason = None
                candidates = getattr(resp, "candidates", None)
                if candidates:
                    reason = getattr(candidates[0], "finish_reason", None)
                feedback = getattr(resp, "prompt_feedback", None)
                if reason is None and feedback is not None:
                    reason = getattr(feedback, "block_reason", None)
                if any(k in str(reason) for k in ("SAFETY", "PROHIBITED", "BLOCKLIST")):
                    # A content refusal won't change on retry; retrying only spends quota.
                    print(f"⚠️ Gemini refused the request (reason={reason})")
                    self.last_block_reason = str(reason)
                    return None
                if attempt < max_attempts:
                    print(f"⏳ Gemini returned empty response (finish_reason={reason}, attempt {attempt}/{max_attempts}), retrying in {delay:.0f}s...")
                    _time.sleep(delay)
                    delay = min(delay * 1.8, 60)
                    continue
                print(f"⚠️ Gemini gave up after {attempt} attempts: empty response (finish_reason={reason})")
                return None
            except Exception as e:
                last_err = e
                msg = str(e)
                wait_s = delay
                import re as _re
                m = _re.search(r"retryDelay['\"]?\s*:\s*['\"]?(\d+(?:\.\d+)?)s", msg)
                if m:
                    wait_s = float(m.group(1)) + 2
                is_rate = ("429" in msg or "RESOURCE_EXHAUSTED" in msg
                           or "503" in msg or "UNAVAILABLE" in msg)
                if attempt < max_attempts and is_rate:
                    print(f"⏳ Gemini rate/avail issue (attempt {attempt}/{max_attempts}), sleeping {wait_s:.0f}s...")
                    _time.sleep(wait_s)
                    delay = min(delay * 1.8, 60)
                    continue
                print(f"⚠️ Gemini error after {attempt} attempts: {e}")
                return None
        print(f"⚠️ Gemini gave up: {last_err}")
        return None

    def _split_text(self, text: str, max_chars: int) -> List[str]:
        """Split long text into chunks, trying to respect sentence boundaries."""
        if len(text) <= max_chars:
            return [text]
        chunks = []
        buf = ""
        for part in re.split(r"(\n+|。|！|？)", text):
            if not part:
                continue
            if len(buf) + len(part) <= max_chars:
                buf += part
                continue
            if buf.strip():
                chunks.append(buf.strip())
            buf = part
        if buf.strip():
            chunks.append(buf.strip())
        return chunks

    def _to_seconds(self, ts: str) -> int:
        """Convert M:SS or MM:SS to seconds."""
        try:
            mm, ss = ts.split(":")
            return int(mm) * 60 + int(ss)
        except Exception:
            return 0

    def _format_mmss(self, seconds: int) -> str:
        mm = seconds // 60
        ss = seconds % 60
        return f"{mm:02d}:{ss:02d}"

    def _build_chapter_context(self, interval_sec: int = 300, max_items: int = 14) -> List[Tuple[str, str]]:
        """
        Build chapter context lines from timestamps_raw by bucketing into intervals.
        Returns list of (MM:SS, snippet).
        """
        if not self.timestamps_raw:
            return []

        buckets = {}
        for ts, text in self.timestamps_raw:
            sec = self._to_seconds(ts)
            bucket = (sec // interval_sec) * interval_sec
            if bucket not in buckets:
                buckets[bucket] = []
            if text:
                buckets[bucket].append(text.strip())

        items = []
        for bucket in sorted(buckets.keys()):
            combined = " ".join(buckets[bucket])
            combined = re.sub(r"\s+", " ", combined).strip()
            if len(combined) > 220:
                combined = combined[:217] + "..."
            items.append((self._format_mmss(bucket), combined))

        # Ensure 00:00 exists
        if items and items[0][0] != "00:00":
            items.insert(0, ("00:00", items[0][1]))

        if len(items) <= max_items:
            return items

        # For long episodes, pick evenly across the timeline
        step = max(1, len(items) // max_items)
        picked = items[::step][:max_items]
        if picked[-1] != items[-1] and len(picked) < max_items:
            picked.append(items[-1])
        return picked[:max_items]

    @staticmethod
    def _split_takeaways_and_note(text: str) -> Tuple[str, Optional[str]]:
        """Separate Key Takeaways from the trailing 編集メモ block.

        Gemini varies the label's decoration run to run — markdown bold, a leading
        bullet, a fullwidth colon, or no colon at all — so the pattern is
        deliberately permissive. The memo is optional: when the label is absent the
        whole block is Key Takeaways, which must never be lost.
        """
        pattern = r'\n[ \t]*(?:[-*・#>]+[ \t]*)?(?:\*\*|__)?\s*編集メモ\s*(?:\*\*|__)?\s*[:：]?[ \t]*\n?'
        parts = re.split(pattern, text, maxsplit=1)
        if len(parts) == 2:
            # Label present but body empty: still strip the label off the takeaways.
            return parts[0].strip(), parts[1].strip() or None
        return text.strip(), None

    def _generate_summary_and_timestamps(self, language: str):
        """Generate summary and timestamps (chapter titles) from the active LLM."""
        self.llm_ok = True  # set False on any failure below
        if not self._llm_available():
            self.chapters = self._generate_chapter_placeholders()
            self.summary = self._generate_summary_placeholder()
            self.llm_ok = False
            return

        lang = "日本語" if language == "ja" else "English"
        title = (self.episode_info or {}).get("title", "")
        show = (self.episode_info or {}).get("show_name", "")
        print(f"   🧠 LLM backend: {self.llm_backend} ({self._llm_model_label()})")

        # The rules below say what not to do; the philosophy says what a good note
        # is FOR. Without it the output satisfies every constraint and still reads
        # like a neutral abstract. Edited in config/philosophy.md, not here.
        philosophy = load_philosophy(show)
        philosophy_block = f"""
【編集方針（この思想のもとで書く）】
{philosophy}
""".rstrip() if philosophy else ""
        if philosophy:
            print(f"   📐 編集方針を読み込みました（{len(philosophy)}文字）")

        # --- Summary (map-reduce style) ---
        # Previously capped at 6 chunks (start/mid/end sample) to save Gemini
        # free-tier quota. That silently dropped mid-episode content on long
        # transcripts (~48k+ chars) — including rare proper nouns. Feed every
        # chunk; long episodes cost more Gemini calls, which is the correct tradeoff.
        chunks = self._split_text(self.transcript or "", max_chars=8000)
        print(f"   📦 Summary chunks: {len(chunks)} (no mid-episode sampling)")

        chunk_summaries = []
        for idx, chunk in enumerate(chunks, start=1):
            prompt = f"""
あなたは優秀な編集者です。次のポッドキャスト文字起こし（断片）を{lang}で要点整理してください。

条件:
- 断片の要点を箇条書きで5個まで
- 固有名詞/キーワードがあれば含める
- 余計な前置きや自己言及は禁止

番組: {show}
回: {title}

文字起こし（断片 {idx}/{len(chunks)}）:
{chunk}

出力:
- ...
""".strip()
            out = self._llm_generate(prompt)
            if out:
                chunk_summaries.append(out)
            else:
                print(f"   ⚠️ Chunk {idx}/{len(chunks)} summary failed")

        final_prompt = f"""
あなたは優秀な編集者です。以下はポッドキャストの要点メモ（複数断片のまとめ）です。
これを元に、{lang}で「Summary」と「Key Takeaways」を作成してください。
{philosophy_block}

【Summaryの条件】
- 250〜450文字程度（英語の場合は600〜900 characters程度）
- エピソードで実際に議論・紹介された内容を具体的に要約する
- タイトルをそのまま言い換えるだけの要約は禁止
- 番組の定型紹介文（「〜という番組です」など）を含めるのは禁止
- ゲスト紹介だけで終わる要約は禁止
- 「このエピソードでは〜について話されています」という書き方は禁止
- 具体的に何が語られたか、どんな主張・知見・事例・データが紹介されたかを書く
- 内容の推測はせず、与えられた情報の範囲で
- 文字数を超えそうなときは、具体（数字・固有名詞・事例）を削るのではなく扱う話題を絞る
- LaTeX記法や数式記号（$\rightarrow$ など）は使わない。矢印は→、その他の記号も普通の文章として書く
- 要点メモの中に固有名詞（フレームワーク名・製品名・造語）が一度でも出てきたら、それが全体の中で目立たなくても、必ずどこかに残す。頻出テーマだけを拾って一度しか出ない具体名を切り捨てるのは禁止

【Key Takeawaysの条件】
- 箇条書きで3〜5点
- このエピソード固有の学び・気づき・主張を書く
- 「〜について学べます」などの抽象的な表現は禁止
- 具体的な数字・事例・人名・概念名を含める
- LaTeX記法や数式記号は使わない
- 要点メモに登場した固有名詞（フレームワーク名・製品名など）は一度でも出てきたら最低1点はそれに触れる項目を作る

番組: {show}
回: {title}

要点メモ:
{chr(10).join(chunk_summaries) if chunk_summaries else (self.transcript or "")[:12000]}

出力形式（この順番で、見出し行も含めて出力）:
Summary:
...

Key Takeaways:
- ...

編集メモ:
核となる問い: （このエピソードが本当は何を巡って話しているか。1行）
取捨の理由: （何を中心に据え、何を落としたか。1〜2行）
""".strip()
        # temperature 0.3: reduces Gemma LaTeX leakage; also steadies rare proper-noun retention
        final = self._llm_generate(final_prompt, temperature=0.3)
        if final:
            parts = _KEY_TAKEAWAYS_SPLIT.split(final, maxsplit=1)
            if len(parts) == 2:
                summary_part = parts[0]
                # Models sometimes prepend filler before "Summary:". Prefer text
                # after the label so preamble is stripped (no ^ anchor).
                m = _SUMMARY_LABEL.search(summary_part)
                if m:
                    summary_part = summary_part[m.end():]
                self.summary = summary_part.strip()

                # 編集メモ is the model's own account of what it treated as the
                # central question and what it dropped. It is deliberately NOT
                # published to Notion — raw material for revising
                # config/philosophy.md, so split it off before Key Takeaways
                # are used anywhere.
                takeaways, note = self._split_takeaways_and_note(parts[1])
                self.key_takeaways = takeaways
                self.editor_note = note
                if not note:
                    print("   ℹ️  編集メモが取得できませんでした（要約自体には影響しません）")
            else:
                # フォールバック: 分割できなかった場合は全体をsummaryに
                self.summary = final.strip()
                self.key_takeaways = None
                self.llm_ok = False
        else:
            self.summary = self._generate_summary_placeholder()
            self.key_takeaways = None
            self.llm_ok = False

        # --- Timestamps / Chapters ---
        chapter_items = self._build_chapter_context(interval_sec=300, max_items=14)
        if not chapter_items:
            self.chapters = self._generate_chapter_placeholders()
            return

        chapter_context = "\n".join([f"{ts} {snippet}" for ts, snippet in chapter_items if snippet])
        chapter_prompt = f"""
あなたはポッドキャストの編集者です。以下の時刻ごとの内容メモから、章タイトル（チャプター目次）を作ってください。

条件:
- 各行の時刻（MM:SS）はそのまま維持（変更しない）
- 時刻の後に、内容を表す短いタイトルを付ける（{lang}で 15〜30文字程度）
- 出力は「MM:SS タイトル」のみ（余計な説明は禁止）

番組: {show}
回: {title}

内容メモ:
{chapter_context}

出力:
""".strip()
        chapters = self._llm_generate(chapter_prompt)
        if chapters:
            self.chapters = chapters.strip()
        else:
            print("⚠️ Chapter title generation failed — falling back to raw-snippet timestamps (Summary/Key Takeaways unaffected).")
            self.chapters = self._generate_chapter_placeholders()

    VALID_CATEGORIES = [
        "Technology", "Biology & Nature", "Science", "Design & Art",
        "Startup & VC", "Education", "Career", "AI", "Others", "Business"
    ]

    def _classify_category(self, language: str) -> str:
        """Classify episode into a category using the active LLM."""
        if not self._llm_available():
            return "Others"

        title = (self.episode_info or {}).get("title", "")
        show = (self.episode_info or {}).get("show_name", "")
        transcript_head = (self.transcript or "")[:300]

        prompt = f"""Classify this podcast episode into exactly one category.
Return ONLY the category name, nothing else.

Categories: {', '.join(self.VALID_CATEGORIES)}

Title: {title}
Podcast: {show}
Content: {transcript_head}"""

        result = self._llm_generate(prompt)
        if result:
            category = result.strip().strip('"').strip("'")
            # Strip optional markdown decoration some local models add
            category = re.sub(r'^\*+|\*+$', '', category).strip()
            if category in self.VALID_CATEGORIES:
                return category
            # 部分一致で探す
            for valid in self.VALID_CATEGORIES:
                if valid.lower() in category.lower():
                    return valid
        return "Others"

    def process(
        self,
        spotify_url: str,
        language: str = None,
        html_file: str = None,
        audio_file: str = None,
        no_notion: bool = False,
        whisper_model: str = "medium",
        no_verify: bool = False
    ) -> dict:
        """
        Main processing entry point.
        
        Returns:
            dict: Processing result with status and data
        """
        print("=" * 60)
        print("🎙️ UNIFIED PODCAST PROCESSOR")
        print("=" * 60)
        print(f"📌 Spotify URL: {spotify_url}")
        print("=" * 60)
        
        # Step 1: Fetch Spotify Metadata
        print("\n📡 STEP 1: Fetching Spotify Metadata...")
        self.episode_info = self._fetch_spotify_metadata(spotify_url)
        
        if not self.episode_info:
            return {"success": False, "error": "Failed to fetch Spotify metadata"}
        
        self._print_episode_info()
        
        # Determine language (from Spotify or override)
        # Why: Spotify's episode.language is set by the publisher and is sometimes wrong
        # (e.g. ep #382 was tagged "en" despite being Japanese). Whisper treats `language`
        # as a HARD override (not a hint) — passing the wrong code makes it force-fit audio
        # to that language, producing garbage transliteration instead of a real transcript.
        # If you suspect mistagging, pass --language ja|en explicitly, or set language=None
        # below to let Whisper auto-detect.
        detected_language = self.episode_info.get('language', 'ja')
        effective_language = language or detected_language
        print(f"\n🌐 Language: {effective_language}  (source: {'CLI override' if language else 'Spotify metadata'})")
        if not language:
            print("   ⚠️  Spotify metadata may be mistagged. If transcript looks wrong, "
                  "rerun with --language ja or --language en.")
        
        # Step 2: Get Transcript (multiple methods)
        print("\n" + "=" * 60)
        print("STEP 2: Obtaining Transcript")
        print("=" * 60)
        
        transcript_result = None
        
        # Method A: From provided HTML file
        if html_file:
            print(f"\n📄 Using provided HTML file: {html_file}")
            transcript_result = self._extract_from_html(html_file)
            self.source = 'spotify_html'
        
        # Method B: From provided audio file
        elif audio_file:
            print(f"\n🎵 Using provided audio file: {audio_file}")
            transcript_result = self._transcribe_with_whisper(audio_file, effective_language, whisper_model)
            self.source = 'whisper'
        
        # Method C: Listen Notes search -> Download -> Whisper
        else:
            print("\n🔍 Searching Listen Notes...")
            transcript_result = self._process_via_listen_notes(effective_language, whisper_model)
            
            # Fallback: Guide user for Browser MCP
            if not transcript_result:
                print("\n" + "=" * 60)
                print("⚠️ ALL AUTOMATIC METHODS FAILED")
                print("=" * 60)
                print("\n❌ Listen Notes: エピソードが見つかりません")
                print("❌ iTunes/RSS: Apple Podcastに登録されていないか、エピソードが見つかりません")
                print("\n次のステップを試してください:")
                print("\n【オプション1】Browser MCPでSpotify HTMLを取得")
                print("  1. Browser MCPでSpotify URLを開く")
                print("  2. 「聴きながら読む」をクリック")
                print("  3. HTMLをファイルに保存")
                print("  4. このスクリプトを --html-file オプションで再実行")
                print(f"\n  コマンド例:")
                print(f"  python process_unified.py \"{spotify_url}\" --html-file transcript.html")
                print("\n【オプション2】手動で音声ファイルをダウンロード")
                print(f"  python process_unified.py \"{spotify_url}\" --audio-file episode.mp3")
                
                return {
                    "success": False,
                    "error": "All automatic search methods failed (Listen Notes + iTunes/RSS)",
                    "fallback_required": True,
                    "episode_info": self.episode_info
                }
        
        if not transcript_result:
            return {"success": False, "error": "Failed to obtain transcript"}
        
        self.transcript = transcript_result.get('transcript', '')
        self.timestamps_raw = transcript_result.get('timestamps_raw', [])
        
        print(f"\n✅ Transcript obtained!")
        print(f"   Source: {self.source}")
        print(f"   Characters: {len(self.transcript)}")
        print(f"   Timestamps: {len(self.timestamps_raw)} sections")
        
        # Step 3: Generate Chapters and Summary (placeholder for Claude)
        print("\n" + "=" * 60)
        print("STEP 3: Chapter & Summary Generation")
        print("=" * 60)
        print("\n🧠 Generating summary & timestamps...")
        self._generate_summary_and_timestamps(effective_language)

        print("\n🏷️ Classifying category...")
        self.category = self._classify_category(effective_language)
        print(f"   Category: {self.category}")

        # Step 3.5: Verify what we just generated.
        # Everything above is generation; nothing until now checks itself. Whisper
        # misrecognitions and Gemini preamble leakage were previously caught only by
        # a human reading the finished Notion page. This grounds the output against
        # the show's own published notes before anyone reads it.
        if not no_verify:
            print("\n" + "=" * 60)
            print("STEP 3.5: Verification")
            print("=" * 60)
            self._verify_output()

        self._log_generation(effective_language)

        # Step 4: Save Output
        print("\n" + "=" * 60)
        print("STEP 4: Saving Output")
        print("=" * 60)
        
        output_path = self._save_output(spotify_url)
        print(f"✅ Saved to: {output_path}")
        
        # Step 5: Upload to Notion
        if not no_notion:
            if not getattr(self, "llm_ok", True):
                backend = self.llm_backend
                print(f"\n❌ ABORTING Notion upload: {backend} failed to generate Summary/Key Takeaways/Timestamps.")
                print("   The output would be a broken page. Fix the LLM backend (or wait for Gemini quota) and re-run.")
                return {"success": False, "error": "llm_failed", "output_path": str(output_path)}

            print("\n" + "=" * 60)
            print("STEP 5: Uploading to Notion")
            print("=" * 60)

            notion_result = self._upload_to_notion(spotify_url, output_path)
            if notion_result:
                print("✅ Notion upload complete!")
            else:
                print("⚠️ Notion upload failed")
        else:
            print("\n⏩ Skipping Notion upload")
        
        print("\n" + "=" * 60)
        print("✅ PROCESSING COMPLETE")
        print("=" * 60)
        print(f"📂 Output: {output_path}")
        print(f"📊 Source: {self.source}")
        print(f"📝 Characters: {len(self.transcript)}")
        
        return {
            "success": True,
            "output_path": str(output_path),
            "source": self.source,
            "episode_info": self.episode_info,
            "transcript_length": len(self.transcript)
        }
    
    def _fetch_spotify_metadata(self, spotify_url: str) -> dict:
        """Fetch episode metadata from Spotify."""
        try:
            return self.spotify_client.get_episode_info(spotify_url)
        except Exception as e:
            print(f"❌ Spotify API error: {e}")
            return None
    
    def _print_episode_info(self):
        """Print episode information."""
        info = self.episode_info
        print(f"   ✅ Title: {info.get('title', 'N/A')}")
        print(f"   ✅ Podcast: {info.get('show_name', 'N/A')}")
        print(f"   ✅ Release Date: {info.get('release_date', 'N/A')}")
        
        duration_ms = info.get('duration_ms', 0)
        if duration_ms:
            minutes = duration_ms // (1000 * 60)
            seconds = (duration_ms // 1000) % 60
            print(f"   ✅ Duration: {minutes}:{seconds:02d}")
        
        cover_url = info.get('cover_image_url', '')
        if cover_url:
            print(f"   ✅ Cover: {cover_url[:50]}...")
    
    def _process_via_listen_notes(self, language: str, whisper_model: str) -> dict:
        """Try to find and process via Listen Notes, with iTunes/RSS fallback."""
        title = self.episode_info.get('title', '')
        show_name = self.episode_info.get('show_name', '')
        release_date = self.episode_info.get('release_date', '')
        duration_ms = self.episode_info.get('duration_ms')
        
        # Set language for Listen Notes search
        ln_language = "Japanese" if language in ['ja', 'Japanese'] else "English"
        self.listen_notes_client.set_language(ln_language)
        
        # Search for episode
        print(f"\n🔍 Searching: {show_name} - {title}")
        ln_url = self.listen_notes_client.get_episode_url(title, show_name)
        
        if not ln_url:
            print("❌ Episode not found on Listen Notes")
            
            # Try searching local downloads first
            local_file = self._find_local_audio()
            if local_file:
                print(f"✅ Found local file: {local_file}")
                return self._transcribe_with_whisper(str(local_file), language, whisper_model)
            
            # === iTunes/RSS Fallback ===
            print("\n" + "-" * 50)
            print("🔄 Trying iTunes/RSS fallback...")
            print("-" * 50)
            
            itunes_result = self._process_via_itunes_rss(language, whisper_model)
            if itunes_result:
                return itunes_result
            
            return None
        
        print(f"✅ Found: {ln_url}")
        
        # Download audio
        print("\n📥 Downloading audio...")
        try:
            downloaded_file = self.listen_notes_client.download_episode(ln_url, title)
            
            # Verify download
            verification = self.listen_notes_client.verify_download(
                downloaded_file,
                self.episode_info.get('duration_ms')
            )
            
            if not verification.get('valid'):
                print(f"❌ Download verification failed: {verification.get('error')}")
                # Listen Notesのファイルが無効な場合も iTunes/RSS フォールバックを試す
                print("\n" + "-" * 50)
                print("🔄 Trying iTunes/RSS fallback...")
                print("-" * 50)
                itunes_result = self._process_via_itunes_rss(language, whisper_model)
                if itunes_result:
                    return itunes_result
                return None
            
            print(f"✅ Downloaded: {downloaded_file}")
            print(f"   Size: {verification['file_size'] / (1024*1024):.1f}MB")
            
            # Transcribe with Whisper
            return self._transcribe_with_whisper(str(downloaded_file), language, whisper_model)
            
        except Exception as e:
            print(f"❌ Download error: {e}")
            print("\n" + "-" * 50)
            print("🔄 Trying iTunes/RSS fallback...")
            print("-" * 50)
            itunes_result = self._process_via_itunes_rss(language, whisper_model)
            if itunes_result:
                return itunes_result
            return None
    
    def _process_via_itunes_rss(self, language: str, whisper_model: str) -> dict:
        """
        Fallback: Try to find and process via iTunes Search API and RSS feed.
        
        This method:
        1. Searches for the podcast on Apple Podcasts via iTunes API
        2. Gets the RSS feed URL
        3. Parses the RSS to find the episode audio URL
        4. Downloads and transcribes the audio
        """
        title = self.episode_info.get('title', '')
        show_name = self.episode_info.get('show_name', '')
        release_date = self.episode_info.get('release_date', '')
        duration_ms = self.episode_info.get('duration_ms')
        
        try:
            # Search iTunes and get audio URL
            result = self.itunes_client.get_episode_audio(
                show_name=show_name,
                episode_title=title,
                release_date=release_date,
                duration_ms=duration_ms
            )
            
            if not result:
                print("❌ iTunes/RSS search failed")
                return None
            
            audio_url = result.get('audio_url')
            if not audio_url:
                print("❌ No audio URL found in RSS")
                return None
            
            # Download audio
            safe_title = title.replace('/', '／').replace(':', '：').replace('?', '？')
            safe_title = safe_title[:100]  # Limit filename length
            
            downloads_dir = Path('data/downloads')
            downloads_dir.mkdir(parents=True, exist_ok=True)
            
            output_path = downloads_dir / f"{safe_title}.mp3"
            
            if self.itunes_client.download_audio(audio_url, str(output_path)):
                print(f"\n✅ Audio downloaded via iTunes/RSS")
                self.source = 'itunes_rss'
                return self._transcribe_with_whisper(str(output_path), language, whisper_model)
            else:
                print("❌ Audio download failed")
                return None
                
        except Exception as e:
            print(f"❌ iTunes/RSS processing error: {e}")
            import traceback
            traceback.print_exc()
            return None
    
    def _find_local_audio(self) -> Path:
        """Search for matching audio file in local downloads."""
        downloads_dir = Path('data/downloads')
        if not downloads_dir.exists():
            return None
        
        title = self.episode_info.get('title', '')
        show_name = self.episode_info.get('show_name', '')

        STOPWORDS = {
            'the', 'a', 'an', 'is', 'in', 'on', 'of', 'to', 'it', 'at', 'by',
            'for', 'and', 'or', 'what', 'how', 'why', 'who', 'which', 'this',
            'that', 'with', 'are', 'was', 'were', 'be', 'as', 'its', 'like',
            'really', 'here', 'from', 'but', 'not', 'you', 'your', 'about',
        }

        # Extract keywords (English words must be >=4 chars and not a
        # stopword, so coincidental short-word matches can't win)
        keywords = re.findall(r'[\u4e00-\u9fff]+', title)  # Japanese characters
        english_words = re.findall(r'[a-zA-Z]+', title)
        english_words = [w for w in english_words if len(w) >= 4 and w.lower() not in STOPWORDS]
        keywords.extend(english_words)
        keywords = [kw for kw in keywords if len(kw) >= 2]

        best_match = None
        best_score = 0

        for mp3_file in downloads_dir.glob('*.mp3'):
            file_name = mp3_file.name.lower()
            score = 0

            # Direct title match
            is_direct_title_match = title.lower() in file_name or file_name in title.lower()
            if is_direct_title_match:
                score += 10

            # Keyword matching
            matched_keywords = 0
            for kw in keywords:
                if kw.lower() in file_name:
                    score += len(kw)
                    matched_keywords += 1

            # Show name matching
            is_show_name_match = bool(show_name) and show_name.lower() in file_name
            if is_show_name_match:
                score += 5

            # Require at least two distinct meaningful keyword matches (or a
            # show-name/direct-title match) so a couple of coincidental
            # substrings can't win on their own.
            if matched_keywords < 2 and not is_show_name_match and not is_direct_title_match:
                continue

            if score > best_score:
                best_score = score
                best_match = mp3_file

        if best_score >= 8:  # Minimum threshold (raised to avoid false positives)
            return best_match

        return None
    
    def _transcribe_with_whisper(self, audio_path: str, language: str, model_size: str) -> dict:
        """Transcribe audio using local Whisper."""
        print(f"\n🎙️ Transcribing with Whisper (model: {model_size})...")
        
        try:
            from transcriber import WhisperTranscriber
            
            transcriber = WhisperTranscriber(model_size=model_size)
            result = transcriber.transcribe(audio_path, language=language)
            
            self.source = 'whisper'
            
            # Convert segments to timestamps_raw format
            timestamps_raw = []
            for segment in result.get('segments', []):
                start_sec = int(segment['start'])
                minutes = start_sec // 60
                seconds = start_sec % 60
                timestamp = f"{minutes}:{seconds:02d}"
                text = segment['text'].strip()
                timestamps_raw.append((timestamp, text))
            
            return {
                'transcript': result['transcription'],
                'timestamps_raw': timestamps_raw,
                'language': result['language']
            }
            
        except ImportError:
            print("❌ Whisper not available. Install with: pip install openai-whisper")
            return None
        except Exception as e:
            print(f"❌ Whisper error: {e}")
            return None
    
    def _extract_from_html(self, html_path: str) -> dict:
        """Extract transcript from Spotify HTML."""
        from bs4 import BeautifulSoup
        
        html_path = Path(html_path)
        if not html_path.exists():
            print(f"❌ HTML file not found: {html_path}")
            return None
        
        print(f"📄 Extracting from: {html_path}")
        
        with open(html_path, 'r', encoding='utf-8') as f:
            html_content = f.read()
        
        soup = BeautifulSoup(html_content, 'html.parser')
        
        # Extract timestamps and text
        transcript_parts = []
        current_timestamp = None
        
        for element in soup.find_all(['button', 'p']):
            if element.name == 'button':
                span = element.find('span')
                if span:
                    timestamp = span.get_text().strip()
                    if re.match(r'\d+:\d+', timestamp):
                        current_timestamp = timestamp
            elif element.name == 'p':
                text = self._clean_text(element.get_text())
                if text and current_timestamp:
                    transcript_parts.append((current_timestamp, text))
        
        # Group by timestamp
        grouped = {}
        for ts, text in transcript_parts:
            if ts not in grouped:
                grouped[ts] = []
            grouped[ts].append(text)
        
        # Build timestamps_raw and full transcript
        timestamps_raw = []
        full_transcript = []
        
        for ts in sorted(grouped.keys(), key=lambda x: tuple(map(int, x.split(':')))):
            combined_text = ' '.join(grouped[ts])
            timestamps_raw.append((ts, combined_text))
            full_transcript.append(combined_text)
        
        self.source = 'spotify_html'
        
        return {
            'transcript': '\n\n'.join(full_transcript),
            'timestamps_raw': timestamps_raw
        }
    
    def _clean_text(self, text: str) -> str:
        """Clean text from HTML extraction."""
        # Replace newlines with spaces
        text = text.replace('\n', ' ')
        # Multiple spaces to single
        text = re.sub(r'\s+', ' ', text)
        # Remove spaces between Japanese characters
        text = re.sub(
            r'(?<=[\u3040-\u309F\u30A0-\u30FF\u4E00-\u9FFF]) (?=[\u3040-\u309F\u30A0-\u30FF\u4E00-\u9FFF])',
            '', text
        )
        # Remove spaces around punctuation
        text = re.sub(r'\s*([。、！？])\s*', r'\1', text)
        return text.strip()
    
    def _generate_chapter_placeholders(self) -> str:
        """Generate chapter placeholders from timestamps."""
        if not self.timestamps_raw:
            return "チャプター情報なし"
        
        # Select key timestamps (every ~3 minutes)
        key_chapters = []
        last_minute = -3
        
        for ts, text in self.timestamps_raw:
            parts = ts.split(':')
            minutes = int(parts[0])
            
            if minutes >= last_minute + 3:
                # Neutral placeholder ONLY — never emit raw transcript as a title
                # (that produced fragment "titles"). Real titles come from Gemini,
                # or from the batch chapter-title regeneration for existing episodes.
                key_chapters.append(f"{ts} チャプター{len(key_chapters) + 1}")
                last_minute = minutes
        
        return '\n'.join(key_chapters) if key_chapters else "チャプター情報なし"
    
    def _generate_summary_placeholder(self) -> str:
        """Generate a summary placeholder."""
        if not self.transcript:
            return "要約情報なし"
        
        # Use first few sentences as placeholder
        sentences = self.transcript.split('。')[:5]
        summary = '。'.join(s for s in sentences if s.strip())
        if summary and not summary.endswith('。'):
            summary += '。'
        
        if len(summary) > 400:
            summary = summary[:397] + '...'
        
        return summary
    
    def _format_duration(self, duration_ms: int) -> str:
        """Format duration from milliseconds."""
        if not duration_ms:
            return "N/A"
        
        total_seconds = duration_ms // 1000
        hours = total_seconds // 3600
        minutes = (total_seconds % 3600) // 60
        seconds = total_seconds % 60
        
        if hours > 0:
            return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
        return f"{minutes:02d}:{seconds:02d}"
    
    def _break_long_line(self, text: str, max_len: int = 120) -> str:
        """長い1行を max_len 付近で区切り文字（、。スペース等）の直後に改行する。"""
        if len(text) <= max_len:
            return text
        lines = []
        rest = text
        while rest:
            rest = rest.lstrip()
            if not rest:
                break
            if len(rest) <= max_len:
                lines.append(rest)
                break
            chunk = rest[: max_len + 1]
            break_at = -1
            for sep in (" ", "、", "。", ".", "」", "）", ")"):
                pos = chunk.rfind(sep)
                if pos > max_len // 2:
                    break_at = pos + 1
                    break
            if break_at <= 0:
                break_at = max_len
            lines.append(rest[:break_at].strip())
            rest = rest[break_at:]
        return "\n\n".join(lines)

    def _format_transcript_with_newlines(self, text: str) -> str:
        """トランスクリプトを文の区切り（。！？ . ! ?）で改行し、長い塊は約120文字で折り返して読みやすくする。"""
        if not text or not text.strip():
            return text
        t = text.strip()
        # 文末記号の直後に改行を挿入（日本語＋英語）
        t = re.sub(r'([。！？.!?])', r'\1\n\n', t).strip()
        # 改行で区切られた各段落について、長すぎる場合は適切な位置でさらに改行
        parts = [p.strip() for p in t.split("\n\n") if p.strip()]
        formatted = []
        for part in parts:
            formatted.append(self._break_long_line(part, 120))
        return "\n\n".join(formatted)
    
    def _log_generation(self, language: str) -> None:
        """Append one line per episode to data/prompt_log.jsonl.

        Records what the philosophy file said at generation time, what Gemini
        claimed its editorial reasoning was, and what verification found. Without
        this the tuning of config/philosophy.md is unrepeatable guesswork: there is
        no way to ask later whether a wording change actually improved anything.
        """
        try:
            import hashlib
            show = (self.episode_info or {}).get("show_name", "")
            philosophy = load_philosophy(show)
            rep = self.verification

            entry = {
                "timestamp": datetime.now().isoformat(timespec="seconds"),
                "show": show,
                "title": (self.episode_info or {}).get("title", ""),
                "language": language,
                "llm_backend": self.llm_backend,
                "llm_model": self._llm_model_label(),
                "gemini_model": self.gemini_model_name,  # kept for older log consumers
                "philosophy_chars": len(philosophy),
                "philosophy_sha1": hashlib.sha1(philosophy.encode()).hexdigest()[:12] if philosophy else None,
                "summary_chars": len(self.summary or ""),
                "editor_note": self.editor_note,
                "verification": {
                    "misrecognitions": len(rep.misrecognitions) if rep else None,
                    "unconfirmed": len(rep.by_kind("unconfirmed")) if rep else None,
                    "quality_issues": rep.quality_issues if rep else None,
                    "uncovered_topics": rep.uncovered_topics if rep else None,
                } if rep else None,
            }

            log_path = Path("data") / "prompt_log.jsonl"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
            print(f"   🗒️  生成ログを記録: {log_path}")
        except Exception as e:
            # Logging is bookkeeping; never let it fail a completed episode.
            print(f"   ⚠️ 生成ログの記録に失敗: {e}")

    def _verify_output(self) -> None:
        """Ground the generated notes against the show's own published notes.

        Never mutates the transcript or summary. Show notes are human-written and
        carry their own typos, so findings are advisory: they are reported to the
        console, saved next to the output, and appended to Notion as a callout for
        a person to confirm.
        """
        try:
            verifier = TranscriptVerifier(gemini_generate=self._llm_generate)
            self.verification = verifier.verify(
                show_name=self.episode_info.get("show_name", ""),
                episode_title=self.episode_info.get("title", ""),
                transcript=self.transcript or "",
                summary=self.summary,
                key_takeaways=self.key_takeaways,
                chapters=self.chapters,
            )
            self.verification.print_summary()
        except Exception as e:
            # Verification is a safety net, never a gate: a failure here must not
            # cost the user a completed transcription.
            print(f"   ⚠️ Verification skipped due to error: {e}")
            self.verification = None

    def _verification_notion_lines(self) -> list:
        """Flatten the report into callout body lines for Notion."""
        rep = self.verification
        if not rep:
            return []

        lines = []
        real = rep.misrecognitions
        if real:
            lines.append("Whisper が聞き間違えた固有名詞です。公式ショーノートと突き合わせて自動検出しました。")
            for c in real:
                lines.append((f"{c.as_line()}（確度: {c.confidence}）", True))
                if c.context:
                    lines.append((f"文脈: {c.context}", True))

        unconfirmed = rep.by_kind("unconfirmed")
        if unconfirmed:
            lines.append("公式ノートにあるが転写内に見つからなかった語（要目視）:")
            lines += [(c.official, True) for c in unconfirmed]

        if rep.quality_issues:
            lines.append("生成物の品質チェックで見つかった問題:")
            lines += [(i, True) for i in rep.quality_issues]

        if rep.uncovered_topics:
            lines.append("公式ショーノートにあるが要約が触れていないトピック:")
            lines += [(t, True) for t in rep.uncovered_topics]

        if lines and rep.notes_source:
            lines.append(f"照合元: {rep.notes_source}")
        return lines

    def _save_output(self, spotify_url: str) -> Path:
        """Save the processed content to markdown file."""
        title = self.episode_info.get('title', 'Unknown')
        safe_title = title.replace('/', '／').replace(':', '：').replace('?', '？')
        
        output_dir = Path('data/outputs') / safe_title
        output_dir.mkdir(parents=True, exist_ok=True)
        
        output_path = output_dir / 'episode_summary.md'
        
        duration_str = self._format_duration(self.episode_info.get('duration_ms'))
        transcript_formatted = self._format_transcript_with_newlines(self.transcript or "")
        
        key_takeaways_section = ""
        if self.key_takeaways:
            key_takeaways_section = f"""## Key Takeaways

{self.key_takeaways}

"""
        content = f"""## Summary

{self.summary}

{key_takeaways_section}## Timestamps

{self.chapters}

## Transcript

{transcript_formatted}
"""
        
        with open(output_path, 'w', encoding='utf-8') as f:
            f.write(content)

        # Kept out of episode_summary.md on purpose: that file is uploaded verbatim
        # to Notion and must stay the clean template.
        if self.verification and self.verification.has_findings:
            (output_dir / 'verification.md').write_text(
                self.verification.as_markdown(), encoding='utf-8'
            )

        return output_path
    
    def _upload_to_notion(self, spotify_url: str, output_path: Path) -> bool:
        """Upload to Notion database."""
        try:
            with open(output_path, 'r', encoding='utf-8') as f:
                markdown_content = f.read()
            
            duration_ms = self.episode_info.get('duration_ms', 0)
            duration_minutes = duration_ms / (1000 * 60) if duration_ms else None
            
            page_id = self.notion_client.create_page(
                title=self.episode_info.get('title', 'Unknown'),
                markdown_content=markdown_content,
                spotify_url=spotify_url,
                cover_url=self.episode_info.get('cover_image_url'),
                podcast_name=self.episode_info.get('show_name'),
                release_date=self.episode_info.get('release_date'),
                duration_minutes=duration_minutes,
                category=self.category
            )

            if page_id and self.verification and self.verification.has_findings:
                lines = self._verification_notion_lines()
                if lines:
                    self.notion_client.append_callout(
                        page_id=page_id,
                        title="自動検証の結果（公式ショーノートとの照合）",
                        lines=lines,
                        emoji="📝",
                        color="yellow_background",
                    )
                    print("   ✅ 検証結果をページに追記しました")

            return page_id is not None

        except Exception as e:
            print(f"❌ Notion upload error: {e}")
            return False


def main():
    """Main entry point."""
    parser = argparse.ArgumentParser(
        description='Unified Podcast Processor',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
    # Basic: Listen Notes search + Whisper transcription
    python process_unified.py "https://open.spotify.com/episode/xxx"
    
    # From Spotify HTML (when Listen Notes fails)
    python process_unified.py "https://open.spotify.com/episode/xxx" --html-file transcript.html
    
    # From local audio file
    python process_unified.py "https://open.spotify.com/episode/xxx" --audio-file episode.mp3
    
    # Skip Notion upload
    python process_unified.py "https://open.spotify.com/episode/xxx" --no-notion

    # Skip verification (saves one LLM call when quota is tight)
    python process_unified.py "https://open.spotify.com/episode/xxx" --no-verify

    # Local LM Studio instead of Gemini (keep Gemini as default for parallel rollout)
    python process_unified.py "https://open.spotify.com/episode/xxx" --llm-backend lmstudio --no-notion
        """
    )
    
    parser.add_argument('spotify_url', type=str, help='Spotify episode URL')
    parser.add_argument('--language', '-l', type=str, choices=['ja', 'en'], help='Override language detection')
    parser.add_argument('--html-file', type=str, help='Spotify HTML transcript file (fallback)')
    parser.add_argument('--audio-file', type=str, help='Local audio file (skip Listen Notes)')
    parser.add_argument('--whisper-model', type=str, default='medium', choices=['tiny', 'base', 'small', 'medium', 'large'], help='Whisper model size')
    parser.add_argument('--no-notion', action='store_true', help='Skip Notion upload')
    parser.add_argument('--no-verify', action='store_true',
                        help='Skip verification against the show\'s official notes (saves 1 LLM call)')
    parser.add_argument(
        '--llm-backend',
        choices=['gemini', 'lmstudio'],
        default=None,
        help='LLM for Summary/Key Takeaways/Chapters (default: gemini, or config llm.backend)',
    )

    args = parser.parse_args()

    processor = UnifiedProcessor(llm_backend=args.llm_backend)
    result = processor.process(
        spotify_url=args.spotify_url,
        language=args.language,
        html_file=args.html_file,
        audio_file=args.audio_file,
        no_notion=args.no_notion,
        whisper_model=args.whisper_model,
        no_verify=args.no_verify
    )
    
    if result.get('success'):
        sys.exit(0)
    else:
        if result.get('fallback_required'):
            print("\n💡 フォールバック処理が必要です。上記の指示に従ってください。")
        sys.exit(1)


if __name__ == "__main__":
    main()



