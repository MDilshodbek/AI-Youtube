"""SRT creation and checks."""

import pytest

from src.audio.voice import generate_voice
from src.automation.workspace import save_json, workspace_for
from src.settings import load_config
from src.subtitles.srt import (
    Cue, build_cues, check_cue_structure, check_subtitles, format_time, generate_subtitles,
    parse_srt, parse_time, to_srt, wrap_lines, write_srt,
)
from tests.media_fakes import FakeVoice, load_fixture_episode


def test_time_format_round_trip():
    assert format_time(0) == "00:00:00,000"
    assert format_time(3725.5) == "01:02:05,500"
    assert parse_time("00:07:59,999") == pytest.approx(479.999)
    with pytest.raises(ValueError):
        format_time(-1)
    with pytest.raises(ValueError):
        parse_time("00:61:00,000")


def test_wrap_balances_two_lines():
    text = "Today's five words are: exhausted, awkward, generous, whisper"
    wrapped = wrap_lines(text, 42, 2)
    first, second = wrapped.split("\n")
    assert len(first) <= 42 and len(second) <= 42
    assert abs(len(first) - len(second)) < 15


def test_srt_round_trip():
    cues = [Cue(1, 0.5, 2.0, "Hello."), Cue(2, 2.5, 4.0, "Two\nlines")]
    assert parse_srt(to_srt(cues)) == cues


@pytest.mark.parametrize("bad", ["1\n00:00:01,000 -> 00:00:02,000\nx", "x\n00:00:01,000 --> 00:00:02,000\nhi", "1\n00:00:01,000 --> 00:00:02,000"])
def test_parse_rejects_malformed(bad):
    with pytest.raises(ValueError):
        parse_srt(bad)


def test_structure_check_catches_overlap_negative_and_reversed():
    config = load_config("subtitles")
    cues = [Cue(1, 1.0, 3.0, "a"), Cue(2, 2.5, 4.0, "b"), Cue(3, 5.0, 4.5, "c"), Cue(4, 6.0, 99.0, "d")]
    errors = check_cue_structure(cues, config, total_seconds=10)
    assert any("cue 2: overlaps" in e for e in errors)
    assert any("cue 3: end" in e for e in errors)
    assert any("cue 4: ends after" in e for e in errors)


def test_build_cues_never_overlap():
    timeline = {"total_seconds": 5.0, "scenes": [{"cues": [
        {"start": 0.5, "end": 0.9, "text": "Hi."},
        {"start": 1.0, "end": 2.0, "text": "Next line."},
        {"start": 4.0, "end": 4.9, "text": "End."},
    ]}]}
    cues = build_cues(timeline, load_config("subtitles"))
    assert all(a.end <= b.start for a, b in zip(cues, cues[1:]))
    assert cues[0].end >= 0.9 and cues[-1].end <= 5.0


@pytest.fixture
def voiced(tmp_path):
    ws = workspace_for(1, tmp_path)
    save_json(ws.episode_json, load_fixture_episode(scene_count=5))
    generate_voice(1, tmp_path, voice=FakeVoice())
    return ws


def test_generated_subtitles_pass_all_checks(voiced, tmp_path):
    generate_subtitles(1, tmp_path)
    assert check_subtitles(1, tmp_path) == []
    assert voiced.srt_path.read_bytes().startswith(b"\xef\xbb\xbf")  # UTF-8 BOM


def test_shifted_subtitles_fail_audio_check(voiced, tmp_path):
    generate_subtitles(1, tmp_path)
    cues = parse_srt(voiced.srt_path.read_text(encoding="utf-8-sig"))
    shifted = [Cue(c.index, c.start + 3.0, c.end + 3.0, c.text) for c in cues if c.end + 3.0 < 60]
    write_srt(voiced.srt_path, shifted)
    errors = check_subtitles(1, tmp_path)
    assert any("has speech" in e or "has no subtitle" in e for e in errors)


def test_edited_text_fails_text_check(voiced, tmp_path):
    generate_subtitles(1, tmp_path)
    cues = parse_srt(voiced.srt_path.read_text(encoding="utf-8-sig"))
    cues[2] = Cue(cues[2].index, cues[2].start, cues[2].end, "Completely different words")
    write_srt(voiced.srt_path, cues)
    assert any("differs from the narration" in e for e in check_subtitles(1, tmp_path))
