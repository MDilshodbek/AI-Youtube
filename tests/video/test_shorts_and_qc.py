"""Shorts (Phase 9) and the QC report (Phase 8) on a small rendered episode."""

import json

import pytest

from src.automation.quality_check import FAIL, PASS, write_qc_report
from src.settings import load_config
from src.video.ffmpeg import ffprobe, first_stream
from src.video.shorts import ass_time, text_box_fits, without_overlaps


def test_text_box_safe_area():
    cfg = load_config("shorts")
    assert text_box_fits("EXHAUSTED", 88, 14, 240, cfg) is None
    assert "above the safe area" in text_box_fits("EXHAUSTED", 88, 14, 100, cfg)
    assert "wider than the safe area" in text_box_fits("A" * 30, 88, 40, 400, cfg)
    assert "below the safe area" in text_box_fits("x", 88, 14, 1800, cfg)


def test_cues_never_overlap():
    cues = without_overlaps([{"start": 2.0, "end": 4.3, "text": "b"}, {"start": 0.0, "end": 2.3, "text": "a"}])
    assert [c["text"] for c in cues] == ["a", "b"]
    assert cues[0]["end"] == 1.95 and cues[1]["end"] == 4.3


def test_ass_time():
    assert ass_time(0) == "0:00:00.00"
    assert ass_time(75.456) == "0:01:15.46"


@pytest.mark.slow
def test_all_shorts_created_and_pass_checks(rendered):
    report = rendered["shorts_report"]
    assert report["passed"], report["errors"]
    names = [f.rsplit("/", 1)[-1] for f in report["files"]]
    assert names[:5] == ["word_1_exhausted.mp4", "word_2_awkward.mp4", "word_3_generous.mp4",
                         "word_4_whisper.mp4", "word_5_stubborn.mp4"]
    assert names[5:] == ["day3_memory_challenge.mp4", "day7_review.mp4"]

    size = rendered["configs"]["shorts"]["size"]
    for file in report["files"]:
        probe = ffprobe(rendered["workspace"].root / file)
        video = first_stream(probe, "video")
        assert (video["width"], video["height"]) == (size["width"], size["height"])
        assert float(probe["format"]["duration"]) <= 60


@pytest.mark.slow
def test_day3_script_covers_all_words_and_is_editable(rendered):
    script = json.loads((rendered["workspace"].shorts_dir / "day3_memory_challenge.json").read_text(encoding="utf-8"))
    texts = " ".join(card["text"] for card in script["cards"]).lower()
    for word in ("exhausted", "awkward", "generous", "whisper", "stubborn"):
        assert word in texts
    assert any(card.get("extra_seconds") for card in script["cards"])  # thinking time


@pytest.mark.slow
def test_word_short_contains_cta_subtitle(rendered):
    ass = (rendered["workspace"].shorts_dir / "tmp" / "word1.ass").read_text(encoding="utf-8")
    assert "PlayResX: 216" in ass and "Watch the full lesson" in ass.replace("\\N", " ")


@pytest.mark.slow
def test_qc_report(rendered):
    result = write_qc_report(1, rendered["root"])
    text = (rendered["workspace"].qc_report).read_text(encoding="utf-8")
    # The 13-scene test episode is not a complete lesson, so the validator reports errors.
    assert "| All five vocabulary words are correct | " + FAIL in text and "validation error" in text
    assert "| Thumbnail is ready | " + PASS in text
    # Placeholders were used for most scenes, so that check fails and the overall result too.
    assert "| Every scene has a real visual (no placeholder cards) | " + FAIL in text
    assert result["automated_passed"] is False
    assert "- [ ] Pronunciation is accurate" in text
    assert "Kdenlive" in text
    description = (rendered["workspace"].video_dir / "youtube_description.txt").read_text(encoding="utf-8")
    assert description.startswith("TITLE:")
