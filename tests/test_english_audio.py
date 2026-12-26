import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from en_audio import feed as feedmod  # noqa: E402
from en_audio.state import State  # noqa: E402
from en_audio.translate import (  # noqa: E402
    LLMStopped, Translator, build_intro, chunk_segments, extract_json, merge_same_speaker,
    parse_script_lines)

SAVED = [  # newest first, like the Your Episodes page
    {"id": "e1", "title": "VETERINARY BIOLOGY with Vernard Hodges", "show_name": "Smologies"},
    {"id": "e2", "title": "143. 現代の言語モデルはどう作られているのか（前編）", "show_name": "fukabori.fm"},
    {"id": "e3", "title": "時代と現代人の食生活の違い", "show_name": "ReTACTION Radio"},
    {"id": "e4", "title": "メタ仕事論 #20", "show_name": "メタ仕事論"},
    {"id": "e5", "title": "#99 ほげ", "show_name": "番組"},
]


def test_first_run_backfills_newest_japanese_only(tmp_path):
    st = State(tmp_path / "s.json")
    queued = st.register_saved(SAVED, backfill=3)
    assert queued == ["e2", "e3", "e4"]
    assert st.get("e1")["status"] == "skipped:not_japanese"
    assert st.get("e5")["status"] == "skipped:baseline"
    assert st.initialized


def test_later_runs_queue_only_new_saves(tmp_path):
    st = State(tmp_path / "s.json")
    st.register_saved(SAVED, backfill=3)
    new = [{"id": "n1", "title": "新しいエピソード", "show_name": "X"}] + SAVED
    assert st.register_saved(new, backfill=3) == ["n1"]
    assert st.register_saved(new, backfill=3) == []


def test_work_queue_fifo_and_retry_limit(tmp_path):
    st = State(tmp_path / "s.json")
    st.register_saved(SAVED, backfill=3)
    st.upsert("e3", status="failed:no_audio", retryable=True, attempts=3)
    ids = [e["id"] for e in st.work_queue()]
    assert "e3" not in ids and ids == sorted(ids, key=lambda i: st.get(i)["first_seen"])
    st.save()
    assert State(tmp_path / "s.json").get("e2")["status"] == "pending"


def test_parse_script_strips_preamble_and_joins_continuations():
    text = ("承知いたしました。以下が翻訳です。\nSure, here it is:\n"
            "S1: Welcome back.\n  And today is special.\n**S2:** Thanks!\nS9: who?\n")
    lines = parse_script_lines(text, ["S1", "S2"])
    assert lines == [
        {"speaker": "S1", "text": "Welcome back. And today is special."},
        {"speaker": "S2", "text": "Thanks!"},
        {"speaker": "S1", "text": "who?"},
    ]
    assert len(merge_same_speaker([{"speaker": "S1", "text": "a"}, {"speaker": "S1", "text": "b"}])) == 1


def test_chunking_respects_size_and_keeps_order():
    segs = [(i * 5.0, "あ" * 300) for i in range(30)]
    chunks = chunk_segments(segs, 1000)
    assert all(sum(len(t) for _, t in c) <= 1000 for c in chunks)
    assert [s for c in chunks for s in c] == segs


def test_extract_json_handles_fences():
    assert extract_json('Here:\n```json\n{"a": 1}\n```') == {"a": 1}


def test_translator_resumes_after_quota_stop(tmp_path):
    segs = [(0.0, "こんにちは" * 200), (60.0, "さようなら" * 200)]
    brief = {"title_en": "T", "show_en": "S", "summary": "x",
             "speakers": [{"id": "S1", "name": "Ken", "name_ja": "ケン", "role": "host"}]}
    calls = {"n": 0}

    def gen(prompt, max_tokens):
        calls["n"] += 1
        if "context brief as JSON" in prompt:
            return json.dumps(brief)
        if calls["n"] == 3:
            return None  # quota ran out on part 2
        return "S1: " + "hello there " * 120

    tr = Translator(gen, tmp_path, chunk_chars=1000)
    with pytest.raises(LLMStopped):
        tr.translate({"title": "t", "show_notes": "ゲストはケン"}, segs)
    assert (tmp_path / "chunks" / "001.json").exists()
    calls["n"] = 10
    script = tr.translate({"title": "t", "show_notes": "ゲストはケン"}, segs)
    assert script["title_en"] == "T" and len(script["lines"]) == 1
    assert "Ken" in script["intro"]


def test_intro_never_invents_names():
    intro = build_intro({"show_en": "fukabori.fm", "title_en": "LLMs",
                         "speakers": [{"id": "S1", "name": None}]}, {})
    assert "hear" not in intro


