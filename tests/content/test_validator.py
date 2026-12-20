"""Tests for src/content/validator.py. Run with: python -m pytest"""

import copy
import json
from pathlib import Path

import pytest

from src.content.validator import (
    LLMOutputParseError,
    contains_word,
    main,
    parse_llm_output,
    validate_episode,
)

FIXTURES = Path(__file__).parent / "fixtures"
WORDS = ["Exhausted", "Awkward", "Generous", "Whisper", "Stubborn"]


def load_fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture
def episode() -> dict:
    """A fresh copy of the valid episode for each test to mutate."""
    return load_fixture("valid_episode.json")


def assert_error_contains(result, text: str) -> None:
    assert not result.is_valid
    assert any(text in error for error in result.errors), result.errors


# --- Valid data --------------------------------------------------------------


def test_valid_fixture_passes(episode):
    result = validate_episode(episode, WORDS)
    assert result.is_valid, result.errors
    assert result.errors == []
    assert result.warnings == []


def test_input_words_are_case_and_order_insensitive(episode):
    shuffled = ["stubborn", "WHISPER", "generous", "awkward", "exhausted"]
    assert validate_episode(episode, shuffled).is_valid


# --- Schema errors ------------------------------------------------------------


def test_missing_word_fixture_fails():
    result = validate_episode(load_fixture("invalid_episode_missing_word.json"), WORDS)
    assert_error_contains(result, "words: has 4 item(s), needs at least 5")
    assert_error_contains(result, "input word 'stubborn' is missing")


def test_missing_nested_field_has_readable_path(episode):
    del episode["words"][2]["pronunciation"]
    result = validate_episode(episode, WORDS)
    assert "words[2].pronunciation: missing" in result.errors


def test_collects_all_schema_errors(episode):
    del episode["title"]
    episode["scenes"][0]["section"] = "middle"
    episode["words"][0]["pronunciation"]["ipa"] = "no slashes"
    episode["extra"] = True
    result = validate_episode(episode, WORDS)
    assert "title: missing" in result.errors
    assert_error_contains(result, "scenes[0].section: 'middle' is not one of")
    assert_error_contains(result, "words[0].pronunciation.ipa")
    assert_error_contains(result, "(root): unexpected field(s) extra")


def test_wrong_type_does_not_crash_semantic_checks(episode):
    episode["scenes"] = "not a list"
    episode["story"] = None
    result = validate_episode(episode, WORDS)
    assert_error_contains(result, "scenes: expected array")
    assert_error_contains(result, "story: expected object")


# --- Semantic errors ------------------------------------------------------------


def test_word_not_in_input_list(episode):
    result = validate_episode(episode, ["Exhausted", "Awkward", "Generous", "Whisper", "Brave"])
    assert_error_contains(result, "input word 'brave' is missing")
    assert_error_contains(result, "'stubborn' is not one of the input words")


def test_word_not_in_story(episode):
    story = episode["story"]
    story["script"] = story["script"].replace("generous", "kind")
    result = validate_episode(episode, WORDS)
    assert_error_contains(result, "story.script: input word 'Generous' does not appear in the story")


def test_inflections_count_as_word_usage():
    assert contains_word("She whispered quietly.", "Whisper")
    assert contains_word("He stubbornly refused.", "Stubborn")
    assert contains_word("That was exhausting!", "Exhausted")
    assert contains_word("He smiled generously.", "Generous")
    assert not contains_word("The whisk is in the drawer.", "Whisper")
    assert not contains_word("Stub your toe.", "Stubborn")


def test_example_must_contain_word(episode):
    episode["words"][1]["examples"][0] = "That was a strange moment."
    result = validate_episode(episode, WORDS)
    assert "words[1].examples[0]: does not contain 'Awkward'" in result.errors


def test_bad_total_duration(episode):
    episode["scenes"][-1]["duration_seconds"] = 40  # +30 s
    result = validate_episode(episode, WORDS)
    assert_error_contains(result, "durations add up to 510 s")


