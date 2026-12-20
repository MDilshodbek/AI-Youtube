"""Generate narration with Piper TTS (Phase 4).

Each scene's narration is split into subtitle-sized lines and each line is
synthesized separately. The exact length of every line's audio is therefore
known, and the subtitles (Phase 5) use these real timings.

Outputs in output/episodes/episode_NNN/audio/:
    scene_01.wav ...      one file per scene (lead-in + speech + tail)
    narration.wav         the whole episode's narration, scene lengths included
    timeline.json         scene start/length and every line's start/end time

CLI:
    python -m src.audio.voice --episode 1
"""

import argparse
import logging
import math
import re
import sys
import wave
from pathlib import Path

import numpy as np

from src.automation.workspace import Workspace, load_episode, relative_to_workspace, save_json, workspace_for
from src.settings import PROJECT_ROOT, configure_logging, load_config
from src.video.ffmpeg import media_duration

logger = logging.getLogger(__name__)

FPS = 30  # scene lengths are rounded up to whole video frames
SENTENCE_END = re.compile(r"(?<=[.!?…])[\"”’)]*\s+")
RESPELLING = re.compile(r"\b[A-Za-z]+(?:-[A-Za-z]+)+\b")


class VoiceError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Text
# ---------------------------------------------------------------------------


def split_into_lines(text: str, max_chars: int, max_lines: int) -> list[str]:
    """Split narration into subtitle cues of at most max_lines x max_chars.

    Sentences are kept whole when they fit; long sentences are split at commas,
    then between words.
    """
    limit = max_chars * max_lines
    cues: list[str] = []
    for sentence in filter(None, (s.strip() for s in SENTENCE_END.split(" ".join(text.split())))):
        if len(sentence) <= limit:
            cues.append(sentence)
            continue
        # Try commas first, then words, packing pieces up to the limit.
        pieces = re.split(r"(?<=[,;:])\s+", sentence)
        if any(len(p) > limit for p in pieces):
            pieces = sentence.split()
        current = ""
        for piece in pieces:
            candidate = f"{current} {piece}".strip()
            if len(candidate) <= limit:
                current = candidate
            else:
                if current:
                    cues.append(current)
                current = piece
        if current:
            cues.append(current)
    return cues


def tts_text(text: str) -> str:
    """Make text easier for the TTS engine to read.

    Respellings like 'ig-ZAW-stid' are read as separate syllables ('ig zaw stid')
    instead of being spelled out letter by letter.
    """
    def soften(match: re.Match) -> str:
        parts = match.group(0).split("-")
        if any(p.isupper() and len(p) > 1 for p in parts):
            return " ".join(p.lower() for p in parts)
        return match.group(0)

    return RESPELLING.sub(soften, text)


# ---------------------------------------------------------------------------
# Audio
# ---------------------------------------------------------------------------


def load_voice(model_path: Path):
    from piper_tts import PiperVoice

    if not model_path.exists():
        raise VoiceError(
            f"Voice model not found: {model_path}\n"
            "Download it with: python -m piper_tts.download_voices en_US-lessac-medium --data-dir voices/models"
        )
    return PiperVoice.load(str(model_path))


def synthesize(voice, text: str, settings: dict) -> np.ndarray:
    """Synthesize text to a mono int16 array."""
    from piper_tts.config import SynthesisConfig

    config = SynthesisConfig(length_scale=settings["voice"]["length_scale"], volume=settings["voice"]["volume"])
    chunks = [chunk.audio_int16_array for chunk in voice.synthesize(tts_text(text), config)]
    if not chunks:
        raise VoiceError(f"Piper produced no audio for: {text!r}")
    return np.concatenate(chunks).astype(np.int16)


def silence(seconds: float, sample_rate: int) -> np.ndarray:
    return np.zeros(int(round(seconds * sample_rate)), dtype=np.int16)


