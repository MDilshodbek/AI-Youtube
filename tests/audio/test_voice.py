"""Narration generation with a fake Piper voice."""

import json

import pytest

from src.audio.voice import VoiceError, generate_voice, split_into_lines, tts_text
from src.automation.workspace import save_json, workspace_for
from src.video.ffmpeg import media_duration
from tests.media_fakes import FakeVoice, load_fixture_episode


def test_split_keeps_short_sentences_whole():
    assert split_into_lines("Hello there. How are you?", 42, 2) == ["Hello there.", "How are you?"]


def test_split_long_sentence_at_commas_then_words():
    text = ("Today's five words are: exhausted, awkward, generous, whisper, and stubborn, "
            "and you will hear all of them in a very funny story about a parrot.")
    lines = split_into_lines(text, 42, 2)
    assert all(len(line) <= 84 for line in lines)
    assert " ".join(lines) == text


def test_tts_text_softens_respellings_only():
    assert tts_text("Say it: ig-ZAW-stid.") == "Say it: ig zaw stid."
    assert tts_text("a well-known word") == "a well-known word"


@pytest.fixture
def workspace(tmp_path):
    ws = workspace_for(1, tmp_path)
    save_json(ws.episode_json, load_fixture_episode(scene_count=4))
    return ws


def test_generate_voice_timeline(workspace, tmp_path):
    voice = FakeVoice()
    timeline = generate_voice(1, tmp_path, voice=voice)

    scenes = timeline["scenes"]
    assert [s["scene_id"] for s in scenes] == [1, 2, 3, 4]
    start = 0.0
    for scene in scenes:
        assert scene["start"] == pytest.approx(start, abs=0.002)
        assert scene["length"] >= scene["planned_seconds"]
        assert scene["cues"][0]["start"] >= scene["start"]
        assert scene["cues"][-1]["end"] <= scene["start"] + scene["length"]
        assert (workspace.root / scene["audio_file"]).exists()
        start += scene["length"]
    assert timeline["total_seconds"] == pytest.approx(start, abs=0.002)
    assert media_duration(workspace.narration_wav) == pytest.approx(timeline["total_seconds"], abs=0.05)
    # Respellings were softened before synthesis.
    assert any("ig zaw stid" in text for text in voice.texts)
    assert json.loads(workspace.timeline_json.read_text(encoding="utf-8")) == timeline


def test_long_narration_extends_the_scene(workspace, tmp_path):
    episode = load_fixture_episode(scene_count=2)
    episode["scenes"][1]["narration"] = " ".join(["This is a much longer narration line."] * 6)
    save_json(workspace.episode_json, episode)
    timeline = generate_voice(1, tmp_path, voice=FakeVoice())
    scene = timeline["scenes"][1]
    assert scene["length"] > scene["planned_seconds"]
    assert scene["cues"][-1]["end"] < scene["start"] + scene["length"]  # never cut off


def test_draft_episode_is_refused(workspace, tmp_path):
    save_json(workspace.episode_json, {**load_fixture_episode(2), "status": "draft"})
    with pytest.raises(VoiceError, match="approve"):
        generate_voice(1, tmp_path, voice=FakeVoice())
