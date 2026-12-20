"""Repurpose the main lesson into vertical 1080x1920 Shorts (Phase 9).

Creates in output/episodes/episode_NNN/shorts/:
    word_1_exhausted.mp4 ... word_5_*.mp4    one per word, cut from the lesson + call to action
    day3_memory_challenge.json / .mp4         guess the word from its meaning
    day7_review.json / .mp4                   quick review of all five words
    shorts_report.json                        automated checks

The Day 3 / Day 7 JSON scripts can be edited by hand; run again to re-render.

CLI:
    python -m src.video.shorts --episode 1
"""

import argparse
import json
import logging
import re
import sys
import textwrap
from pathlib import Path

import numpy as np

from src.audio.voice import build_scene_audio, load_timeline, load_voice, silence, write_wav
from src.automation.workspace import Workspace, load_episode, save_json, workspace_for
from src.settings import PROJECT_ROOT, configure_logging, load_config
from src.video.assemble import drawtext, write_text_file
from src.video.ffmpeg import FFmpegError, ffprobe, first_stream, parse_frame_rate, run_ffmpeg

logger = logging.getLogger(__name__)


class ShortsError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Layout and subtitles
# ---------------------------------------------------------------------------


def text_box_fits(text: str, font_size: int, max_chars: int, top: float, cfg: dict) -> str | None:
    """Return a problem description if the centred text block leaves the safe area."""
    size, safe = cfg["size"], cfg["safe_area"]
    lines = textwrap.wrap(text, max_chars, break_long_words=False) or [""]
    width = max(len(line) for line in lines) * font_size * cfg["char_width_ratio"]
    height = len(lines) * font_size * 1.3
    centre = size["width"] / 2
    if top < safe["top"]:
        return f"'{text[:30]}' starts at y={top:.0f}, above the safe area ({safe['top']})"
    if top + height > size["height"] - safe["bottom"]:
        return f"'{text[:30]}' ends at y={top + height:.0f}, below the safe area"
    if centre - width / 2 < safe["left"] or centre + width / 2 > size["width"] - safe["right"]:
        return f"'{text[:30]}' is {width:.0f} px wide, wider than the safe area"
    return None


def ass_time(seconds: float) -> str:
    centis = int(round(max(seconds, 0) * 100))
    hours, centis = divmod(centis, 360000)
    minutes, centis = divmod(centis, 6000)
    secs, centis = divmod(centis, 100)
    return f"{hours}:{minutes:02d}:{secs:02d}.{centis:02d}"


def without_overlaps(cues: list[dict], gap: float = 0.05) -> list[dict]:
    """Sort cues and end each one before the next starts, so two lines never show at once."""
    ordered = sorted(cues, key=lambda cue: cue["start"])
    result = []
    for index, cue in enumerate(ordered):
        end = cue["end"]
        if index + 1 < len(ordered):
            end = min(end, ordered[index + 1]["start"] - gap)
        result.append({**cue, "end": max(end, cue["start"] + 0.1)})
    return result


