"""Video assembly: helpers, plus a small real render at 320x180."""

import copy

import pytest

from src.assets import asset_manager
from src.assets.asset_manager import collect_assets
from src.audio.voice import generate_voice
from src.automation.workspace import save_json, workspace_for
from src.settings import load_config
from src.subtitles.srt import generate_subtitles
from src.video import assemble, check_output
from src.video.assemble import filter_path, ken_burns, sound_effect_events, subtitle_style
from tests.assets.conftest import jpeg_bytes
from tests.media_fakes import FakeVoice, load_fixture_episode


def test_filter_path_escapes_windows_drive():
    assert filter_path(r"C:\Windows\Fonts\a.ttf") == r"'C\:/Windows/Fonts/a.ttf'"


def test_ken_burns_modes():
    for mode in ("zoom_in", "zoom_out", "pan_left", "pan_right"):
        assert "zoompan" in ken_burns(mode, 300, 0.12, 1920, 1080, 30)


def test_subtitle_style_scales_pixels_to_srt_canvas():
    style = subtitle_style(load_config("video"))
    assert "FontSize=13.3" in style  # 50 px on a 1080 frame = 13.3 on libass' 288-line canvas
    assert "Alignment=2" in style


def test_sound_effect_events():
    episode = load_fixture_episode()
    timeline = {"scenes": [{"scene_id": s["scene_id"], "start": float(i * 10)} for i, s in enumerate(episode["scenes"])]}
    events = sound_effect_events(timeline, episode, load_config("video"))
    names = [name for _, name in events]
    assert names.count("whoosh") == 5   # hook->intro->vocabulary->story->recap->outro
    assert names.count("ding") == 4     # words 2-5 (word 1 starts with a section change)


@pytest.fixture
def small_video_config(monkeypatch):
    config = copy.deepcopy(load_config("video"))
    config["output"].update(width=320, height=180, preset="ultrafast", target_seconds=60)
    config["clips"]["preset"] = "ultrafast"
    config["on_screen_text"]["font_size"] = 12
    config["placeholder"]["font_size"] = 16
    config["thumbnail"].update(width=320, height=180)

    def fake_load(name):
        return config if name == "video" else load_config(name)

    monkeypatch.setattr(assemble, "load_config", fake_load)
    monkeypatch.setattr(check_output, "load_config", fake_load)
    return config


@pytest.mark.slow
def test_small_render_passes_output_checks(tmp_path, small_video_config, mp4_bytes, monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "LLM_API_KEY", "ANTHROPIC_PROFILE", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    ws = workspace_for(1, tmp_path)
    episode = load_fixture_episode(scene_count=5)  # hook, hook, intro, vocabulary x2
    save_json(ws.episode_json, episode)
    ws.manual_dir.mkdir(parents=True)
    (ws.manual_dir / "scene_01.mp4").write_bytes(mp4_bytes)        # video asset
    (ws.manual_dir / "scene_04.jpg").write_bytes(jpeg_bytes())     # image asset -> Ken Burns
    # A 5-scene episode is not a valid full lesson, so skip the approval check here.
    monkeypatch.setattr(asset_manager, "check_episode_ready", lambda episode, force: None)
    collect_assets(1, offline=True, allow_missing=True, episodes_root=tmp_path)  # 2,3,5 -> placeholders

    generate_voice(1, tmp_path, voice=FakeVoice())
    generate_subtitles(1, tmp_path)
    final = assemble.assemble_video(1, tmp_path)

    assert final.exists() and ws.thumbnail.exists()
    report = check_output.check_video(1, tmp_path)
    results = {r["check"]: r for r in report["checks"]}
    for name in ("file opens", "has video and audio", "30 fps", "H.264 video", "AAC audio", "MP4 container",
                 "duration matches timeline", "audio and video same length (sync)", "no black segments",
                 "one clip per scene", "narration present for every subtitle"):
        assert results[name]["passed"], results[name]
    assert results["resolution 1920x1080"]["detail"] == "320x180"
    assert not results["every scene has a visual asset"]["passed"]  # placeholders were used
    assert report["qc_frames"]
