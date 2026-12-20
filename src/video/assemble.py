"""Assemble the final 1920x1080 video with FFmpeg (Phase 6).

Steps (all files inside output/episodes/episode_NNN/):
1. One silent clip per scene in video/clips/: stock video (scaled, cropped, looped),
   a still image with a slow zoom/pan, or a coloured placeholder card.
   Each clip is longer than its scene by the transition time, so crossfades
   start exactly on the scene boundaries from audio/timeline.json.
2. Audio mix: narration + background music (ducked) + sound effects,
   loudness-normalised to -14 LUFS -> audio/mix.wav.
3. Final encode: crossfades between clips, burned-in subtitles, mix ->
   video/episode_NNN.mp4 (H.264 + AAC, 30 fps, +faststart).
4. Thumbnail -> video/thumbnail.jpg.

CLI:
    python -m src.video.assemble --episode 1 [--music path/to/music.mp3]
"""

import argparse
import json
import logging
import sys
import textwrap
from pathlib import Path

from src.audio.voice import load_timeline
from src.automation.workspace import Workspace, load_episode, save_json, workspace_for
from src.settings import PROJECT_ROOT, configure_logging, load_config
from src.video.ffmpeg import FFmpegError, media_duration, run_ffmpeg, volume_stats

logger = logging.getLogger(__name__)

AUDIO_EXTENSIONS = (".mp3", ".wav", ".m4a", ".ogg", ".flac", ".aac")
SRT_PLAY_RES_Y = 288  # libass renders SRT on a 288-pixel-high canvas, then scales


class AssemblyError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Filter helpers
# ---------------------------------------------------------------------------


def filter_path(path: Path | str) -> str:
    """A path usable inside an FFmpeg filter argument (C: must become C\\:)."""
    return "'" + str(path).replace("\\", "/").replace(":", "\\:").replace("'", "\\'") + "'"


def write_text_file(path: Path, text: str, width: int) -> Path:
    """drawtext reads text from a file, which avoids all escaping problems."""
    path.parent.mkdir(parents=True, exist_ok=True)
    wrapped = "\n".join(textwrap.wrap(text, width=width, break_long_words=False)) or " "
    # newline="\n": on Windows "\r\n" would make drawtext draw an extra blank line.
    path.write_text(wrapped, encoding="utf-8", newline="\n")
    return path


def drawtext(text_file: Path, font_file: str, size: int, y: str, box_opacity: float | None) -> str:
    box = f":box=1:boxcolor=black@{box_opacity}:boxborderw=24" if box_opacity else ""
    return (
        f"drawtext=fontfile={filter_path(font_file)}:textfile={filter_path(text_file)}:"
        f"fontsize={size}:fontcolor=white:line_spacing=12:text_align=C:x=(w-text_w)/2:y={y}"
        f":borderw=3:bordercolor=black@0.6{box}"
    )


def ken_burns(mode: str, frames: int, zoom: float, width: int, height: int, fps: int) -> str:
    """zoompan expression for a slow zoom or pan over `frames` output frames."""
    progress = f"(on/{max(frames - 1, 1)})"
    centre_x, centre_y = "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"
    z, x, y = {
        "zoom_in": (f"1+{zoom}*{progress}", centre_x, centre_y),
        "zoom_out": (f"1+{zoom}*(1-{progress})", centre_x, centre_y),
        "pan_right": (f"1+{zoom}", f"(iw-iw/zoom)*{progress}", centre_y),
        "pan_left": (f"1+{zoom}", f"(iw-iw/zoom)*(1-{progress})", centre_y),
    }[mode]
    # Upscale first so the zoom is smooth instead of jumping by whole pixels.
    return (
        f"scale={width * 2}:{height * 2}:force_original_aspect_ratio=increase,crop={width * 2}:{height * 2},"
        f"zoompan=z='{z}':x='{x}':y='{y}':d=1:s={width}x{height}:fps={fps}"
    )


