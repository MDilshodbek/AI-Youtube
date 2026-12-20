"""Check that a downloaded or manual file is real, readable media of usable size."""

from dataclasses import dataclass
from pathlib import Path

from PIL import Image, UnidentifiedImageError

from src.video.ffmpeg import FFmpegError, ffprobe, first_stream

VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm", ".m4v"}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
MIN_VIDEO_SECONDS = 1.0


@dataclass
class VerifyResult:
    ok: bool
    media_type: str
    width: int = 0
    height: int = 0
    duration: float | None = None
    error: str = ""


def media_type_for(path: Path) -> str | None:
    suffix = Path(path).suffix.lower()
    if suffix in VIDEO_EXTENSIONS:
        return "video"
    if suffix in IMAGE_EXTENSIONS:
        return "image"
    return None


def verify_video(path: Path, min_width: int, min_height: int) -> VerifyResult:
    try:
        probe = ffprobe(path)
    except FFmpegError as error:
        return VerifyResult(False, "video", error=str(error))
    stream = first_stream(probe, "video")
    if not stream:
        return VerifyResult(False, "video", error="no video stream")
    width, height = int(stream.get("width", 0)), int(stream.get("height", 0))
    duration = float(probe.get("format", {}).get("duration") or 0)
    result = VerifyResult(True, "video", width, height, duration)
    if duration < MIN_VIDEO_SECONDS:
        result.ok, result.error = False, f"too short ({duration:.1f} s)"
    elif max(width, height) < min_width or min(width, height) < min_height:
        result.ok, result.error = False, f"too small ({width}x{height})"
    return result


def verify_image(path: Path, min_width: int, min_height: int) -> VerifyResult:
    try:
        with Image.open(path) as image:
            image.verify()  # detects truncated/corrupt files
        with Image.open(path) as image:
            width, height = image.size
    except (OSError, UnidentifiedImageError) as error:
        return VerifyResult(False, "image", error=f"unreadable image: {error}")
    result = VerifyResult(True, "image", width, height)
    if max(width, height) < min_width or min(width, height) < min_height:
        result.ok, result.error = False, f"too small ({width}x{height})"
    return result


def verify_media(path: Path, media: dict) -> VerifyResult:
    """Verify a file by its extension, using the minimum sizes from config/assets.yaml."""
    path = Path(path)
    if not path.exists() or path.stat().st_size == 0:
        return VerifyResult(False, media_type_for(path) or "unknown", error="file missing or empty")
    kind = media_type_for(path)
    if kind == "video":
        return verify_video(path, media["min_video_width"], media["min_video_height"])
    if kind == "image":
        return verify_image(path, media["min_image_width"], media["min_image_height"])
    return VerifyResult(False, "unknown", error=f"unsupported file type {path.suffix}")
