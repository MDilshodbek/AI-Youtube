"""Create and check SRT subtitles from the narration timeline (Phase 5).

Cue times come from the real synthesized audio (audio/timeline.json). The
checker re-reads the SRT file and compares it with the narration text and with
the speech actually present in audio/narration.wav (ffmpeg silencedetect).

CLI:
    python -m src.subtitles.srt --episode 1            # write + check
    python -m src.subtitles.srt --episode 1 --check    # check an existing SRT only
"""

import argparse
import logging
import re
import sys
import textwrap
from dataclasses import dataclass
from pathlib import Path

from src.audio.voice import load_timeline
from src.automation.workspace import load_episode, workspace_for
from src.settings import configure_logging, load_config
from src.video.ffmpeg import detect_silences, media_duration

logger = logging.getLogger(__name__)

TIME_PATTERN = re.compile(r"^(\d{2}):(\d{2}):(\d{2}),(\d{3})$")


@dataclass
class Cue:
    index: int
    start: float
    end: float
    text: str  # may contain line breaks


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------


def format_time(seconds: float) -> str:
    if seconds < 0:
        raise ValueError(f"negative timestamp {seconds}")
    millis = int(round(seconds * 1000))
    hours, millis = divmod(millis, 3_600_000)
    minutes, millis = divmod(millis, 60_000)
    secs, millis = divmod(millis, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def parse_time(value: str) -> float:
    match = TIME_PATTERN.match(value.strip())
    if not match:
        raise ValueError(f"invalid SRT timestamp '{value}'")
    hours, minutes, secs, millis = map(int, match.groups())
    if minutes > 59 or secs > 59:
        raise ValueError(f"invalid SRT timestamp '{value}'")
    return hours * 3600 + minutes * 60 + secs + millis / 1000


def wrap_lines(text: str, max_chars: int, max_lines: int) -> str:
    """Wrap into at most max_lines lines, balancing line lengths."""
    if len(text) <= max_chars:
        return text
    # Balanced two-line split: try widths from half the text up to max_chars.
    for width in range(math_ceil_half(len(text)), max_chars + 1):
        lines = textwrap.wrap(text, width=width, break_long_words=False)
        if len(lines) <= max_lines:
            return "\n".join(lines)
    return "\n".join(textwrap.wrap(text, width=max_chars, break_long_words=True))


def math_ceil_half(n: int) -> int:
    return (n + 1) // 2


def build_cues(timeline: dict, config: dict) -> list[Cue]:
    """Cues from timeline lines, held on screen a little longer without overlapping."""
    timing, lines = config["timing"], config["lines"]
    raw = [cue for scene in timeline["scenes"] for cue in scene["cues"]]
    cues = []
    for i, cue in enumerate(raw):
        start, end = cue["start"], cue["end"]
        next_start = raw[i + 1]["start"] if i + 1 < len(raw) else timeline["total_seconds"]
        end = max(end + timing["linger_seconds"], start + timing["min_cue_seconds"])
        end = min(end, next_start - timing["min_gap_seconds"])
        end = max(end, cue["end"])  # never shorter than the speech itself
        cues.append(Cue(i + 1, round(start, 3), round(end, 3), wrap_lines(cue["text"], lines["max_chars_per_line"], lines["max_lines"])))
    return cues


def to_srt(cues: list[Cue]) -> str:
    blocks = [f"{c.index}\n{format_time(c.start)} --> {format_time(c.end)}\n{c.text}\n" for c in cues]
    return "\n".join(blocks)


def parse_srt(text: str) -> list[Cue]:
    """Parse SRT text strictly; raises ValueError on malformed blocks."""
    cues = []
    blocks = [b for b in re.split(r"\n\s*\n", text.replace("\r\n", "\n").strip()) if b.strip()]
    for number, block in enumerate(blocks, start=1):
        lines = block.split("\n")
        if len(lines) < 3:
            raise ValueError(f"block {number}: needs an index, a time line and text")
        if not lines[0].strip().isdigit():
            raise ValueError(f"block {number}: index '{lines[0]}' is not a number")
        start_text, arrow, end_text = lines[1].partition(" --> ")
        if not arrow:
            raise ValueError(f"block {number}: time line must look like '00:00:01,000 --> 00:00:02,500'")
        cues.append(Cue(int(lines[0]), parse_time(start_text), parse_time(end_text), "\n".join(lines[2:])))
    return cues


def write_srt(path: Path, cues: list[Cue]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # UTF-8 with BOM opens correctly in Windows players and editors.
    path.write_text(to_srt(cues), encoding="utf-8-sig")


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------


def normalize(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9']+", text.lower().replace("’", "'")))


def check_cue_structure(cues: list[Cue], config: dict, total_seconds: float) -> list[str]:
    errors = []
    lines = config["lines"]
    for i, cue in enumerate(cues):
        if cue.index != i + 1:
            errors.append(f"cue {i + 1}: index is {cue.index}")
        if cue.start < 0 or cue.end < 0:
            errors.append(f"cue {cue.index}: negative timestamp")
        if cue.end <= cue.start:
            errors.append(f"cue {cue.index}: end {format_time(cue.end)} is not after start {format_time(cue.start)}")
        if cue.end > total_seconds + 0.01:
            errors.append(f"cue {cue.index}: ends after the narration ({cue.end:.2f} > {total_seconds:.2f} s)")
        if i and cue.start < cues[i - 1].end:
            errors.append(f"cue {cue.index}: overlaps the previous cue")
        text_lines = cue.text.split("\n")
        if len(text_lines) > lines["max_lines"] or any(len(line) > lines["max_chars_per_line"] for line in text_lines):
            errors.append(f"cue {cue.index}: more than {lines['max_lines']} lines of {lines['max_chars_per_line']} characters")
        if not cue.text.strip():
            errors.append(f"cue {cue.index}: empty text")
    return errors


def check_text_matches(cues: list[Cue], episode: dict) -> list[str]:
    expected = normalize(" ".join(scene["narration"] for scene in episode["scenes"]))
    actual = normalize(" ".join(cue.text for cue in cues))
    if expected == actual:
        return []
    expected_words, actual_words = expected.split(), actual.split()
    position = next((i for i, (a, b) in enumerate(zip(expected_words, actual_words)) if a != b), min(len(expected_words), len(actual_words)))
    context = " ".join(expected_words[max(0, position - 3): position + 4])
    return [f"subtitle text differs from the narration near word {position + 1}: '...{context}...'"]


def check_against_audio(cues: list[Cue], narration_wav: Path, config: dict) -> list[str]:
    """Every cue must contain speech, and no speech may go without a cue."""
    checks = config["checks"]
    total = media_duration(narration_wav)
    silences = detect_silences(narration_wav, checks["silence_noise_db"], checks["min_silence_seconds"])

    def silent_overlap(start: float, end: float) -> float:
        return sum(max(0.0, min(end, s_end) - max(start, s_start)) for s_start, s_end in silences)

    errors = []
    for cue in cues:
        speech_share = 1 - silent_overlap(cue.start, cue.end) / (cue.end - cue.start)
        if speech_share < checks["min_speech_overlap"]:
            errors.append(f"cue {cue.index} ({format_time(cue.start)}): only {speech_share:.0%} of it has speech")

    # Speech stretches = gaps between silences; each must be covered by cues.
    edges = [0.0] + [t for pair in silences for t in pair] + [total]
    speech = [(edges[i], edges[i + 1]) for i in range(0, len(edges) - 1, 2) if edges[i + 1] - edges[i] > 0.05]
    for start, end in speech:
        covered = sum(max(0.0, min(end, c.end) - max(start, c.start)) for c in cues)
        if (end - start) - covered > checks["max_unsubtitled_speech_seconds"]:
            errors.append(f"speech at {format_time(start)}-{format_time(end)} has no subtitle")
    return errors


def check_subtitles(episode_number: int, episodes_root: Path | None = None) -> list[str]:
    """All checks on the written SRT file. Returns a list of errors (empty = OK)."""
    config = load_config("subtitles")
    workspace = workspace_for(episode_number, episodes_root)
    if not workspace.srt_path.exists():
        return [f"{workspace.srt_path} does not exist"]
    try:
        cues = parse_srt(workspace.srt_path.read_text(encoding="utf-8-sig"))
    except ValueError as error:
        return [f"SRT does not parse: {error}"]
    if not cues:
        return ["SRT file has no cues"]
    timeline = load_timeline(workspace)
    return (
        check_cue_structure(cues, config, timeline["total_seconds"])
        + check_text_matches(cues, load_episode(workspace))
        + check_against_audio(cues, workspace.narration_wav, config)
    )


def generate_subtitles(episode_number: int, episodes_root: Path | None = None) -> Path:
    workspace = workspace_for(episode_number, episodes_root)
    cues = build_cues(load_timeline(workspace), load_config("subtitles"))
    write_srt(workspace.srt_path, cues)
    logger.info("Wrote %d cues to %s", len(cues), workspace.srt_path)
    return workspace.srt_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create and check SRT subtitles.")
    parser.add_argument("--episode", type=int, required=True)
    parser.add_argument("--check", action="store_true", help="Only check the existing SRT")
    args = parser.parse_args(argv)
    configure_logging("subtitles")
    try:
        if not args.check:
            generate_subtitles(args.episode)
        errors = check_subtitles(args.episode)
    except (FileNotFoundError, ValueError) as error:
        logger.error("%s", error)
        return 1
    for error in errors:
        logger.error("Subtitle check: %s", error)
    print(f"Subtitles {'OK' if not errors else 'FAILED'}: {workspace_for(args.episode).srt_path}")
    return 0 if not errors else 1


if __name__ == "__main__":
    sys.exit(main())
