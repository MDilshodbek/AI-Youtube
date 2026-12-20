"""Fakes shared by audio, subtitle and video tests."""

import copy
import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np

FIXTURE_EPISODE = Path(__file__).parent / "content" / "fixtures" / "valid_episode.json"
SAMPLE_RATE = 22050
SECONDS_PER_CHAR = 0.055


class FakeVoice:
    """Stands in for PiperVoice: a 220 Hz tone, 55 ms per character of text."""

    def __init__(self):
        self.config = SimpleNamespace(sample_rate=SAMPLE_RATE)
        self.texts: list[str] = []

    def synthesize(self, text, syn_config=None):
        self.texts.append(text)
        samples = int(len(text) * SECONDS_PER_CHAR * SAMPLE_RATE)
        tone = (0.3 * 32767 * np.sin(2 * np.pi * 220 * np.arange(samples) / SAMPLE_RATE)).astype(np.int16)
        yield SimpleNamespace(audio_int16_array=tone)


def load_fixture_episode(scene_count: int | None = None) -> dict:
    episode = json.loads(FIXTURE_EPISODE.read_text(encoding="utf-8"))
    if scene_count:
        episode = copy.deepcopy(episode)
        episode["scenes"] = episode["scenes"][:scene_count]
    return episode