# ---------------------------------------------------------------------------
# 1. Scene clips
# ---------------------------------------------------------------------------


def scene_clip_args(scene: dict, timeline_scene: dict, asset: dict | None, clip_seconds: float,
                    workspace: Workspace, config: dict, index: int) -> list[str]:
    """ffmpeg arguments (inputs + filters) for one scene clip, relative to the workspace."""
    out = config["output"]
    width, height, fps = out["width"], out["height"], out["fps"]
    text_cfg, placeholder = config["on_screen_text"], config["placeholder"]
    text_dir = workspace.clips_dir / "text"
    filters: list[str] = []

    if asset and asset["media_type"] == "video":
        inputs = ["-stream_loop", "-1", "-i", str(workspace.root / asset["file"])]
        filters.append(f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},fps={fps}")
    elif asset:
        inputs = ["-loop", "1", "-framerate", str(fps), "-i", str(workspace.root / asset["file"])]
        modes = config["ken_burns"]["modes"]
        frames = round(clip_seconds * fps)
        filters.append(ken_burns(modes[index % len(modes)], frames, config["ken_burns"]["zoom"], width, height, fps))
    else:
        colour = placeholder["colors"].get(scene["section"], "0x1E3A5F")
        inputs = ["-f", "lavfi", "-i", f"color=c={colour}:s={width}x{height}:r={fps}"]
        card = write_text_file(text_dir / f"card_{scene['scene_id']:02d}.txt",
                               scene["on_screen_text"], placeholder["max_chars_per_line"])
        filters.append(drawtext(card.relative_to(workspace.root), text_cfg["font_file"],
                                placeholder["font_size"], "(h-text_h)/2", None))

    if asset and scene["section"] in text_cfg["sections"]:
        caption = write_text_file(text_dir / f"caption_{scene['scene_id']:02d}.txt",
                                  scene["on_screen_text"], text_cfg["max_chars_per_line"])
        filters.append(drawtext(caption.relative_to(workspace.root), text_cfg["font_file"],
                                text_cfg["font_size"], str(text_cfg["top_margin"]), text_cfg["box_opacity"]))

    # TV colour range: JPEG inputs are full range, which some players show with crushed blacks.
    filters.append(f"scale=out_range=tv,setsar=1,format={out['pixel_format']}")
    return [*inputs, "-t", f"{clip_seconds:.3f}", "-vf", ",".join(filters)]


def render_clips(workspace: Workspace, episode: dict, timeline: dict, manifest: dict | None, config: dict) -> list[Path]:
    assets = {s["scene_id"]: s.get("primary") for s in (manifest or {}).get("scenes", [])}
    transition = config["transitions"]["seconds"]
    scenes = {s["scene_id"]: s for s in episode["scenes"]}
    workspace.clips_dir.mkdir(parents=True, exist_ok=True)
    clips = []
    for index, tl_scene in enumerate(timeline["scenes"]):
        last = index == len(timeline["scenes"]) - 1
        clip_seconds = tl_scene["length"] + (0 if last else transition)
        clip = workspace.clips_dir / f"scene_{tl_scene['scene_id']:02d}.mp4"
        args = scene_clip_args(scenes[tl_scene["scene_id"]], tl_scene, assets.get(tl_scene["scene_id"]),
                               clip_seconds, workspace, config, index)
        run_ffmpeg(
            [*args, "-an", "-r", str(config["output"]["fps"]), "-c:v", "libx264",
             "-preset", config["clips"]["preset"], "-crf", str(config["clips"]["crf"]), str(clip)],
            cwd=workspace.root, description=f"clip for scene {tl_scene['scene_id']}",
        )
        kind = assets.get(tl_scene["scene_id"])["media_type"] if assets.get(tl_scene["scene_id"]) else "placeholder"
        logger.info("Clip %d/%d: scene %d (%s, %.1f s)", index + 1, len(timeline["scenes"]), tl_scene["scene_id"], kind, clip_seconds)
        clips.append(clip)
    return clips


