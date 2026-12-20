"""Thin helpers around the ffmpeg and ffprobe command-line tools."""

import json
import logging
import re
import shutil
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)


class FFmpegError(RuntimeError):
    """ffmpeg/ffprobe is missing or a command failed."""


def find_tool(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise FFmpegError(f"'{name}' was not found on PATH. Install FFmpeg and make sure {name} runs in a terminal.")
    return path


def run_ffmpeg(args: list[str], cwd: Path | None = None, description: str = "ffmpeg") -> str:
    """Run ffmpeg with the given arguments (no shell). Returns stderr; raises on failure."""
    command = [find_tool("ffmpeg"), "-hide_banner", "-nostdin", "-y", *map(str, args)]
    logger.debug("Running %s: %s", description, " ".join(command))
    completed = subprocess.run(command, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if completed.returncode != 0:
        tail = "\n".join(completed.stderr.strip().splitlines()[-15:])
        raise FFmpegError(f"{description} failed (exit {completed.returncode}):\n{tail}")
    return completed.stderr


def ffprobe(path: Path) -> dict:
    """Return ffprobe's JSON for a media file (format + streams)."""
    command = [
        find_tool("ffprobe"), "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", str(path),
    ]
    completed = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if completed.returncode != 0:
        raise FFmpegError(f"ffprobe could not read {path}: {completed.stderr.strip()[:300]}")
    return json.loads(completed.stdout)


def media_duration(path: Path) -> float:
    return float(ffprobe(path)["format"]["duration"])


def first_stream(probe: dict, codec_type: str) -> dict | None:
    return next((s for s in probe.get("streams", []) if s.get("codec_type") == codec_type), None)


def parse_frame_rate(value: str) -> float:
    """'30/1' -> 30.0"""
    numerator, _, denominator = value.partition("/")
    return float(numerator) / float(denominator or 1) if float(denominator or 1) else 0.0


SILENCE_START = re.compile(r"silence_start: (-?[\d.]+)")
SILENCE_END = re.compile(r"silence_end: (-?[\d.]+)")


def detect_silences(path: Path, noise_db: float = -40, min_seconds: float = 0.3) -> list[tuple[float, float]]:
    """Return (start, end) of silent stretches in a file's audio."""
    stderr = run_ffmpeg(
        ["-i", path, "-af", f"silencedetect=noise={noise_db}dB:d={min_seconds}", "-f", "null", "-"],
        description="silencedetect",
    )
    starts = [float(x) for x in SILENCE_START.findall(stderr)]
    ends = [float(x) for x in SILENCE_END.findall(stderr)]
    total = media_duration(path)
    if len(ends) < len(starts):  # silence runs to the end of the file
        ends.append(total)
    return [(max(0.0, s), e) for s, e in zip(starts, ends)]


BLACK_SEGMENT = re.compile(r"black_start:([\d.]+) black_end:([\d.]+) black_duration:([\d.]+)")


def detect_black_segments(path: Path, min_seconds: float = 0.5) -> list[tuple[float, float]]:
    stderr = run_ffmpeg(
        ["-i", path, "-vf", f"blackdetect=d={min_seconds}:pix_th=0.10", "-an", "-f", "null", "-"],
        description="blackdetect",
    )
    return [(float(s), float(e)) for s, e, _ in BLACK_SEGMENT.findall(stderr)]


MEAN_VOLUME = re.compile(r"mean_volume: (-?[\d.]+) dB")
MAX_VOLUME = re.compile(r"max_volume: (-?[\d.]+) dB")


def volume_stats(path: Path, extra_filters: str = "") -> tuple[float, float]:
    """(mean_volume, max_volume) in dB for a file's audio."""
    chain = f"{extra_filters},volumedetect" if extra_filters else "volumedetect"
    stderr = run_ffmpeg(["-i", path, "-af", chain, "-vn", "-f", "null", "-"], description="volumedetect")
    mean, peak = MEAN_VOLUME.search(stderr), MAX_VOLUME.search(stderr)
    if not mean or not peak:
        raise FFmpegError(f"volumedetect gave no result for {path}")
    return float(mean.group(1)), float(peak.group(1))
