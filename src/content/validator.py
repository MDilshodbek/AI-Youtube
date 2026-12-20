"""Validation of generated episode JSON.

Two layers:
1. JSON Schema (structure, types, enums, lengths) via the `jsonschema` library.
2. Semantic checks the schema cannot express (word coverage, timing, ordering).

CLI:
    python -m src.content.validator path/to/episode.json --words Exhausted Awkward Generous Whisper Stubborn
"""

import argparse
import json
import re
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from functools import cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

SCHEMA_PATH = Path(__file__).resolve().parent / "schemas" / "episode_schema.json"

# Video timing rules (8-minute structure).
TARGET_DURATION_SECONDS = 480
DURATION_TOLERANCE_SECONDS = 10
SECTION_ORDER = ("hook", "intro", "vocabulary", "story", "recap_quiz", "outro")

# Story length rules: inside the range is fine, slightly outside is a warning,
# far outside is an error.
STORY_WORDS_MIN = 380
STORY_WORDS_MAX = 500
STORY_WORDS_SOFT_MARGIN = 0.10  # 10 % outside the range is "slightly"

# Narration faster than this cannot be spoken in the scene's duration.
MAX_WORDS_PER_SECOND = 3.3

# Allowed gap between a scene's start_time and the sum of earlier durations.
START_TIME_TOLERANCE_SECONDS = 2

# Words counted in story scripts: letters/digits with inner apostrophes or hyphens.
WORD_PATTERN = re.compile(r"[A-Za-z0-9]+(?:['’-][A-Za-z0-9]+)*")


class LLMOutputParseError(ValueError):
    """Raised when the raw LLM response cannot be turned into a JSON object."""


@dataclass
class ValidationResult:
    is_valid: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

FENCE_PATTERN = re.compile(r"```(?:json|JSON)?\s*(.*?)```", re.DOTALL)


def parse_llm_output(raw: str) -> dict:
    """Extract and parse the JSON object from an LLM response.

    Tolerates ```json fences and stray text before or after the object.
    """
    if not raw or not raw.strip():
        raise LLMOutputParseError("LLM response is empty.")

    text = raw.strip()
    fenced = FENCE_PATTERN.search(text)
    if fenced:
        text = fenced.group(1).strip()

    # Keep only the outermost {...}, dropping any commentary around it.
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise LLMOutputParseError("No JSON object found in the LLM response.")
    text = text[start : end + 1]

    try:
        data = json.loads(text)
    except json.JSONDecodeError as error:
        snippet = text[max(0, error.pos - 60) : error.pos + 60].replace("\n", " ")
        raise LLMOutputParseError(
            f"Invalid JSON at line {error.lineno}, column {error.colno}: {error.msg}. "
            f"Near: ...{snippet}..."
        ) from error

    if not isinstance(data, dict):
        raise LLMOutputParseError("Top-level JSON value must be an object.")
    return data


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


@cache
def load_schema() -> dict:
    """Load the episode JSON Schema (cached after the first call)."""
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def format_path(path: Any) -> str:
    """Turn a jsonschema path like ['words', 2, 'meaning'] into 'words[2].meaning'."""
    result = ""
    for part in path:
        result += f"[{part}]" if isinstance(part, int) else (f".{part}" if result else str(part))
    return result or "(root)"


def parse_timestamp(value: str) -> int:
    """Convert 'm:ss' or 'mm:ss' to seconds."""
    minutes, seconds = value.split(":")
    return int(minutes) * 60 + int(seconds)


def format_timestamp(total_seconds: int) -> str:
    """Convert seconds to 'm:ss'."""
    return f"{total_seconds // 60}:{total_seconds % 60:02d}"


def count_words(text: str) -> int:
    return len(WORD_PATTERN.findall(text))


