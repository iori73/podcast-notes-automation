"""Context-aware JA→EN translation of a Whisper transcript into a speaker-tagged script.

Step A (1 LLM call): a "context brief" — theme, speakers, glossary, likely
Whisper mishearings — built from the title, show notes and a transcript sample.
Step B (1 call per ~4k JP chars): translate each chunk with the brief and the
last English lines of the previous chunk, so names/terms/tone stay consistent.

Every finished step is written to the episode directory, so a quota stop
(LLMStopped) resumes from the next unfinished chunk on the next run.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Callable, List, Optional, Tuple

Segment = Tuple[float, str]
GenerateFn = Callable[[str, int], Optional[str]]

SPEAKER_IDS = ["S1", "S2", "S3", "S4"]
_LINE = re.compile(r"^\s*\**\s*(S\d+)\s*\**\s*[:：]\s*\**\s*(.+?)\s*$")
MIN_RATIO = 0.6  # English chars per Japanese char below this ⇒ content was dropped


class LLMStopped(RuntimeError):
    """The LLM returned nothing (quota exhausted / backend down). Resume later."""


class ContentBlocked(RuntimeError):
    """The LLM's safety filter refused this episode's text. Skip it, keep the queue moving."""


# ---------------------------------------------------------------- chunking

def chunk_segments(segments: List[Segment], max_chars: int) -> List[List[Segment]]:
    chunks: List[List[Segment]] = []
    buf: List[Segment] = []
    size = 0
    for start, text in segments:
        text = text.strip()
        if not text:
            continue
        if buf and size + len(text) > max_chars:
            chunks.append(buf)
            buf, size = [], 0
        buf.append((start, text))
        size += len(text)
    if buf:
        chunks.append(buf)
    return chunks


def _mmss(sec: float) -> str:
    s = int(sec)
    return f"{s // 60}:{s % 60:02d}"


def _sample_transcript(segments: List[Segment], head: int = 6000, tail: int = 2500) -> str:
    full = "\n".join(t for _, t in segments)
    if len(full) <= head + tail + 2500:
        return full
    mid = len(full) // 2
    return (full[:head] + "\n…\n" + full[mid - 1250: mid + 1250] + "\n…\n" + full[-tail:])


# ---------------------------------------------------------------- parsing

def extract_json(text: str) -> dict:
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.M)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("no JSON object in LLM output")
    return json.loads(text[start:end + 1])


def parse_script_lines(text: str, valid: List[str]) -> List[dict]:
    """Parse `S1: …` lines. Text before the first tagged line (an LLM preamble such
    as "Sure, here is the translation:") is dropped; untagged lines after it are
    continuation of the previous line."""
    lines: List[dict] = []
    for raw in text.splitlines():
        raw = raw.strip()
        if not raw:
            continue
        m = _LINE.match(raw)
        if m:
            spk = m.group(1) if m.group(1) in valid else valid[0]
            lines.append({"speaker": spk, "text": m.group(2).strip()})
        elif lines and not raw.startswith(("```", "---")):
            lines[-1]["text"] += " " + raw
    return lines


def merge_same_speaker(lines: List[dict]) -> List[dict]:
    out: List[dict] = []
    for ln in lines:
        if out and out[-1]["speaker"] == ln["speaker"]:
            out[-1]["text"] += " " + ln["text"]
        else:
            out.append(dict(ln))
    return out


# ---------------------------------------------------------------- prompts

BRIEF_PROMPT = """You are preparing to translate a Japanese podcast episode into natural spoken English.
Read the metadata, show notes and transcript sample below, then write a context brief as JSON.

The transcript comes from automatic speech recognition (Whisper). It has NO speaker labels
and contains mis-heard words, especially names, company names and technical terms.

Return ONLY a JSON object with these keys:
{{
  "title_en": "natural English title of this episode",
  "show_en": "show name in English (keep it if it is already Latin script)",
  "theme": "1-2 sentences: what this episode is about and who it is for",
  "summary": "2-3 sentence English summary of the content",
  "speakers": [
    {{"id": "S1", "name": "romanized name or null", "name_ja": "the name exactly as written in the source, or null", "role": "host / co-host / guest", "evidence": "where the name comes from"}}
  ],
  "glossary": [{{"ja": "term as it appears or should appear", "en": "English rendering"}}],
  "asr_corrections": [{{"heard": "likely mis-recognised text", "correct": "what was actually said"}}],
  "tone": "register and mood (e.g. casual banter between friends, technical deep-dive)"
}}