# ---------------------------------------------------------------------------
# 2. Audio mix
# ---------------------------------------------------------------------------


def find_audio_file(directory: Path, stem: str | None = None) -> Path | None:
    if not directory.exists():
        return None
    files = sorted(p for p in directory.iterdir() if p.suffix.lower() in AUDIO_EXTENSIONS)
    if stem:
        files = [p for p in files if p.stem.lower() == stem.lower()]
    return files[0] if files else None


def sound_effect_events(timeline: dict, episode: dict, config: dict) -> list[tuple[float, str]]:
    """(time, effect name) for section changes and new vocabulary words."""
    names = config["sound_effects"]["events"]
    scenes = {s["scene_id"]: s for s in episode["scenes"]}
    events, previous_section, previous_word = [], None, None
    for tl_scene in timeline["scenes"]:
        scene = scenes[tl_scene["scene_id"]]
        words = scene["target_words"]
        if previous_section is not None and scene["section"] != previous_section and names.get("section_change"):
            events.append((tl_scene["start"], names["section_change"]))
        elif scene["section"] == "vocabulary" and len(words) == 1 and words[0] != previous_word and names.get("new_word"):
            events.append((tl_scene["start"] + 0.2, names["new_word"]))
        previous_section = scene["section"]
        previous_word = words[0] if scene["section"] == "vocabulary" and words else previous_word
    return events


def mix_audio(workspace: Workspace, episode: dict, timeline: dict, config: dict,
              music_file: Path | None, sfx_dir: Path | None = None) -> dict:
    """Narration + music + effects -> audio/mix.wav. Returns a small report."""
    out, loud = config["output"], config["loudness"]
    total = timeline["total_seconds"]
    rate = out["audio_sample_rate"]
    fmt = f"aformat=sample_rates={rate}:channel_layouts=stereo"
    inputs = ["-i", str(workspace.narration_wav)]
    filters = [f"[0:a]{fmt},asplit=2[narr][key]"]
    mix_inputs = ["[narr]"]
    report: dict = {"music": None, "sound_effects": []}

    music_cfg = config["music"]
    music = music_file or find_audio_file(PROJECT_ROOT / music_cfg["directory"])
    if music:
        inputs += ["-stream_loop", "-1", "-i", str(music)]
        fade_start = max(0.0, total - music_cfg["fade_out_seconds"])
        chain = (f"[1:a]{fmt},atrim=0:{total:.3f},volume={music_cfg['volume_db']}dB,"
                 f"afade=t=out:st={fade_start:.3f}:d={music_cfg['fade_out_seconds']}")
        if music_cfg["ducking"]:
            filters.append(f"{chain}[music_raw]")
            filters.append("[music_raw][key]sidechaincompress=threshold=0.02:ratio=6:attack=20:release=500,asplit=2[music][music_stem]")
        else:
            filters.append(f"{chain},asplit=2[music][music_stem]")
            filters.append("[key]anullsink")
        mix_inputs.append("[music]")
        report["music"] = str(music)
    else:
        logger.warning("No background music found in %s; continuing without music.", music_cfg["directory"])
        filters.append("[key]anullsink")

    sfx_cfg = config["sound_effects"]
    sfx_dir = sfx_dir or PROJECT_ROOT / sfx_cfg["directory"]
    missing_effects = set()
    for time_s, name in sound_effect_events(timeline, episode, config):
        effect = find_audio_file(sfx_dir, name)
        if not effect:
            missing_effects.add(name)
            continue
        input_number = inputs.count("-i")  # index of the input added next
        inputs += ["-i", str(effect)]
        delay = int(time_s * 1000)
        filters.append(f"[{input_number}:a]{fmt},volume={sfx_cfg['volume_db']}dB,adelay={delay}|{delay}[sfx{input_number}]")
        mix_inputs.append(f"[sfx{input_number}]")
        report["sound_effects"].append({"time": round(time_s, 2), "effect": effect.name})
    if missing_effects:
        logger.warning("Sound effects not found in %s: %s (skipped)", sfx_cfg["directory"], sorted(missing_effects))

    filters.append(
        f"{''.join(mix_inputs)}amix=inputs={len(mix_inputs)}:duration=first:normalize=0,"
        f"loudnorm=I={loud['integrated_lufs']}:TP={loud['true_peak_db']}:LRA={loud['range_lu']},"
        f"aresample={rate},atrim=0:{total:.3f}[mix]"
    )
    mix_path = workspace.audio_dir / "mix.wav"
    args = [*inputs, "-filter_complex", ";".join(filters), "-map", "[mix]", "-c:a", "pcm_s16le", str(mix_path)]
    if music:
        stem = workspace.audio_dir / "music_stem.wav"
        args += ["-map", "[music_stem]", "-c:a", "pcm_s16le", str(stem)]
    run_ffmpeg(args, description="audio mix")

    if music:
        narration_mean, _ = volume_stats(workspace.narration_wav)
        music_mean, _ = volume_stats(workspace.audio_dir / "music_stem.wav")
        report["narration_mean_db"], report["music_mean_db"] = narration_mean, music_mean
        report["music_below_narration_db"] = round(narration_mean - music_mean, 1)
    report["mix_file"] = "audio/mix.wav"
    return report


