"""Asset manager end to end, with fake providers and downloads (no network)."""

import json

import pytest

from src.assets.asset_manager import AssetError, collect_assets
from src.assets.manifest import validate_manifest
from src.assets.providers.base import Candidate
from src.automation.workspace import save_json, workspace_for
from tests.assets.conftest import FakeResponse, FakeSession, jpeg_bytes


class FakeProvider:
    """Returns 4 candidates per search: 3 good videos and 1 broken file."""

    name = "pexels"

    def __init__(self):
        self.searches = []

    def search(self, query, media_type, orientation, per_page):
        self.searches.append((query, media_type))
        base = len(self.searches) * 10
        return [
            Candidate(
                provider="pexels", asset_id=str(base + i), media_type="video",
                page_url=f"https://www.pexels.com/video/x-{base + i}/",
                download_url=f"https://files/{'broken' if i == 0 else 'ok'}/{base + i}.mp4",
                width=1920, height=1080, duration=60, author=f"Author {base + i}", author_url="",
                licence="Pexels License", tags=query.split(), description=query, query=query,
            )
            for i in range(4)
        ]


@pytest.fixture
def workspace(tmp_path, episode):
    ws = workspace_for(1, tmp_path)
    save_json(ws.episode_json, episode)  # fixture status is "approved"
    return ws


@pytest.fixture
def downloads(mp4_bytes):
    return FakeSession([
        ("https://files/ok/", FakeResponse(body=mp4_bytes)),
        ("https://files/broken/", FakeResponse(body=b"this is not a video")),
    ])


@pytest.fixture(autouse=True)
def no_llm(monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "LLM_API_KEY", "ANTHROPIC_PROFILE", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)


def test_collects_assets_for_every_scene(workspace, downloads, tmp_path):
    provider = FakeProvider()
    manifest = collect_assets(1, providers=[provider], episodes_root=tmp_path, session=downloads)

    assert validate_manifest(manifest) == []
    assert manifest["status"] == "complete"
    scene = manifest["scenes"][0]
    assert scene["status"] == "found"
    # The broken file (alt 0) failed verification and was skipped.
    assert scene["primary"]["file"].startswith("assets/videos/scene_01_pexels_")
    assert scene["primary"]["verified"] is True
    assert len(scene["backups"]) == 2
    assert all(b["file"].startswith("assets/backups/scene_01_alt") for b in scene["backups"])
    assert (workspace.root / scene["primary"]["file"]).exists()
    assert not list(workspace.root.rglob("*.part"))

    # No asset used twice as a primary.
    primaries = [s["primary"]["asset_id"] for s in manifest["scenes"]]
    assert len(set(primaries)) == len(primaries)

    episode = json.loads(workspace.episode_json.read_text(encoding="utf-8"))
    assert episode["status"] == "assets_ready"
    assert "on Pexels" in workspace.credits_txt.read_text(encoding="utf-8")
    assert json.loads(workspace.manifest_json.read_text(encoding="utf-8")) == manifest


def test_refuses_draft_episode(workspace, episode, tmp_path):
    save_json(workspace.episode_json, {**episode, "status": "draft"})
    with pytest.raises(AssetError, match="not 'approved'"):
        collect_assets(1, providers=[], episodes_root=tmp_path)


def test_refuses_assets_ready_without_force(workspace, episode, tmp_path):
    save_json(workspace.episode_json, {**episode, "status": "assets_ready"})
    with pytest.raises(AssetError, match="--force"):
        collect_assets(1, providers=[], episodes_root=tmp_path)


def test_refuses_invalid_episode(workspace, episode, tmp_path):
    del episode["story"]
    save_json(workspace.episode_json, episode)
    with pytest.raises(AssetError, match="not valid"):
        collect_assets(1, providers=[], episodes_root=tmp_path)


def test_manual_file_overrides_scene(workspace, downloads, tmp_path):
    workspace.manual_dir.mkdir(parents=True)
    (workspace.manual_dir / "scene_03_my_drawing.jpg").write_bytes(jpeg_bytes())
    provider = FakeProvider()
    manifest = collect_assets(1, providers=[provider], episodes_root=tmp_path, session=downloads)

    scene = manifest["scenes"][2]
    assert scene["status"] == "manual"
    assert scene["primary"]["file"] == "assets/manual/scene_03_my_drawing.jpg"
    assert scene["primary"]["provider"] == "manual"
    assert scene["queries_tried"] == []  # scene 3 was not searched
    assert all(s["queries_tried"] for s in manifest["scenes"] if s["scene_id"] != 3)


def test_offline_without_assets_needs_allow_missing(workspace, tmp_path):
    with pytest.raises(AssetError, match="--allow-missing"):
        collect_assets(1, offline=True, episodes_root=tmp_path)
    manifest = collect_assets(1, offline=True, allow_missing=True, episodes_root=tmp_path, force=False)
    assert manifest["status"] == "incomplete"
    assert all(s["status"] == "missing" for s in manifest["scenes"])
    assert json.loads(workspace.episode_json.read_text(encoding="utf-8"))["status"] == "assets_ready"


def test_rerun_does_not_download_again(workspace, downloads, tmp_path):
    collect_assets(1, providers=[FakeProvider()], episodes_root=tmp_path, session=downloads)
    first_count = len(downloads.calls)
    collect_assets(1, providers=[FakeProvider()], episodes_root=tmp_path, session=downloads, force=True)
    # Files already on disk are kept; only the broken candidates are fetched again.
    assert len(downloads.calls) - first_count < first_count / 2