Rules:
- speakers: 1 to 4 entries, ids S1..S4, main host first. Use a real name ONLY if it appears in the
  title, show notes or the speakers' own words; otherwise set name to null. Never invent names.
  A bare name glued to the start of a transcript line (e.g. "大平 ありがとうございます") is a
  speech-recognition artefact, NOT evidence of a speaker's name.
- glossary: people, companies, products, places, jargon and recurring concepts (up to 40). Use the
  official English spelling when one exists (e.g. company or product names).
- asr_corrections: only where context makes the correct word clear.

# Episode
Show: {show}
Title: {title}

# Show notes
{notes}

# Transcript sample
{sample}
"""

CHUNK_PROMPT = """Translate this part of a Japanese podcast into natural, spoken English, as if the same people
were recording the show in English. This is part {index} of {total}.

# Context brief (use it for names, terms and tone)
{brief}

# How the previous part ended (for continuity — do not repeat it)
{previous}

# Rules
- Translate EVERYTHING that is said, in order. Do not summarise, shorten or skip topics.
- Drop only filler (えー, あの, まあ, なんか), false starts, and pure back-channel noises (うん, はい)
  unless they carry meaning (agreement that answers a question, a laugh at a joke).
- Sound like native English podcasters: idiomatic, relaxed, contractions. Keep jokes and adapt them.
  For a Japan-specific reference an English listener would miss, add a few words of clarification inline.
- Fix speech-recognition errors using the brief and the context. Spell names as in the glossary.
- The transcript has no speaker labels. Mark each speaker turn with its id from the brief, one turn
  per line: `S1: ...`. Infer turn changes from questions and answers, reactions and self-references.
  When you cannot tell, keep the current speaker. Use only these ids: {ids}.
- Output only the tagged lines. No heading, no notes, no preface.

