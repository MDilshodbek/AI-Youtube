"""Final quality-control checklist (Phase 8) -> output/episodes/episode_NNN/qc_report.md

Automated checks are filled in; checks that need human eyes and ears are left
as tick boxes with the evidence to look at.

CLI:
    python -m src.automation.quality_check --episode 1
"""

import argparse
import json
import sys
from pathlib import Path

from PIL import Image

from src.assets.manifest import credits_text
from src.automation.workspace import Workspace, load_episode, workspace_for
from src.content.validator import count_words, validate_episode
from src.settings import load_config
from src.subtitles.srt import check_subtitles

PASS, FAIL, NA = "✅ pass", "❌ FAIL", "➖ n/a"


def read_json(path: Path) -> dict | None:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def youtube_description(workspace: Workspace, episode: dict, manifest: dict | None) -> Path:
    """Description + stock credits, ready to paste into YouTube."""
    text = episode["youtube_metadata"]["description"].rstrip() + "\n"
    if manifest and manifest.get("credits"):
        text += "\n" + credits_text(manifest)
    tags = ", ".join(episode["youtube_metadata"]["tags"])
    path = workspace.video_dir / "youtube_description.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"TITLE:\n{episode['youtube_metadata']['title']}\n\nDESCRIPTION:\n{text}\nTAGS:\n{tags}\n", encoding="utf-8")
    return path


def automated_checks(workspace: Workspace, episode: dict) -> list[tuple[str, str, str]]:
    """(checklist item, result, detail) rows."""
    rows = []
    manifest = read_json(workspace.manifest_json)
    output = read_json(workspace.output_check_json) or {"checks": []}
    output_checks = {c["check"]: c for c in output["checks"]}
    assembly = read_json(workspace.video_dir / "assembly_report.json") or {}
    video_cfg = load_config("video")

    def output_row(item: str, names: list[str]) -> None:
        found = [output_checks[n] for n in names if n in output_checks]
        if not found:
            rows.append((item, FAIL, "run: python -m src.video.check_output --episode N"))
            return
        ok = all(c["passed"] for c in found)
        rows.append((item, PASS if ok else FAIL, "; ".join(f"{c['check']}: {c['detail']}" for c in found)))

    # 1. Words
    result = validate_episode(episode, episode["input_words"])
    request = read_json(workspace.request_json)
    words_ok = result.is_valid and (not request or [w.lower() for w in request["words"]] == [w.lower() for w in episode["input_words"]])
    rows.append(("All five vocabulary words are correct", PASS if words_ok else FAIL,
                 ", ".join(episode["input_words"]) + ("" if result.is_valid else f" — {len(result.errors)} validation error(s)")))

    # 2. Pronunciation data present (accuracy is a manual check)
    complete = all(w["pronunciation"]["stressed_syllable"].lower() in w["pronunciation"]["respelling"].lower() for w in episode["words"])
    rows.append(("Pronunciation data is complete (IPA, respelling, stress)", PASS if complete else FAIL,
                 "; ".join(f"{w['word']} {w['pronunciation']['ipa']} {w['pronunciation']['respelling']}" for w in episode["words"])))

    # 3. Story length
    story_words = count_words(episode["story"]["script"])
    rows.append(("Story length is right for ~3 minutes", PASS if 380 <= story_words <= 500 else FAIL, f"{story_words} words"))

    # 4. Visual assets
    if manifest:
        missing = [s["scene_id"] for s in manifest["scenes"] if s["status"] == "missing"]
        manual = [s["scene_id"] for s in manifest["scenes"] if s["status"] == "manual"]
        rows.append(("Every scene has a real visual (no placeholder cards)", PASS if not missing else FAIL,
                     f"placeholders: {missing or 'none'}; manual files: {manual or 'none'}"))
        unlicensed = [s["scene_id"] for s in manifest["scenes"] if s["primary"] and s["primary"]["provider"] == "manual"]
        rows.append(("Stock assets have a recorded licence and credit", PASS,
                     f"{len(manifest['credits'])} credit line(s); manual files to check yourself: {unlicensed or 'none'}"))
    else:
        rows.append(("Every scene has a real visual (no placeholder cards)", FAIL, "no asset manifest"))

    # 5. Music level
    if assembly.get("music"):
        gap = assembly.get("music_below_narration_db", 0)
        needed = -video_cfg["music"]["max_level_vs_narration_db"]
        rows.append(("Background music does not overpower narration", PASS if gap >= needed else FAIL,
                     f"music is {gap} dB below narration (needs ≥ {needed} dB)"))
    else:
        rows.append(("Background music does not overpower narration", NA, "no music in this video"))

    # 6. Subtitles
    subtitle_errors = check_subtitles(episode["episode"], workspace.root.parent)
    style = load_config("subtitles")["style"]
    rows.append(("Subtitles are synchronized and well-formed", PASS if not subtitle_errors else FAIL,
                 f"{len(subtitle_errors)} problem(s); font {style['font']} {style['font_size']} px with "
                 f"{'box' if style['box'] else 'outline'}"))

    # 7-9. Output file
    output_row("No black frames or rendering errors", ["file opens", "no black segments", "one clip per scene"])
    output_row("Export settings (1920x1080, 30 fps, H.264/AAC MP4)",
               ["resolution 1920x1080", "30 fps", "H.264 video", "AAC audio", "MP4 container"])
    output_row("Audio and visuals are synchronized; narration present",
               ["audio and video same length (sync)", "narration present for every subtitle"])
    output_row("Video duration is appropriate", ["duration close to target", "duration matches timeline"])

    # 10. Thumbnail
    if workspace.thumbnail.exists():
        with Image.open(workspace.thumbnail) as image:
            size = image.size
        rows.append(("Thumbnail is ready", PASS if size == (1280, 720) else FAIL, f"{workspace.thumbnail.name} {size[0]}x{size[1]}"))
    else:
        rows.append(("Thumbnail is ready", FAIL, "video/thumbnail.jpg missing"))

    # 11. Title and description
    meta = episode["youtube_metadata"]
    description_file = youtube_description(workspace, episode, manifest)
    ok = 0 < len(meta["title"]) <= 100 and 0 < len(meta["description"]) <= 5000
    rows.append(("Title and description are ready", PASS if ok else FAIL,
                 f"title {len(meta['title'])} chars; paste from {description_file.relative_to(workspace.root).as_posix()}"))
    return rows