def write_wav(path: Path, samples: np.ndarray, sample_rate: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(samples.tobytes())


def round_up_to_frame(seconds: float) -> float:
    return math.ceil(seconds * FPS - 1e-6) / FPS


# ---------------------------------------------------------------------------
# Episode
# ---------------------------------------------------------------------------


def build_scene_audio(voice, scene: dict, settings: dict, line_cfg: dict, sample_rate: int) -> tuple[np.ndarray, list[dict]]:
    """Audio for one scene and its cues (times relative to the scene start)."""
    timing = settings["timing"]
    parts = [silence(timing["scene_lead_in"], sample_rate)]
    position = timing["scene_lead_in"]
    cues = []
    lines = split_into_lines(scene["narration"], line_cfg["max_chars_per_line"], line_cfg["max_lines"])
    for index, line in enumerate(lines):
        audio = synthesize(voice, line, settings)
        duration = len(audio) / sample_rate
        cues.append({"start": round(position, 3), "end": round(position + duration, 3), "text": line})
        parts.append(audio)
        position += duration
        if index < len(lines) - 1:
            pause = timing["sentence_pause"] if line.rstrip()[-1:] in ".!?…" else timing["phrase_pause"]
            parts.append(silence(pause, sample_rate))
            position += pause
    return np.concatenate(parts), cues


def generate_voice(episode_number: int, episodes_root: Path | None = None, voice=None) -> dict:
    """Synthesize all scenes, write the WAV files and timeline.json. Returns the timeline."""
    settings = load_config("audio")
    line_cfg = load_config("subtitles")["lines"]
    workspace = workspace_for(episode_number, episodes_root)
    episode = load_episode(workspace)
    if episode.get("status") not in ("approved", "assets_ready"):
        raise VoiceError(f"Episode status is '{episode.get('status')}'; approve it before generating narration.")

    voice = voice or load_voice(PROJECT_ROOT / settings["voice"]["model"])
    sample_rate = int(voice.config.sample_rate)
    workspace.audio_dir.mkdir(parents=True, exist_ok=True)

    track: list[np.ndarray] = []
    scenes = []
    start = 0.0
    for scene in episode["scenes"]:
        audio, cues = build_scene_audio(voice, scene, settings, line_cfg, sample_rate)
        speech_end = cues[-1]["end"]
        length = round_up_to_frame(max(float(scene["duration_seconds"]), speech_end + settings["timing"]["scene_tail"]))
        padded = np.concatenate([audio, silence(length - len(audio) / sample_rate, sample_rate)])[: int(round(length * sample_rate))]
        scene_wav = workspace.audio_dir / f"scene_{scene['scene_id']:02d}.wav"
        write_wav(scene_wav, padded, sample_rate)
        track.append(padded)

        scenes.append({
            "scene_id": scene["scene_id"],
            "section": scene["section"],
            "start": round(start, 3),
            "length": round(length, 3),
            "planned_seconds": scene["duration_seconds"],
            "audio_file": relative_to_workspace(workspace, scene_wav),
            "cues": [{**cue, "start": round(start + cue["start"], 3), "end": round(start + cue["end"], 3)} for cue in cues],
        })
        logger.info("Scene %d: %d lines, speech %.1f s, scene %.1f s (planned %d s)",
                    scene["scene_id"], len(cues), speech_end, length, scene["duration_seconds"])
        start += length

    write_wav(workspace.narration_wav, np.concatenate(track), sample_rate)
    measured = media_duration(workspace.narration_wav)
    if abs(measured - start) > 0.05:
        raise VoiceError(f"narration.wav is {measured:.2f} s but the timeline adds up to {start:.2f} s")

    timeline = {
        "episode": episode_number,
        "sample_rate": sample_rate,
        "fps": FPS,
        "total_seconds": round(start, 3),
        "narration_file": relative_to_workspace(workspace, workspace.narration_wav),
        "scenes": scenes,
    }
    save_json(workspace.timeline_json, timeline)
    logger.info("Narration: %.1f s total (planned %d s)", start, sum(s["duration_seconds"] for s in episode["scenes"]))
    return timeline


def load_timeline(workspace: Workspace) -> dict:
    import json

    if not workspace.timeline_json.exists():
        raise FileNotFoundError(f"No timeline at {workspace.timeline_json}; run: python -m src.audio.voice --episode N")
    return json.loads(workspace.timeline_json.read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate narration audio with Piper TTS.")
    parser.add_argument("--episode", type=int, required=True)
    args = parser.parse_args(argv)
    configure_logging("audio")
    try:
        timeline = generate_voice(args.episode)
    except (VoiceError, FileNotFoundError, ValueError) as error:
        logger.error("%s", error)
        return 1
    print(f"Narration: {timeline['total_seconds']:.1f} s -> {workspace_for(args.episode).narration_wav}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
