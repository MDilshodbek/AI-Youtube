"""Automated checks on the exported video (Phase 6 completion checks).

CLI:
    python -m src.video.check_output --episode 1
"""

import argparse
import json
import logging
import sys
from pathlib import Path

from src.audio.voice import load_timeline
from src.automation.workspace import Workspace, save_json, workspace_for
from src.settings import configure_logging, load_config
from src.subtitles.srt import parse_srt
from src.video.ffmpeg import (
    FFmpegError, detect_black_segments, detect_silences, ffprobe, first_stream, parse_frame_rate, run_ffmpeg,
)

logger = logging.getLogger(__name__)

MAX_DEAD_AIR_SECONDS = 3.0
QC_FRAME_COUNT = 6


def check(name: str, passed: bool, detail: str) -> dict:
    return {"check": name, "passed": bool(passed), "detail": detail}


def grab_qc_frames(workspace: Workspace, cue_times: list[float]) -> list[str]:
    """Save frames at a few subtitle midpoints so a person can confirm subtitles render."""
    folder = workspace.video_dir / "qc_frames"
    folder.mkdir(parents=True, exist_ok=True)
    step = max(1, len(cue_times) // QC_FRAME_COUNT)
    saved = []
    for number, time_s in enumerate(cue_times[::step][:QC_FRAME_COUNT], start=1):
        target = folder / f"frame_{number:02d}_{time_s:07.2f}s.jpg"
        run_ffmpeg(["-ss", f"{time_s:.2f}", "-i", workspace.final_video, "-frames:v", "1", "-q:v", "3", target],
                   description="QC frame")
        saved.append(target.relative_to(workspace.root).as_posix())
    return saved


def check_video(episode_number: int, episodes_root: Path | None = None) -> dict:
    config = load_config("video")
    out = config["output"]
    workspace = workspace_for(episode_number, episodes_root)
    results: list[dict] = []
    if not workspace.final_video.exists():
        report = {"passed": False, "checks": [check("file exists", False, f"{workspace.final_video} not found")]}
        save_json(workspace.output_check_json, report)
        return report

    try:
        probe = ffprobe(workspace.final_video)
    except FFmpegError as error:
        report = {"passed": False, "checks": [check("file opens", False, str(error))]}
        save_json(workspace.output_check_json, report)
        return report
    results.append(check("file opens", True, "ffprobe read the file"))

    video, audio = first_stream(probe, "video"), first_stream(probe, "audio")
    results.append(check("has video and audio", bool(video and audio), f"video={bool(video)}, audio={bool(audio)}"))
    if video:
        size = (int(video["width"]), int(video["height"]))
        results.append(check("resolution 1920x1080", size == (out["width"], out["height"]), f"{size[0]}x{size[1]}"))
        fps = parse_frame_rate(video.get("avg_frame_rate", "0/1"))
        results.append(check("30 fps", abs(fps - out["fps"]) < 0.01, f"{fps:.3f} fps"))
        results.append(check("H.264 video", video.get("codec_name") == "h264", video.get("codec_name", "?")))
        results.append(check("yuv420p pixels", video.get("pix_fmt") == out["pixel_format"], video.get("pix_fmt", "?")))
    if audio:
        results.append(check("AAC audio", audio.get("codec_name") == "aac", audio.get("codec_name", "?")))
    results.append(check("MP4 container", "mp4" in probe["format"].get("format_name", ""), probe["format"].get("format_name", "?")))

    duration = float(probe["format"]["duration"])
    timeline = load_timeline(workspace)
    expected = timeline["total_seconds"]
    target, tolerance = out["target_seconds"], out["duration_tolerance"]
    results.append(check("duration matches timeline", abs(duration - expected) < 0.5, f"{duration:.2f} s vs {expected:.2f} s"))
    results.append(check(
        "duration close to target", abs(duration - target) <= target * tolerance,
        f"{duration / 60:.2f} min (target {target / 60:.0f} min ± {tolerance:.0%})",
    ))
    if video and audio:
        v_dur, a_dur = float(video.get("duration", duration)), float(audio.get("duration", duration))
        results.append(check("audio and video same length (sync)", abs(v_dur - a_dur) < 0.15, f"video {v_dur:.2f} s, audio {a_dur:.2f} s"))

    black = detect_black_segments(workspace.final_video)
    results.append(check("no black segments", not black, f"{len(black)} black segment(s) ≥ 0.5 s: {black[:5]}"))

    manifest_path = workspace.manifest_json
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        missing = [s["scene_id"] for s in manifest["scenes"] if s["status"] == "missing"]
        results.append(check("every scene has a visual asset", not missing,
                             f"placeholder cards for scenes {missing}" if missing else "all scenes have assets"))
    results.append(check("one clip per scene", len(list(workspace.clips_dir.glob("scene_*.mp4"))) == len(timeline["scenes"]),
                         f"{len(timeline['scenes'])} scenes"))

    # Narration presence: no long dead air in the final mix where a subtitle is shown.
    cues = parse_srt(workspace.srt_path.read_text(encoding="utf-8-sig"))
    silences = [s for s in detect_silences(workspace.final_video, -50, MAX_DEAD_AIR_SECONDS)]
    silent_cues = [c.index for c in cues for s, e in silences if c.start >= s and c.end <= e]
    results.append(check("narration present for every subtitle", not silent_cues,
                         f"cues inside dead air: {silent_cues[:10]}" if silent_cues else f"{len(cues)} cues, no dead air"))

    frames = grab_qc_frames(workspace, [(c.start + c.end) / 2 for c in cues])
    report = {
        "passed": all(r["passed"] for r in results),
        "checks": results,
        "qc_frames": frames,
        "manual_checks": ["Open the video in a media player", "Look at qc_frames/ to confirm subtitles are readable"],
    }
    save_json(workspace.output_check_json, report)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check the exported video.")
    parser.add_argument("--episode", type=int, required=True)
    args = parser.parse_args(argv)
    configure_logging("video")
    report = check_video(args.episode)
    for result in report["checks"]:
        print(f"  {'PASS' if result['passed'] else 'FAIL'}  {result['check']}: {result['detail']}")
    print("Output check:", "PASSED" if report["passed"] else "FAILED")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