# ---------------------------------------------------------------------------
# 3. Final encode
# ---------------------------------------------------------------------------


def subtitle_style(config: dict) -> str:
    """libass force_style; pixel sizes from config are converted to SRT canvas units."""
    style = load_config("subtitles")["style"]
    scale = SRT_PLAY_RES_Y / config["output"]["height"]
    parts = [
        f"FontName={style['font']}",
        f"FontSize={style['font_size'] * scale:.1f}",
        f"PrimaryColour={style['primary_colour']}",
        f"MarginV={round(style['margin_bottom'] * scale)}",
        f"Shadow={style['shadow']}",
        "Alignment=2",
    ]
    if style["box"]:
        parts += ["BorderStyle=3", f"OutlineColour={style['box_colour']}", f"Outline={style['outline'] * scale:.1f}"]
    else:
        parts += ["BorderStyle=1", f"OutlineColour={style['outline_colour']}", f"Outline={style['outline'] * scale:.1f}"]
    return ",".join(parts)


def final_encode(workspace: Workspace, episode: dict, timeline: dict, clips: list[Path], config: dict) -> Path:
    out, transitions = config["output"], config["transitions"]
    sections = {s["scene_id"]: s["section"] for s in episode["scenes"]}
    inputs = []
    for clip in clips:
        inputs += ["-i", str(clip.relative_to(workspace.root))]
    inputs += ["-i", "audio/mix.wav"]

    filters = [f"[{i}:v]settb=AVTB,setpts=PTS-STARTPTS[v{i}]" for i in range(len(clips))]
    previous = "[v0]"
    for i in range(1, len(clips)):
        tl_scene = timeline["scenes"][i]
        changed = sections[tl_scene["scene_id"]] != sections[timeline["scenes"][i - 1]["scene_id"]]
        kind = transitions["section_change"] if changed else transitions["default"]
        label = f"[x{i}]"
        filters.append(f"{previous}[v{i}]xfade=transition={kind}:duration={transitions['seconds']}:offset={tl_scene['start']:.3f}{label}")
        previous = label
    srt = workspace.srt_path.relative_to(workspace.root).as_posix()
    filters.append(f"{previous}subtitles=filename='{srt}':force_style='{subtitle_style(config)}',scale=out_range=tv,format={out['pixel_format']}[vout]")

    run_ffmpeg(
        [*inputs, "-filter_complex", ";".join(filters), "-map", "[vout]", "-map", f"{len(clips)}:a",
         "-c:v", out["video_codec"], "-preset", out["preset"], "-crf", str(out["crf"]), "-r", str(out["fps"]),
         "-pix_fmt", out["pixel_format"], "-color_range", "tv", "-c:a", out["audio_codec"], "-b:a", out["audio_bitrate"],
         "-ar", str(out["audio_sample_rate"]), "-t", f"{timeline['total_seconds']:.3f}",
         "-movflags", "+faststart", str(workspace.final_video.relative_to(workspace.root))],
        cwd=workspace.root, description="final encode",
    )
    return workspace.final_video


