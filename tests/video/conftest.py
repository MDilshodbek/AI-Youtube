"""A small (scaled-down) fully rendered episode, shared by Shorts and QC tests."""

import copy

import pytest

from src.assets import asset_manager
from src.audio.voice import generate_voice
from src.automation.workspace import save_json, workspace_for
from src.settings import load_config
from src.subtitles.srt import generate_subtitles
from src.video import assemble, check_output, shorts
from tests.assets.conftest import jpeg_bytes
from tests.media_fakes import FakeVoice, load_fixture_episode

SCALE = 5  # 1920x1080 -> 384x216, 1080x1920 -> 216x384


def small_configs() -> dict:
    video = copy.deepcopy(load_config("video"))
    video["output"].update(width=384, height=216, preset="ultrafast", target_seconds=60)
    video["clips"]["preset"] = "ultrafast"
    video["on_screen_text"]["font_size"] = 12
    video["placeholder"]["font_size"] = 14
    video["thumbnail"].update(width=1280, height=720)

    short = copy.deepcopy(load_config("shorts"))
    short["size"] = {"width": 1080 // SCALE, "height": 1920 // SCALE}
    short["safe_area"] = {k: v // SCALE for k, v in short["safe_area"].items()}
    for part in ("title", "subtitle_line"):
        short[part]["font_size"] //= SCALE
        short[part]["y"] //= SCALE
    short["subtitles"]["font_size"] //= SCALE
    short["subtitles"]["margin_bottom"] //= SCALE
    short["cards"]["font_size"] //= SCALE
    short["cards"]["think_seconds"] = 0.5
    short["foreground_y"] //= SCALE
    short["background_blur"] = 4
    return {"video": video, "shorts": short}


@pytest.fixture(scope="module")
def rendered(tmp_path_factory, mp4_bytes):
    """Episode with 13 scenes (hook, intro, all vocabulary) rendered small."""
    root = tmp_path_factory.mktemp("episodes")
    configs = small_configs()
    with pytest.MonkeyPatch.context() as mp:
        def fake_load(name):
            return configs.get(name) or load_config(name)

        for module in (assemble, check_output, shorts):
            mp.setattr(module, "load_config", fake_load)
        mp.setattr(asset_manager, "check_episode_ready", lambda episode, force: None)
        for name in ("ANTHROPIC_API_KEY", "LLM_API_KEY", "ANTHROPIC_PROFILE", "ANTHROPIC_AUTH_TOKEN"):
            mp.delenv(name, raising=False)

        ws = workspace_for(1, root)
        save_json(ws.episode_json, load_fixture_episode(scene_count=13))
        ws.manual_dir.mkdir(parents=True)
        (ws.manual_dir / "scene_04.mp4").write_bytes(mp4_bytes)
        (ws.manual_dir / "scene_06.jpg").write_bytes(jpeg_bytes())
        asset_manager.collect_assets(1, offline=True, allow_missing=True, episodes_root=root)
        voice = FakeVoice()
        generate_voice(1, root, voice=voice)
        generate_subtitles(1, root)
        assemble.assemble_video(1, root)
        check_output.check_video(1, root)
        report = shorts.make_all_shorts(1, root, voice=voice)
        yield {"root": root, "workspace": ws, "shorts_report": report, "configs": configs}