def test_duration_within_tolerance_is_ok(episode):
    episode["scenes"][-1]["duration_seconds"] = 18  # +8 s, start times unchanged
    assert validate_episode(episode, WORDS).is_valid


def test_scene_ids_must_be_sequential(episode):
    episode["scenes"][3]["scene_id"] = 3
    result = validate_episode(episode, WORDS)
    assert_error_contains(result, "duplicate scene_id(s) [3]")
    assert_error_contains(result, "must be sequential")


def test_sections_out_of_order(episode):
    episode["scenes"][0]["section"] = "outro"
    result = validate_episode(episode, WORDS)
    assert_error_contains(result, "breaks the section order")


def test_missing_section(episode):
    for scene in episode["scenes"]:
        if scene["section"] == "recap_quiz":
            scene["section"] = "story"
    result = validate_episode(episode, WORDS)
    assert "scenes: no scene for section 'recap_quiz'" in result.errors


def test_story_slightly_short_is_warning(episode):
    words = episode["story"]["script"].split()
    episode["story"]["script"] = " ".join(words[:370])  # below 380, above 342
    result = validate_episode(episode, WORDS)
    assert result.is_valid, result.errors
    assert any("slightly outside" in warning for warning in result.warnings)


def test_story_far_too_short_is_error(episode):
    episode["story"]["script"] = " ".join(WORDS * 20)  # 100 words
    result = validate_episode(episode, WORDS)
    assert_error_contains(result, "story.script: 100 words")


def test_blank_string_anywhere_is_error(episode):
    episode["youtube_metadata"]["tags"][0] = "   "
    episode["scenes"][4]["on_screen_text"] = ""
    result = validate_episode(episode, WORDS)
    assert "youtube_metadata.tags[0]: empty string" in result.errors
    assert result.errors.count("scenes[4].on_screen_text: empty string") == 1


def test_quiz_answer_must_be_an_option(episode):
    episode["recap_quiz"][0]["answer"] = "tired"
    result = validate_episode(episode, WORDS)
    assert_error_contains(result, "recap_quiz[0].answer")


def test_start_time_mismatch_is_warning(episode):
    episode["scenes"][5]["start_time"] = "3:00"
    result = validate_episode(episode, WORDS)
    assert result.is_valid
    assert any("scenes[5].start_time" in warning for warning in result.warnings)


# --- parse_llm_output -------------------------------------------------------------


def test_parse_plain_json():
    assert parse_llm_output('{"a": 1}') == {"a": 1}


def test_parse_strips_fences_and_text():
    raw = 'Here is the lesson:\n```json\n{"a": [1, 2]}\n```\nHope this helps!'
    assert parse_llm_output(raw) == {"a": [1, 2]}


def test_parse_strips_leading_text_without_fences():
    assert parse_llm_output('Sure! {"a": "b"} Done.') == {"a": "b"}


@pytest.mark.parametrize("raw", ["", "no json here", '{"a": 1,}', "[1, 2]"])
def test_parse_errors_are_clear(raw):
    with pytest.raises(LLMOutputParseError):
        parse_llm_output(raw)


# --- CLI -----------------------------------------------------------------------------


def test_cli_exit_codes(capsys):
    assert main([str(FIXTURES / "valid_episode.json"), "--words", *WORDS]) == 0
    assert main([str(FIXTURES / "invalid_episode_missing_word.json"), "--words", *WORDS]) == 1
    output = capsys.readouterr().out
    assert "VALID" in output and "INVALID" in output


def test_cli_defaults_to_input_words(tmp_path):
    assert main([str(FIXTURES / "valid_episode.json")]) == 0
    assert main([str(tmp_path / "missing.json")]) == 2


def test_fixture_is_not_mutated_between_tests(episode):
    # Sanity check: the fixture copy is independent of the file on disk.
    original = copy.deepcopy(episode)
    episode["title"] = "changed"
    assert load_fixture("valid_episode.json") == original