def make_thumbnail(workspace: Workspace, episode: dict, timeline: dict, config: dict) -> Path:
    cfg = config["thumbnail"]
    scene = next((s for s in timeline["scenes"] if s["scene_id"] == cfg["scene_id"]), timeline["scenes"][0])
    clip = workspace.clips_dir / f"scene_{scene['scene_id']:02d}.mp4"
    title = write_text_file(workspace.clips_dir / "text" / "thumbnail_title.txt", f"DAY {episode['episode']}: 5 WORDS", 30)
    words = write_text_file(workspace.clips_dir / "text" / "thumbnail_words.txt", " · ".join(episode["input_words"]).upper(), 40)
    vf = (
        f"scale={cfg['width']}:{cfg['height']},"
        f"drawbox=y=ih*0.55:w=iw:h=ih*0.45:color=black@0.55:t=fill,"
        f"{drawtext(title.relative_to(workspace.root), cfg['font_file'], 96, 'h*0.60', None)},"
        f"{drawtext(words.relative_to(workspace.root), cfg['font_file'], 44, 'h*0.82', None)}"
    )
    run_ffmpeg(["-ss", f"{scene['length'] / 2:.2f}", "-i", str(clip.relative_to(workspace.root)),
                "-frames:v", "1", "-vf", vf, "-q:v", "2", str(workspace.thumbnail.relative_to(workspace.root))],
               cwd=workspace.root, description="thumbnail")
    return workspace.thumbnail


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def assemble_video(episode_number: int, episodes_root: Path | None = None, music_file: Path | None = None,
                   sfx_dir: Path | None = None) -> Path:
    config = load_config("video")
    workspace = workspace_for(episode_number, episodes_root)
    episode = load_episode(workspace)
    timeline = load_timeline(workspace)
    if not workspace.srt_path.exists():
        raise AssemblyError(f"No subtitles at {workspace.srt_path}; run: python -m src.subtitles.srt --episode {episode_number}")
    manifest = None
    if workspace.manifest_json.exists():
        manifest = json.loads(workspace.manifest_json.read_text(encoding="utf-8"))
    else:
        logger.warning("No asset manifest; every scene uses a placeholder card.")

    workspace.video_dir.mkdir(parents=True, exist_ok=True)
    clips = render_clips(workspace, episode, timeline, manifest, config)
    logger.info("Mixing audio...")
    report = mix_audio(workspace, episode, timeline, config, music_file, sfx_dir)
    logger.info("Encoding the final video (this takes a few minutes)...")
    final = final_encode(workspace, episode, timeline, clips, config)
    make_thumbnail(workspace, episode, timeline, config)
    report["duration_seconds"] = round(media_duration(final), 3)
    save_json(workspace.video_dir / "assembly_report.json", report)
    logger.info("Final video: %s (%.1f s)", final, report["duration_seconds"])
    return final


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Assemble the final video with FFmpeg.")
    parser.add_argument("--episode", type=int, required=True)
    parser.add_argument("--music", type=Path, help="Background music file (default: first file in assets/music/)")
    parser.add_argument("--sfx-dir", type=Path, help="Sound-effects folder (default: assets/sound-effects/)")
    args = parser.parse_args(argv)
    configure_logging("video")
    try:
        final = assemble_video(args.episode, music_file=args.music, sfx_dir=args.sfx_dir)
    except (AssemblyError, FFmpegError, FileNotFoundError, ValueError) as error:
        logger.error("%s", error)
        return 1
    print(f"Video: {final}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