def word_pattern(word: str) -> re.Pattern:
    """Regex matching a word or common inflections, case-insensitive, whole-word.

    'whisper' -> whisper, whispers, whispered, whispering
    'stubborn' -> stubbornly, stubbornness
    'generous' -> generously; 'happy' -> happier, happily; 'use' -> using
    Irregular forms (e.g. 'go' -> 'went') are not detected.
    """
    base = word.strip().lower()
    stems = {base}
    if len(base) > 3:
        if base.endswith("e"):
            stems.add(base[:-1])  # use -> using
        if base.endswith("y"):
            stems.add(base[:-1] + "i")  # happy -> happily
        if base.endswith("ed"):
            stems.add(base[:-2])  # exhausted -> exhausting
        if base.endswith("ing"):
            stems.add(base[:-3])
    # Multi-word expressions ("give up") may have any whitespace between parts.
    alternatives = "|".join(
        r"\s+".join(re.escape(part) for part in stem.split()) for stem in sorted(stems, key=len, reverse=True)
    )
    return re.compile(rf"\b(?:{alternatives})[a-z]*\b", re.IGNORECASE)


def contains_word(text: str, word: str) -> bool:
    return bool(word_pattern(word).search(text))


def iter_strings(value: Any, path: tuple = ()) -> Iterator[tuple[tuple, str]]:
    """Yield (path, string) for every string anywhere in a nested structure."""
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from iter_strings(item, path + (key,))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from iter_strings(item, path + (index,))


# ---------------------------------------------------------------------------
# Step 1: JSON Schema
# ---------------------------------------------------------------------------


def describe_schema_error(error: ValidationError) -> list[str]:
    """Turn one jsonschema error into short, readable messages."""
    path = format_path(error.absolute_path)
    kind, expected, instance = error.validator, error.validator_value, error.instance

    if kind == "required":
        missing = [name for name in expected if name not in instance]
        prefix = "" if path == "(root)" else f"{path}."
        return [f"{prefix}{name}: missing" for name in missing]
    if kind == "additionalProperties":
        unexpected = sorted(set(instance) - set(error.schema.get("properties", {})))
        return [f"{path}: unexpected field(s) {', '.join(unexpected)}"]
    if kind == "minLength" and instance == "":
        return [f"{path}: empty string"]
    if kind == "minItems":
        return [f"{path}: has {len(instance)} item(s), needs at least {expected}"]
    if kind == "maxItems":
        return [f"{path}: has {len(instance)} item(s), allows at most {expected}"]
    if kind == "minLength":
        return [f"{path}: too short ({len(instance)} chars, min {expected})"]
    if kind == "maxLength":
        return [f"{path}: too long ({len(instance)} chars, max {expected})"]
    if kind == "enum":
        return [f"{path}: {instance!r} is not one of {', '.join(map(str, expected))}"]
    if kind == "pattern":
        return [f"{path}: {instance!r} does not match the required format {expected}"]
    if kind == "type":
        return [f"{path}: expected {expected}, got {type(instance).__name__}"]
    if kind == "const":
        return [f"{path}: must be {expected!r}, got {instance!r}"]

    message = error.message if len(error.message) <= 200 else error.message[:197] + "..."
    return [f"{path}: {message}"]


def check_schema(data: dict) -> list[str]:
    validator = Draft202012Validator(load_schema())
    errors: list[str] = []
    for error in sorted(validator.iter_errors(data), key=lambda e: list(map(str, e.absolute_path))):
        errors.extend(describe_schema_error(error))
    return errors


# ---------------------------------------------------------------------------
# Step 2: semantic checks
# Each check takes (data, input_words, errors, warnings) and appends messages.
# ---------------------------------------------------------------------------


def check_word_set(data: dict, input_words: list[str], errors: list[str], warnings: list[str]) -> None:
    expected = {word.strip().lower() for word in input_words}
    actual = [entry["word"].strip().lower() for entry in data["words"]]

    for word in sorted(expected - set(actual)):
        errors.append(f"words: input word '{word}' is missing")
    for word in sorted(set(actual) - expected):
        errors.append(f"words: '{word}' is not one of the input words")
    duplicates = sorted({word for word in actual if actual.count(word) > 1})
    for word in duplicates:
        errors.append(f"words: '{word}' appears more than once")

    # Spelling must match the input exactly, not only case-insensitively.
    exact_spelling = {word.strip().lower(): word.strip() for word in input_words}
    for index, entry in enumerate(data["words"]):
        expected_spelling = exact_spelling.get(entry["word"].strip().lower())
        if expected_spelling and entry["word"] != expected_spelling:
            warnings.append(f"words[{index}].word: '{entry['word']}' should be spelled '{expected_spelling}'")