# Japanese transcript (part {index}/{total})
{chunk}
"""


# ---------------------------------------------------------------- pipeline

class Translator:
    def __init__(self, generate: GenerateFn, workdir: Path, chunk_chars: int = 4000):
        self.generate = generate
        self.workdir = workdir
        self.chunk_chars = chunk_chars

    def _call(self, prompt: str, max_tokens: int) -> str:
        out = self.generate(prompt, max_tokens)
        if not out or not out.strip():
            raise LLMStopped("LLM returned no output (quota exhausted or backend down)")
        return out

    def brief(self, meta: dict, segments: List[Segment]) -> dict:
        path = self.workdir / "brief.json"
        if path.exists():
            return json.loads(path.read_text())
        prompt = BRIEF_PROMPT.format(
            show=meta.get("show_name", ""),
            title=meta.get("title", ""),
            notes=(meta.get("show_notes") or meta.get("description") or "(none)")[:3500],
            sample=_sample_transcript(segments),
        )
        last_err = None
        for _ in range(2):
            try:
                brief = extract_json(self._call(prompt, 4096))
                break
            except (ValueError, json.JSONDecodeError) as e:
                last_err = e
        else:
            raise ValueError(f"context brief was not valid JSON: {last_err}")
        speakers = [s for s in (brief.get("speakers") or []) if s.get("id") in SPEAKER_IDS]
        for spk in speakers:
            if spk.get("name") and not name_is_grounded(spk.get("name_ja"), meta, segments):
                print(f"   🧹 dropping ungrounded speaker name {spk.get('name')!r} ({spk.get('name_ja')!r})")
                spk["name"] = None
        brief["speakers"] = speakers or [{"id": "S1", "name": None, "role": "host"}]
        path.write_text(json.dumps(brief, ensure_ascii=False, indent=2))
        return brief

    def translate(self, meta: dict, segments: List[Segment]) -> dict:
        brief = self.brief(meta, segments)
        ids = [s["id"] for s in brief["speakers"]]
        chunks = chunk_segments(segments, self.chunk_chars)
        chunk_dir = self.workdir / "chunks"
        chunk_dir.mkdir(exist_ok=True)
        brief_text = json.dumps({k: brief.get(k) for k in
                                 ("theme", "speakers", "glossary", "asr_corrections", "tone")},
                                ensure_ascii=False, indent=1)
        all_lines: List[dict] = []
        for i, chunk in enumerate(chunks, 1):
            path = chunk_dir / f"{i:03d}.json"
            if path.exists():
                lines = json.loads(path.read_text())
            else:
                lines = self._translate_chunk(i, len(chunks), chunk, brief_text, ids, all_lines)
                path.write_text(json.dumps(lines, ensure_ascii=False, indent=1))
            all_lines.extend(lines)
        script = {
            "title_en": brief.get("title_en") or meta.get("title", ""),
            "show_en": brief.get("show_en") or meta.get("show_name", ""),
            "summary": brief.get("summary", ""),
            "speakers": brief["speakers"],
            "intro": build_intro(brief, meta),
            "lines": merge_same_speaker(all_lines),
        }
        (self.workdir / "script.json").write_text(json.dumps(script, ensure_ascii=False, indent=1))
        (self.workdir / "script.md").write_text(script_markdown(script, meta))
        return script

    def _translate_chunk(self, i, total, chunk, brief_text, ids, done) -> List[dict]:
        ja = "\n".join(f"[{_mmss(s)}] {t}" for s, t in chunk)
        ja_chars = sum(len(t) for _, t in chunk)
        previous = "\n".join(f"{l['speaker']}: {l['text']}" for l in done[-3:]) or "(this is the start)"
        prompt = CHUNK_PROMPT.format(index=i, total=total, brief=brief_text, previous=previous,
                                     ids=", ".join(ids), chunk=ja)
        best: List[dict] = []
        for attempt in range(2):
            lines = parse_script_lines(self._call(prompt, 8192), ids)
            en_chars = sum(len(l["text"]) for l in lines)
            if lines and en_chars >= MIN_RATIO * ja_chars:
                return lines
            if en_chars > sum(len(l["text"]) for l in best):
                best = lines
            print(f"   ⚠️ chunk {i}: output looks short ({en_chars} EN chars for {ja_chars} JA chars), retrying")
            prompt += ("\n\nIMPORTANT: your previous answer left content out. Translate every "
                       "sentence of the transcript above, completely.")
        if not best:
            raise LLMStopped(f"chunk {i}: no usable translation")
        return best


def name_is_grounded(name_ja: Optional[str], meta: dict, segments: List[Segment]) -> bool:
    """A speaker name counts only if it appears in the title/show notes, or in the
    transcript somewhere other than the very start of a segment — Whisper glues
    hallucinated speaker labels there (e.g. "大平 ありがとうございます", cf. PR #13)."""
    if not name_ja:
        return False
    names = [n for n in re.split(r"[\s・/（）()]+", name_ja) if len(n) >= 2] or [name_ja]
    for n in names:
        if any(n in (meta.get(k) or "") for k in ("title", "show_notes", "description")):
            return True
        for _, text in segments:
            idx = text.find(n)
            if idx > 0 and text[:idx].strip():
                return True
    return False


def speaker_label(spk: dict) -> str:
    role = str(spk.get("role") or "").split()
    role = role[0].lower() if role else ""
    return spk.get("name") or {"host": "Host", "co-host": "Co-host", "cohost": "Co-host",
                               "guest": "Guest"}.get(role.rstrip(",;"), spk["id"])


def build_intro(brief: dict, meta: dict) -> str:
    show = brief.get("show_en") or meta.get("show_name", "")
    title = brief.get("title_en") or meta.get("title", "")
    names = [s["name"] for s in brief.get("speakers", []) if s.get("name")]
    intro = f"This is an AI-translated English version of {show}. Episode: {title}."
    if names:
        intro += " You'll hear " + (", ".join(names[:-1]) + " and " + names[-1] if len(names) > 1 else names[0]) + "."
    return intro


def script_markdown(script: dict, meta: dict) -> str:
    names = {s["id"]: speaker_label(s) for s in script["speakers"]}
    out = [f"# {script['title_en']}", "",
           f"*{script['show_en']}* — original: {meta.get('title', '')}", "",
           script.get("summary", ""), "", "---", ""]
    for ln in script["lines"]:
        out += [f"**{names.get(ln['speaker'], ln['speaker'])}:** {ln['text']}", ""]
    return "\n".join(out)
