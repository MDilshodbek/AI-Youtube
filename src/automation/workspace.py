"""The per-episode production folder: output/episodes/episode_NNN/.

Every production stage reads and writes inside this one folder:

    episode_001/
    ├── episode_001.json        approved lesson
    ├── assets/                 visual assets (Phase 3)
    ├── audio/                  narration (Phase 4)
    ├── subtitles/              SRT files (Phase 5)
    ├── video/                  final video, thumbnail, QC frames (Phase 6)
    ├── shorts/                 vertical clips (Phase 9)
    └── qc_report.md            quality-control checklist (Phase 8)
"""

import json
from dataclasses import dataclass
from pathlib import Path

from src.settings import PROJECT_ROOT

EPISODES_ROOT = PROJECT_ROOT / "output" / "episodes"


@dataclass(frozen=True)
class Workspace:
    episode_number: int
    root: Path

    @property
    def name(self) -> str:
        return f"episode_{self.episode_number:03d}"

    # --- Phase 2: content ---
    @property
    def episode_json(self) -> Path:
        return self.root / f"{self.name}.json"

    @property
    def request_json(self) -> Path:
        return self.root / "request.json"

    @property
    def llm_prompt(self) -> Path:
        return self.root / "llm_prompt.txt"

    @property
    def llm_response(self) -> Path:
        return self.root / "llm_response.txt"

    # --- Phase 3: assets ---
    @property
    def assets_dir(self) -> Path:
        return self.root / "assets"

    @property
    def videos_dir(self) -> Path:
        return self.assets_dir / "videos"

    @property
    def images_dir(self) -> Path:
        return self.assets_dir / "images"

    @property
    def backups_dir(self) -> Path:
        return self.assets_dir / "backups"

    @property
    def manual_dir(self) -> Path:
        return self.assets_dir / "manual"

    @property
    def keywords_json(self) -> Path:
        return self.assets_dir / "keywords.json"

    @property
    def manifest_json(self) -> Path:
        return self.assets_dir / "asset_manifest.json"

    @property
    def credits_txt(self) -> Path:
        return self.assets_dir / "credits.txt"

    # --- Phase 4: audio ---
    @property
    def audio_dir(self) -> Path:
        return self.root / "audio"

    @property
    def timeline_json(self) -> Path:
        return self.audio_dir / "timeline.json"

    @property
    def narration_wav(self) -> Path:
        return self.audio_dir / "narration.wav"

    # --- Phase 5: subtitles ---
    @property
    def subtitles_dir(self) -> Path:
        return self.root / "subtitles"

    @property
    def srt_path(self) -> Path:
        return self.subtitles_dir / f"{self.name}.srt"

    # --- Phase 6: video ---
    @property
    def video_dir(self) -> Path:
        return self.root / "video"

    @property
    def clips_dir(self) -> Path:
        return self.video_dir / "clips"

    @property
    def final_video(self) -> Path:
        return self.video_dir / f"{self.name}.mp4"

    @property
    def thumbnail(self) -> Path:
        return self.video_dir / "thumbnail.jpg"

    @property
    def output_check_json(self) -> Path:
        return self.video_dir / "output_check.json"

    # --- Phase 8 and 9 ---
    @property
    def qc_report(self) -> Path:
        return self.root / "qc_report.md"

    @property
    def shorts_dir(self) -> Path:
        return self.root / "shorts"


def workspace_for(episode_number: int, episodes_root: Path | None = None) -> Workspace:
    """Return the workspace paths for an episode (nothing is created)."""
    if not isinstance(episode_number, int) or isinstance(episode_number, bool) or episode_number < 1:
        raise ValueError(f"Episode number must be a positive integer, got {episode_number!r}")
    # Absolute: FFmpeg runs with the workspace as its working folder.
    root = Path(episodes_root).resolve() if episodes_root is not None else EPISODES_ROOT
    return Workspace(episode_number, root / f"episode_{episode_number:03d}")


def create_new_workspace(episodes_root: Path | None = None) -> Workspace:
    """Create the folder for the next free episode number and return it.

    mkdir(exist_ok=False) is atomic, so two runs at once can never get the
    same episode, and an existing episode is never reused or overwritten.
    """
    # Absolute: FFmpeg runs with the workspace as its working folder.
    root = Path(episodes_root).resolve() if episodes_root is not None else EPISODES_ROOT
    root.mkdir(parents=True, exist_ok=True)
    number = next_episode_number(root)
    while True:
        workspace = workspace_for(number, root)
        try:
            workspace.root.mkdir()
            return workspace
        except FileExistsError:
            number += 1


def next_episode_number(episodes_root: Path) -> int:
    """One more than the highest existing episode_NNN folder or JSON file."""
    numbers = [0]
    for path in Path(episodes_root).glob("episode_*"):
        digits = path.stem.removeprefix("episode_")
        if digits.isdigit():
            numbers.append(int(digits))
    return max(numbers) + 1


def load_episode(workspace: Workspace) -> dict:
    if not workspace.episode_json.exists():
        raise FileNotFoundError(f"No episode JSON at {workspace.episode_json}")
    return json.loads(workspace.episode_json.read_text(encoding="utf-8"))


def save_json(path: Path, data: dict) -> None:
    """Write pretty-printed UTF-8 JSON, creating folders as needed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)  # atomic: a crash never leaves half a file


def relative_to_workspace(workspace: Workspace, path: Path) -> str:
    """Path inside the workspace with forward slashes, for manifests."""
    return Path(path).resolve().relative_to(workspace.root.resolve()).as_posix()