def check_story_uses_words(data: dict, input_words: list[str], errors: list[str], warnings: list[str]) -> None:
    script = data["story"]["script"]
    for word in input_words:
        if not contains_word(script, word):
            errors.append(f"story.script: input word '{word}' does not appear in the story")

    listed = {usage["word"].strip().lower() for usage in data["story"]["word_usage"]}
    for word in input_words:
        if word.strip().lower() not in listed:
            errors.append(f"story.word_usage: no entry for '{word}'")

    normalized_script = " ".join(script.split())
    for index, usage in enumerate(data["story"]["word_usage"]):
        if " ".join(usage["sentence"].split()) not in normalized_script:
            warnings.append(f"story.word_usage[{index}].sentence: not found verbatim in story.script")


def check_examples(data: dict, input_words: list[str], errors: list[str], warnings: list[str]) -> None:
    for index, entry in enumerate(data["words"]):
        examples = entry["examples"]
        if len(examples) < 3:
            errors.append(f"words[{index}].examples: has {len(examples)} example(s), needs 3")
        for example_index, sentence in enumerate(examples):
            if not contains_word(sentence, entry["word"]):
                errors.append(
                    f"words[{index}].examples[{example_index}]: does not contain '{entry['word']}'"
                )


def check_story_length(data: dict, input_words: list[str], errors: list[str], warnings: list[str]) -> None:
    actual = count_words(data["story"]["script"])
    soft_min = int(STORY_WORDS_MIN * (1 - STORY_WORDS_SOFT_MARGIN))
    soft_max = int(STORY_WORDS_MAX * (1 + STORY_WORDS_SOFT_MARGIN))

    if not soft_min <= actual <= soft_max:
        errors.append(
            f"story.script: {actual} words, must be {STORY_WORDS_MIN}-{STORY_WORDS_MAX}"
        )
    elif not STORY_WORDS_MIN <= actual <= STORY_WORDS_MAX:
        warnings.append(
            f"story.script: {actual} words, slightly outside {STORY_WORDS_MIN}-{STORY_WORDS_MAX}"
        )

    reported = data["story"]["word_count"]
    if abs(reported - actual) > max(10, actual * 0.1):
        warnings.append(f"story.word_count: reports {reported}, but the script has {actual} words")


def check_scene_ids(data: dict, input_words: list[str], errors: list[str], warnings: list[str]) -> None:
    ids = [scene["scene_id"] for scene in data["scenes"]]
    if len(set(ids)) != len(ids):
        duplicates = sorted({scene_id for scene_id in ids if ids.count(scene_id) > 1})
        errors.append(f"scenes: duplicate scene_id(s) {duplicates}")
    expected = list(range(1, len(ids) + 1))
    if ids != expected:
        errors.append("scenes: scene_id values must be sequential 1, 2, 3, ... in order")


def check_timing(data: dict, input_words: list[str], errors: list[str], warnings: list[str]) -> None:
    scenes = data["scenes"]
    total = sum(scene["duration_seconds"] for scene in scenes)
    if abs(total - TARGET_DURATION_SECONDS) > DURATION_TOLERANCE_SECONDS:
        errors.append(
            f"scenes: durations add up to {total} s, must be "
            f"{TARGET_DURATION_SECONDS} ± {DURATION_TOLERANCE_SECONDS} s"
        )

    elapsed = 0
    for index, scene in enumerate(scenes):
        start = parse_timestamp(scene["start_time"])
        if abs(start - elapsed) > START_TIME_TOLERANCE_SECONDS:
            warnings.append(
                f"scenes[{index}].start_time: {scene['start_time']} but earlier scenes end at "
                f"{format_timestamp(elapsed)}"
            )
        elapsed += scene["duration_seconds"]

        words_per_second = count_words(scene["narration"]) / scene["duration_seconds"]
        if words_per_second > MAX_WORDS_PER_SECOND:
            warnings.append(
                f"scenes[{index}].narration: {words_per_second:.1f} words/s is too fast "
                f"for {scene['duration_seconds']} s"
            )