def write_ass(path: Path, cues: list[dict], cfg: dict) -> list[str]:
    """Subtitles on an exact 1080x1920 canvas, inside the safe area. Returns layout problems."""
    sub, size, safe = cfg["subtitles"], cfg["size"], cfg["safe_area"]
    cues = without_overlaps(cues)
    problems = []
    events = []
    for cue in cues:
        lines = textwrap.wrap(cue["text"], sub["max_chars_per_line"], break_long_words=False)
        block_top = size["height"] - sub["margin_bottom"] - len(lines) * sub["font_size"] * 1.3
        problem = text_box_fits(" ".join(lines), sub["font_size"], sub["max_chars_per_line"], block_top, cfg)
        if problem:
            problems.append(f"subtitle {problem}")
        events.append(f"Dialogue: 0,{ass_time(cue['start'])},{ass_time(cue['end'])},Default,,0,0,0,,{'\\N'.join(lines)}")
    header = "\n".join([
        "[Script Info]", "ScriptType: v4.00+", f"PlayResX: {size['width']}", f"PlayResY: {size['height']}",
        "WrapStyle: 2", "ScaledBorderAndShadow: yes", "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, "
        "Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, "
        "MarginR, MarginV, Encoding",
        f"Style: Default,{sub['font']},{sub['font_size']},&H00FFFFFF,&H000000FF,{sub['box_colour']},{sub['box_colour']},"
        f"0,0,0,0,100,100,0,0,3,10,0,2,{safe['left']},{safe['right']},{sub['margin_bottom']},1",
        "", "[Events]", "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(header + "\n" + "\n".join(events) + "\n", encoding="utf-8")
    return problems


def vertical_background(cfg: dict, label_in: str, label_out: str) -> str:
    # Blur at quarter size, then scale up: same look, several times faster.
    size = cfg["size"]
    small_w, small_h = size["width"] // 4 // 2 * 2, size["height"] // 4 // 2 * 2
    blur = max(1, cfg["background_blur"] // 4)
    return (f"{label_in}scale={small_w}:{small_h}:force_original_aspect_ratio=increase,crop={small_w}:{small_h},"
            f"boxblur={blur},eq=brightness=-0.12,scale={size['width']}:{size['height']}{label_out}")


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


# ---------------------------------------------------------------------------
# Rendering pieces
# ---------------------------------------------------------------------------


def render_card(workspace: Workspace, cfg: dict, voice, audio_cfg: dict, line_cfg: dict, text: str, narration: str,
                background_clip: Path, out: Path, extra_seconds: float = 0.0) -> tuple[float, list[dict]]:
    """A text card with narration over a blurred, moving background. Returns (seconds, cues)."""
    sample_rate = int(voice.config.sample_rate)
    audio, cues = build_scene_audio(voice, {"narration": narration}, audio_cfg, line_cfg, sample_rate)
    seconds = max(cfg["cards"]["min_seconds"], len(audio) / sample_rate + 0.4 + extra_seconds)
    seconds = round(seconds * cfg["fps"]) / cfg["fps"]
    audio = np.concatenate([audio, silence(seconds - len(audio) / sample_rate, sample_rate)])
    wav = out.with_suffix(".wav")
    write_wav(wav, audio, sample_rate)

    card = cfg["cards"]
    text_file = write_text_file(out.with_suffix(".txt"), text, card["max_chars"])
    lines = text_file.read_text(encoding="utf-8").count("\n") + 1
    top = cfg["size"]["height"] * 0.42 - lines * card["font_size"] * 0.65
    vf = (
        vertical_background(cfg, "[0:v]", "[bg]") + ";"
        f"[bg]{drawtext(text_file.relative_to(workspace.root), cfg['font_file'], card['font_size'], f'{top:.0f}', 0.45)},"
        f"fps={cfg['fps']},scale=out_range=tv,format=yuv420p[v]"
    )
    run_ffmpeg(
        ["-stream_loop", "-1", "-i", background_clip.relative_to(workspace.root), "-i", wav.relative_to(workspace.root),
         "-filter_complex", vf, "-map", "[v]", "-map", "1:a", "-t", f"{seconds:.3f}",
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-c:a", "aac", "-b:a", "160k", "-ar", "48000",
         out.relative_to(workspace.root)],
        cwd=workspace.root, description=f"card {out.name}",
    )
    return seconds, cues


def concat_with_subtitles(workspace: Workspace, cfg: dict, parts: list[Path], ass_file: Path, out: Path) -> None:
    """Join rendered parts (video+audio), burn subtitles, normalise loudness."""
    inputs = []
    for part in parts:
        inputs += ["-i", part.relative_to(workspace.root)]
    streams = "".join(f"[{i}:v][{i}:a]" for i in range(len(parts)))
    ass = ass_file.relative_to(workspace.root).as_posix()
    graph = (f"{streams}concat=n={len(parts)}:v=1:a=1[v0][a0];"
             f"[v0]ass=filename='{ass}',scale=out_range=tv,format=yuv420p[v];[a0]loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000[a]")
    run_ffmpeg(
        [*inputs, "-filter_complex", graph, "-map", "[v]", "-map", "[a]", "-r", str(cfg["fps"]),
         "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-c:a", "aac", "-b:a", "192k",
         "-movflags", "+faststart", out.relative_to(workspace.root)],
        cwd=workspace.root, description=f"short {out.name}",
    )


# ---------------------------------------------------------------------------
# The three kinds of Shorts
# ---------------------------------------------------------------------------


def word_scenes(timeline: dict, episode: dict, word: str) -> list[dict]:
    sections = {s["scene_id"]: s for s in episode["scenes"]}
    return [t for t in timeline["scenes"]
            if sections[t["scene_id"]]["section"] == "vocabulary"
            and [w.lower() for w in sections[t["scene_id"]]["target_words"]] == [word.lower()]]


def make_word_short(workspace, cfg, voice, audio_cfg, line_cfg, episode, timeline, index, word_entry, problems) -> Path:
    word = word_entry["word"]
    scenes = word_scenes(timeline, episode, word)
    if not scenes:
        raise ShortsError(f"No vocabulary scenes found for '{word}'")
    tmp = workspace.shorts_dir / "tmp"
    tmp.mkdir(parents=True, exist_ok=True)
    start, end = scenes[0]["start"], scenes[-1]["start"] + scenes[-1]["length"]
    size = cfg["size"]

    # Title texts, checked against the safe area.
    title = write_text_file(tmp / f"word{index}_title.txt", word.upper(), cfg["title"]["max_chars"])
    respelling = write_text_file(tmp / f"word{index}_respelling.txt", word_entry["pronunciation"]["respelling"], cfg["subtitle_line"]["max_chars"])
    for text, part in ((word.upper(), cfg["title"]), (word_entry["pronunciation"]["respelling"], cfg["subtitle_line"])):
        problem = text_box_fits(text, part["font_size"], part["max_chars"], part["y"], cfg)
        if problem:
            problems.append(f"{word}: {problem}")

    # Main part: the word's scene clips (without their transition tails) in a vertical frame.
    inputs, chains = [], []
    for i, scene in enumerate(scenes):
        inputs += ["-i", (workspace.clips_dir / f"scene_{scene['scene_id']:02d}.mp4").relative_to(workspace.root)]
        chains.append(f"[{i}:v]trim=0:{scene['length']:.3f},setpts=PTS-STARTPTS[c{i}]")
    n = len(scenes)
    inputs += ["-i", workspace.narration_wav.relative_to(workspace.root)]
    graph = ";".join(chains) + ";" + "".join(f"[c{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=0,split=2[fgsrc][bgsrc];" + \
        vertical_background(cfg, "[bgsrc]", "[bg]") + ";" + \
        f"[fgsrc]scale={size['width']}:-2[fg];[bg][fg]overlay=0:{cfg['foreground_y']}," + \
        drawtext(title.relative_to(workspace.root), cfg["font_file"], cfg["title"]["font_size"], str(cfg["title"]["y"]), 0.45) + "," + \
        drawtext(respelling.relative_to(workspace.root), cfg["font_file"], cfg["subtitle_line"]["font_size"], str(cfg["subtitle_line"]["y"]), None) + \
        f",fps={cfg['fps']},scale=out_range=tv,format=yuv420p[v];[{n}:a]atrim={start:.3f}:{end:.3f},asetpts=PTS-STARTPTS[a]"
    main_part = tmp / f"word{index}_main.mp4"
    run_ffmpeg([*inputs, "-filter_complex", graph, "-map", "[v]", "-map", "[a]", "-t", f"{end - start:.3f}",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-c:a", "aac", "-ar", "48000",
                main_part.relative_to(workspace.root)], cwd=workspace.root, description=f"short main part {word}")

    # Call to action card.
    cta_cfg = cfg["cta"]
    cta = tmp / f"word{index}_cta.mp4"
    cta_seconds, cta_cues = render_card(
        workspace, cfg, voice, audio_cfg, line_cfg, cta_cfg["text"].format(episode=episode["episode"]),
        cta_cfg["narration"], workspace.clips_dir / f"scene_{scenes[-1]['scene_id']:02d}.mp4", cta,
    )

    # Subtitles: the lesson's lines for this word (shifted), then the CTA lines.
    main_length = end - start
    cues = [{"start": c["start"] - start, "end": min(c["end"] + 0.3, main_length), "text": c["text"]}
            for s in scenes for c in s["cues"]]
    cues += [{"start": main_length + c["start"], "end": main_length + c["end"] + 0.3, "text": c["text"]} for c in cta_cues]
    ass = tmp / f"word{index}.ass"
    problems += [f"{word}: {p}" for p in write_ass(ass, cues, cfg)]

    out = workspace.shorts_dir / f"word_{index}_{slug(word)}.mp4"
    concat_with_subtitles(workspace, cfg, [main_part, cta], ass, out)
    return out


def card_script_day3(episode: dict, cfg: dict) -> dict:
    cards = [{"text": "DAY 3 MEMORY CHALLENGE", "narration": "Day three challenge! Do you remember these words?"}]
    for entry in episode["words"]:
        cards.append({"text": f"Which word means: {entry['meaning']}", "narration": f"Which word means: {entry['meaning']}",
                      "extra_seconds": cfg["cards"]["think_seconds"]})
        cards.append({"text": entry["word"].upper(), "narration": f"{entry['word']}!"})
    cards.append({"text": "How many did you get? Comment below!", "narration": "How many did you get? Comment below!"})
    return {"title": f"Day 3 memory challenge: episode {episode['episode']}", "cards": cards}


def card_script_day7(episode: dict, cfg: dict) -> dict:
    cards = [{"text": "DAY 7 REVIEW: 5 WORDS", "narration": "Day seven review! Let's go over this week's five words."}]
    for entry in episode["words"]:
        example = entry["examples"][0]
        cards.append({"text": f"{entry['word'].upper()}: {entry['meaning']}",
                      "narration": f"{entry['word']}. {entry['meaning']} For example: {example}"})
    cards.append({"text": "Watch the full lesson!", "narration": "Want the whole story? Watch the full lesson on our channel!"})
    return {"title": f"Day 7 review: episode {episode['episode']}", "cards": cards}


def make_card_short(workspace, cfg, voice, audio_cfg, line_cfg, episode, timeline, name: str, script: dict, problems) -> Path:
    tmp = workspace.shorts_dir / "tmp"
    clips = sorted(workspace.clips_dir.glob("scene_*.mp4"))
    vocab = [t for t in timeline["scenes"] if t["section"] == "vocabulary"] or timeline["scenes"]
    parts, cues, position = [], [], 0.0
    for number, card in enumerate(script["cards"]):
        problem = text_box_fits(card["text"], cfg["cards"]["font_size"], cfg["cards"]["max_chars"],
                                cfg["size"]["height"] * 0.42 - 3 * cfg["cards"]["font_size"] * 0.65, cfg)
        if problem:
            problems.append(f"{name} card {number + 1}: {problem}")
        background = workspace.clips_dir / f"scene_{vocab[(number // 2) % len(vocab)]['scene_id']:02d}.mp4"
        if not background.exists():
            background = clips[0]
        part = tmp / f"{name}_{number:02d}.mp4"
        seconds, card_cues = render_card(workspace, cfg, voice, audio_cfg, line_cfg, card["text"], card["narration"],
                                         background, part, card.get("extra_seconds", 0.0))
        cues += [{"start": position + c["start"], "end": min(position + c["end"] + 0.3, position + seconds), "text": c["text"]}
                 for c in card_cues]
        parts.append(part)
        position += seconds
    ass = tmp / f"{name}.ass"
    problems += [f"{name}: {p}" for p in write_ass(ass, cues, cfg)]
    out = workspace.shorts_dir / f"{name}.mp4"
    concat_with_subtitles(workspace, cfg, parts, ass, out)
    return out


# ---------------------------------------------------------------------------
# Checks and entry point
# ---------------------------------------------------------------------------


def check_short(path: Path, cfg: dict) -> list[str]:
    errors = []
    try:
        probe = ffprobe(path)
    except FFmpegError as error:
        return [f"{path.name}: does not open ({error})"]
    video, audio = first_stream(probe, "video"), first_stream(probe, "audio")
    if not video or not audio:
        return [f"{path.name}: missing video or audio stream"]
    if (int(video["width"]), int(video["height"])) != (cfg["size"]["width"], cfg["size"]["height"]):
        errors.append(f"{path.name}: {video['width']}x{video['height']}, expected 1080x1920")
    if abs(parse_frame_rate(video["avg_frame_rate"]) - cfg["fps"]) > 0.01:
        errors.append(f"{path.name}: frame rate {video['avg_frame_rate']}")
    duration = float(probe["format"]["duration"])
    if duration > cfg["max_seconds"]:
        errors.append(f"{path.name}: {duration:.1f} s is longer than {cfg['max_seconds']} s")
    if abs(float(video.get("duration", duration)) - float(audio.get("duration", duration))) > 0.15:
        errors.append(f"{path.name}: audio and video lengths differ (sync)")
    return errors


def make_all_shorts(episode_number: int, episodes_root: Path | None = None, voice=None) -> dict:
    cfg = load_config("shorts")
    audio_cfg = load_config("audio")
    line_cfg = {**load_config("subtitles")["lines"], "max_chars_per_line": cfg["subtitles"]["max_chars_per_line"], "max_lines": 3}
    workspace = workspace_for(episode_number, episodes_root)
    episode = load_episode(workspace)
    timeline = load_timeline(workspace)
    if not list(workspace.clips_dir.glob("scene_*.mp4")):
        raise ShortsError("No scene clips found; assemble the main video first.")
    voice = voice or load_voice(PROJECT_ROOT / audio_cfg["voice"]["model"])
    workspace.shorts_dir.mkdir(parents=True, exist_ok=True)

    problems: list[str] = []
    files = []
    for index, entry in enumerate(episode["words"], start=1):
        files.append(make_word_short(workspace, cfg, voice, audio_cfg, line_cfg, episode, timeline, index, entry, problems))
        logger.info("Short %d/7: %s", index, files[-1].name)

    for name, builder in (("day3_memory_challenge", card_script_day3), ("day7_review", card_script_day7)):
        script_path = workspace.shorts_dir / f"{name}.json"
        if not script_path.exists():  # keep hand edits
            save_json(script_path, builder(episode, cfg))
        script = json.loads(script_path.read_text(encoding="utf-8"))
        files.append(make_card_short(workspace, cfg, voice, audio_cfg, line_cfg, episode, timeline, name, script, problems))
        logger.info("Short: %s", files[-1].name)

    errors = problems + [e for f in files for e in check_short(f, cfg)]
    # Educational purpose: each word short names its word; review shorts cover all five words.
    for index, entry in enumerate(episode["words"], start=1):
        if slug(entry["word"]) not in files[index - 1].name:
            errors.append(f"short {index} is not named after '{entry['word']}'")
    for name in ("day3_memory_challenge", "day7_review"):
        text = json.dumps(json.loads((workspace.shorts_dir / f"{name}.json").read_text(encoding="utf-8"))).lower()
        missing = [w for w in episode["input_words"] if w.lower() not in text]
        if missing:
            errors.append(f"{name} does not cover: {missing}")

    report = {"passed": not errors, "errors": errors, "files": [f.relative_to(workspace.root).as_posix() for f in files]}
    save_json(workspace.shorts_dir / "shorts_report.json", report)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create vertical Shorts from the main lesson.")
    parser.add_argument("--episode", type=int, required=True)
    args = parser.parse_args(argv)
    configure_logging("shorts")
    try:
        report = make_all_shorts(args.episode)
    except (ShortsError, FFmpegError, FileNotFoundError) as error:
        logger.error("%s", error)
        return 1
    for error in report["errors"]:
        logger.error("Shorts check: %s", error)
    print(f"Shorts {'OK' if report['passed'] else 'FAILED'}: {len(report['files'])} files in {workspace_for(args.episode).shorts_dir}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
