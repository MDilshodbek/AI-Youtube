"""Episode folder creation.

Each episode lives in its own folder under ``episodes/`` (for example
``episodes/day-001``) with a fixed set of subdirectories used by the
different production stages.
"""

from pathlib import Path

# Project root is two levels above this file: src/automation/episodes.py
PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_EPISODES_ROOT = PROJECT_ROOT / "episodes"

# Subdirectories created inside every episode folder, one per production stage.
EPISODE_SUBDIRECTORIES = (
    "script",
    "scenes",
    "images",
    "footage",
    "audio",
    "subtitles",
    "thumbnails",
    "output",
)


def format_episode_name(episode_number: int) -> str:
    """Return the folder name for an episode, e.g. 7 -> 'day-007'."""
    # bool is a subclass of int, so reject it explicitly.
    if not isinstance(episode_number, int) or isinstance(episode_number, bool):
        raise TypeError(f"Episode number must be an integer, got {episode_number!r}")
    if episode_number < 1:
        raise ValueError(f"Episode number must be 1 or greater, got {episode_number}")
    return f"day-{episode_number:03d}"


def create_episode(episode_number: int, episodes_root: Path | None = None) -> Path:
    """Create a new episode folder with all production subdirectories.

    Args:
        episode_number: Positive episode number (1 -> ``day-001``).
        episodes_root: Parent folder for episodes. Defaults to ``<project>/episodes``.

    Returns:
        Path to the newly created episode folder.

    Raises:
        FileExistsError: If the episode folder already exists. Existing
            episodes are never modified or overwritten.
    """
    root = Path(episodes_root) if episodes_root is not None else DEFAULT_EPISODES_ROOT
    episode_path = root / format_episode_name(episode_number)

    # mkdir(exist_ok=False) is atomic: it fails if the folder already exists,
    # so an existing episode can never be touched.
    root.mkdir(parents=True, exist_ok=True)
    episode_path.mkdir(exist_ok=False)

    for subdirectory in EPISODE_SUBDIRECTORIES:
        (episode_path / subdirectory).mkdir()

    return episode_path