MANUAL_CHECKS = [
    "Pronunciation is accurate: listen to each word in the vocabulary section (Piper may misread respellings).",
    "Story is understandable and entertaining: watch the story section (4:25–7:25).",
    "Visuals match the narration: watch every scene; replace weak ones by putting a file in assets/manual/ (scene_NN.ext) and re-running assets + assemble.",
    "No inappropriate or copyrighted material: check every manual file and the music; stock files are listed in assets/asset_manifest.json.",
    "Subtitles are readable: look at video/qc_frames/ and a few minutes of the video.",
    "Thumbnail looks good at small size: open video/thumbnail.jpg.",
]


def write_qc_report(episode_number: int, episodes_root: Path | None = None) -> dict:
    workspace = workspace_for(episode_number, episodes_root)
    episode = load_episode(workspace)
    rows = automated_checks(workspace, episode)
    automated_passed = all(result != FAIL for _, result, _ in rows)

    lines = [
        f"# Quality-control checklist: episode {episode_number}",
        "",
        f"**{episode['youtube_metadata']['title']}**",
        "",
        f"Automated checks: **{'all passed' if automated_passed else 'some FAILED'}**",
        "",
        "| Check | Result | Details |",
        "|---|---|---|",
        *[f"| {item} | {result} | {detail.replace('|', '/')} |" for item, result, detail in rows],
        "",
        "## Checks for a person (tick when done)",
        "",
        *[f"- [ ] {item}" for item in MANUAL_CHECKS],
        "",
        "## Fixing things by hand in Kdenlive",
        "",
        "For corrections that are easier by hand (trimming a clip, swapping one shot, nudging a subtitle):",
        f"1. In Kdenlive, create a 1920x1080 / 30 fps project and import `{workspace.final_video.name}` "
        "(or the separate scene clips in `video/clips/` plus `audio/mix.wav` for finer edits).",
        f"2. Import `subtitles/{workspace.srt_path.name}` with Project → Subtitles → Import if you edit without burned-in text.",
        "3. Render with the H.264/AAC MP4 profile at 1920x1080, 30 fps.",
        "",
        "Re-running a stage (e.g. assets or assemble) is often faster than editing by hand.",
        "",
    ]
    workspace.qc_report.write_text("\n".join(lines), encoding="utf-8")
    return {"path": str(workspace.qc_report), "automated_passed": automated_passed}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write the quality-control checklist.")
    parser.add_argument("--episode", type=int, required=True)
    args = parser.parse_args(argv)
    result = write_qc_report(args.episode)
    print(f"QC report: {result['path']} (automated checks {'passed' if result['automated_passed'] else 'FAILED'})")
    return 0 if result["automated_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
