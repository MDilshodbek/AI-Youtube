"""Fixtures shared by all test folders."""

import shutil
import subprocess

import pytest


@pytest.fixture(scope="session")
def mp4_bytes(tmp_path_factory) -> bytes:
    """A real 2-second 1280x720 H.264 clip made with ffmpeg."""
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")
    path = tmp_path_factory.mktemp("media") / "clip.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
         "testsrc2=size=1280x720:rate=30:duration=2", "-pix_fmt", "yuv420p", str(path)],
        check=True,
    )
    return path.read_bytes()
