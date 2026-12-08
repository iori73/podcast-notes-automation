"""Kokoro TTS worker. Runs in venv-tts (Python 3.10–3.12; Kokoro doesn't support 3.14).

Usage: venv-tts/bin/python tts_worker.py <script.json> <voices.json> <out.wav>

Self-contained on purpose: it must not import anything from the main venv.
"""

import json
import sys

import numpy as np
import soundfile as sf
from kokoro import KPipeline

SR = 24000
TURN_PAUSE = 0.35
INTRO_PAUSE = 0.9


def main(script_path, voices_path, out_path):
    script = json.load(open(script_path))
    voices = json.load(open(voices_path))
    pipelines = {}

    def pipe_for(voice):
        lang = "b" if voice.startswith("b") else "a"  # bf_/bm_ British, else American
        if lang not in pipelines:
            pipelines[lang] = KPipeline(lang_code=lang, repo_id="hexgrad/Kokoro-82M")
        return pipelines[lang]

    def speak(text, voice):
        parts = [audio for _, _, audio in pipe_for(voice)(text, voice=voice, speed=1.0,
                                                           split_pattern=r"\n+")]
        parts = [p.numpy() if hasattr(p, "numpy") else np.asarray(p) for p in parts]
        return np.concatenate(parts) if parts else np.zeros(0, dtype=np.float32)

    out = []
    total = len(script["lines"])
    if script.get("intro"):
        out += [speak(script["intro"], voices["narrator"]), np.zeros(int(SR * INTRO_PAUSE))]
    for n, line in enumerate(script["lines"], 1):
        voice = voices.get(line["speaker"]) or voices["S1"]
        out += [speak(line["text"], voice), np.zeros(int(SR * TURN_PAUSE))]
        if n % 20 == 0 or n == total:
            print(f"   🔊 {n}/{total} turns", flush=True)
    sf.write(out_path, np.concatenate(out).astype(np.float32), SR)


if __name__ == "__main__":
    main(*sys.argv[1:4])