def test_feed_has_required_itunes_tags(tmp_path, monkeypatch):
    monkeypatch.setattr(feedmod, "DATA_DIR", tmp_path)
    eps = [{"id": "e2", "title": "現代の言語モデル & co", "show_name": "fukabori.fm",
            "url": "https://open.spotify.com/episode/e2", "mp3_bytes": 1234, "duration_s": 3725,
            "published_at": "2026-12-08T00:00:00+00:00", "title_en": "How LLMs are built",
            "cover_image_url": "https://i.scdn.co/image/x"}]
    xml = feedmod.build_feed(eps, "https://pub.example.r2.dev/tok")
    root = ET.fromstring(xml)
    ns = {"itunes": "http://www.itunes.com/dtds/podcast-1.0.dtd"}
    ch = root.find("channel")
    assert ch.find("itunes:block", ns).text == "yes"
    item = ch.find("item")
    assert item.find("title").text == "[EN] 現代の言語モデル & co"
    enc = item.find("enclosure")
    assert enc.get("url") == "https://pub.example.r2.dev/tok/audio/e2.mp3" and enc.get("length") == "1234"
    assert item.find("itunes:duration", ns).text == "1:02:05"


def test_feed_retention_expires_oldest(tmp_path, monkeypatch):
    monkeypatch.setattr(feedmod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(feedmod, "LOCAL_ROOT", tmp_path / "public")
    monkeypatch.setattr(feedmod, "ensure_channel_cover", lambda: None)
    from en_audio.config import EnglishAudioConfig

    cfg = EnglishAudioConfig(feed_token="tok", keep_items=2)
    eps = [{"id": f"e{i}", "title": "t", "published_at": f"2026-12-0{9 - i}T00:00:00+00:00"}
           for i in range(3)]
    feedmod.Publisher(cfg).publish_feed(eps)
    assert eps[2]["status"] == "expired"
    assert ET.parse(tmp_path / "public" / "tok" / "feed.xml").getroot().find("channel").findall("item").__len__() == 2


def test_hallucinated_line_start_name_is_not_grounded():
    from en_audio.translate import name_is_grounded

    segs = [(1.0, "大平 ありがとうございます"), (2.0, "秋葉さんよろしくお願いします")]
    meta = {"title": "143. 言語モデル / iwiwi", "show_notes": "Sakana AIの秋葉(iwiwi)さんをゲストに"}
    assert not name_is_grounded("大平", meta, segs)
    assert name_is_grounded("秋葉", meta, segs)
    assert name_is_grounded("秋葉 拓哉", meta, segs)
    assert not name_is_grounded(None, meta, segs)


def test_queue_command_adds_in_order_and_skips_done(tmp_path, monkeypatch):
    import contextlib
    import importlib
    import types
    s = State(tmp_path / "state.json")
    s.upsert("done1", status="published")
    s.save()
    ea = importlib.import_module("english_audio")
    monkeypatch.setattr(ea, "State", lambda: State(tmp_path / "state.json"))
    monkeypatch.setattr(ea, "run_lock", contextlib.nullcontext)
    args = types.SimpleNamespace(urls=[
        "https://open.spotify.com/episode/aaa?si=x",
        "https://open.spotify.com/episode/done1",
        "https://open.spotify.com/episode/bbb",
    ])
    assert ea.cmd_queue(args, None) == 0
    st = State(tmp_path / "state.json")
    assert [e["id"] for e in st.work_queue()] == ["aaa", "bbb"]
    assert st.get("done1")["status"] == "published"


def test_series_files_go_in_one_numbered_folder(tmp_path):
    mp3 = tmp_path / "english.mp3"
    mp3.write_bytes(b"x")
    (tmp_path / "script.md").write_text("s")
    ep = {"id": "e", "show_name": "COTEN", "title": "【26-10】Ten", "series": "COTEN 性の歴史",
          "series_index": 10}
    out = feedmod.copy_to_folder(ep, mp3, str(tmp_path / "drive"))
    assert out == tmp_path / "drive" / "COTEN 性の歴史" / "10 [EN] COTEN - 【26-10】Ten.mp3"
    assert (out.parent / "10 [EN] COTEN - 【26-10】Ten (script).md").exists()
    loose = feedmod.copy_to_folder({"id": "x", "show_name": "S", "title": "T"}, mp3,
                                   str(tmp_path / "drive"))
    assert loose == tmp_path / "drive" / "[EN] S - T.mp3"


def test_queue_series_numbers_continue(tmp_path, monkeypatch):
    import contextlib
    import importlib
    import types
    ea = importlib.import_module("english_audio")
    monkeypatch.setattr(ea, "State", lambda: State(tmp_path / "state.json"))
    monkeypatch.setattr(ea, "run_lock", contextlib.nullcontext)
    ea.cmd_queue(types.SimpleNamespace(urls=["/episode/a", "/episode/b"], series="S"), None)
    ea.cmd_queue(types.SimpleNamespace(urls=["/episode/c"], series="S"), None)
    st = State(tmp_path / "state.json")
    assert [st.get(i)["series_index"] for i in "abc"] == [1, 2, 3]


def test_content_block_is_per_episode_not_a_quota_stop():
    import importlib
    ea = importlib.import_module("english_audio")
    from en_audio.translate import ContentBlocked
    r = ea.Runner.__new__(ea.Runner)
    r._llm = type("L", (), {"last_block_reason": "SAFETY",
                            "_llm_generate": lambda self, *a, **k: None})()
    with pytest.raises(ContentBlocked):
        r.generate("p", 10)