def check_section_order(data: dict, input_words: list[str], errors: list[str], warnings: list[str]) -> None:
    rank = {section: position for position, section in enumerate(SECTION_ORDER)}

    structure_sections = [part["section"] for part in data["structure"]]
    if structure_sections != list(SECTION_ORDER):
        errors.append(f"structure: sections must be {', '.join(SECTION_ORDER)} in this order")
    for index, part in enumerate(data["structure"]):
        if parse_timestamp(part["end_time"]) <= parse_timestamp(part["start_time"]):
            errors.append(f"structure[{index}]: end_time must be after start_time")

    scene_sections = [scene["section"] for scene in data["scenes"]]
    for index in range(1, len(scene_sections)):
        if rank[scene_sections[index]] < rank[scene_sections[index - 1]]:
            errors.append(
                f"scenes[{index}].section: '{scene_sections[index]}' comes after "
                f"'{scene_sections[index - 1]}', which breaks the section order"
            )
    for section in SECTION_ORDER:
        if section not in scene_sections:
            errors.append(f"scenes: no scene for section '{section}'")


def check_scene_target_words(data: dict, input_words: list[str], errors: list[str], warnings: list[str]) -> None:
    allowed = {word.strip().lower() for word in input_words}
    for index, scene in enumerate(data["scenes"]):
        for word in scene["target_words"]:
            if word.strip().lower() not in allowed:
                errors.append(f"scenes[{index}].target_words: '{word}' is not an input word")


def check_quiz(data: dict, input_words: list[str], errors: list[str], warnings: list[str]) -> None:
    for index, question in enumerate(data["recap_quiz"]):
        if question["answer"] not in question["options"]:
            errors.append(f"recap_quiz[{index}].answer: '{question['answer']}' is not one of the options")


def check_created_at(data: dict, input_words: list[str], errors: list[str], warnings: list[str]) -> None:
    try:
        datetime.fromisoformat(data["created_at"])
    except ValueError:
        errors.append(f"created_at: {data['created_at']!r} is not an ISO 8601 date-time")


def check_no_blank_strings(data: dict, input_words: list[str], errors: list[str], warnings: list[str]) -> None:
    for path, value in iter_strings(data):
        if not value.strip():
            errors.append(f"{format_path(path)}: empty string")


SEMANTIC_CHECKS: tuple[Callable[[dict, list[str], list[str], list[str]], None], ...] = (
    check_word_set,
    check_story_uses_words,
    check_examples,
    check_story_length,
    check_scene_ids,
    check_timing,
    check_section_order,
    check_scene_target_words,
    check_quiz,
    check_created_at,
    check_no_blank_strings,
)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def validate_episode(data: dict, input_words: list[str]) -> ValidationResult:
    """Validate an episode against the schema and the semantic rules."""
    if not isinstance(data, dict):
        return ValidationResult(False, ["(root): episode must be a JSON object"], [])

    errors = check_schema(data)
    warnings: list[str] = []
    schema_failed = bool(errors)

    for check in SEMANTIC_CHECKS:
        try:
            check(data, input_words, errors, warnings)
        except (KeyError, TypeError, ValueError, AttributeError, IndexError):
            # The data has the wrong shape for this check. The schema errors
            # already describe that, so skip it; without schema errors it is a bug.
            if not schema_failed:
                raise

    # The schema and the blank-string check can report the same "" field.
    errors = list(dict.fromkeys(errors))
    return ValidationResult(is_valid=not errors, errors=errors, warnings=warnings)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def print_report(path: Path, result: ValidationResult) -> None:
    status = "VALID" if result.is_valid else "INVALID"
    print(f"{path}: {status} ({len(result.errors)} error(s), {len(result.warnings)} warning(s))")
    for error in result.errors:
        print(f"  ERROR    {error}")
    for warning in result.warnings:
        print(f"  WARNING  {warning}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate an episode JSON file.")
    parser.add_argument("path", type=Path, help="Episode JSON file")
    parser.add_argument(
        "--words",
        nargs="+",
        help="The 5 input words. Defaults to the file's input_words.",
    )
    args = parser.parse_args(argv)

    try:
        data = parse_llm_output(args.path.read_text(encoding="utf-8"))
    except (OSError, LLMOutputParseError) as error:
        print(f"{args.path}: cannot read episode: {error}", file=sys.stderr)
        return 2

    words = args.words or data.get("input_words")
    if not isinstance(words, list) or not words:
        print("No input words: pass --words or include input_words in the file.", file=sys.stderr)
        return 2

    result = validate_episode(data, words)
    print_report(args.path, result)
    return 0 if result.is_valid else 1


if __name__ == "__main__":
    sys.exit(main())
