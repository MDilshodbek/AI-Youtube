"""Generate one episode's lesson JSON with Claude.

Flow: check the input words → build the prompt → call the LLM → parse → validate.
If parsing or validation fails, the errors and the previous output go back to the
LLM so it can fix them. This repeats up to `max_retries` times.

CLI:
    python -m src.content.generator --episode 1 --words Exhausted Awkward Generous Whisper Stubborn
"""

import argparse
import json
import logging
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import anthropic

from src.content.validator import (
    LLMOutputParseError,
    format_timestamp,
    load_schema,
    parse_llm_output,
    validate_episode,
)

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "lesson_prompt.md"
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "output" / "episodes"
LOG_FILE = PROJECT_ROOT / "logs" / "content_generator.log"

SYSTEM_MARKER = "<!-- SYSTEM -->"
USER_MARKER = "<!-- USER -->"

WORDS_PER_EPISODE = 5
SCHEMA_VERSION = "1.0"

# LLM settings. Model and effort can be changed in .env without touching code.
DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_EFFORT = "high"  # low | medium | high | xhigh | max
MAX_OUTPUT_TOKENS = 64000  # the lesson is long; streaming avoids HTTP timeouts
# If the model declines a request for safety reasons, the API retries it on a fallback model.
FALLBACK_BETA = "server-side-fallback-2026-07-01"
PLACEHOLDER_KEYS = {"", "your-llm-api-key-here"}

# Constraint keywords removed from the schema sent as a structured-output format.
# The API's structured outputs support only part of JSON Schema. The full schema is
# still enforced afterwards by validate_episode().
UNSUPPORTED_FORMAT_KEYWORDS = {
    "$schema", "$id", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum",
    "multipleOf", "minLength", "maxLength", "maxItems", "uniqueItems", "pattern", "format",
}


class EpisodeGenerationError(RuntimeError):
    """Raised when no valid episode could be generated."""


@dataclass
class LLMReply:
    text: str
    stop_reason: str | None
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    elapsed_seconds: float


# ---------------------------------------------------------------------------
# Input and prompt
# ---------------------------------------------------------------------------


def clean_input_words(words: list[str]) -> list[str]:
    """Return exactly 5 unique, non-empty, stripped words, or raise ValueError."""
    cleaned = [str(word).strip() for word in words]
    if len(cleaned) != WORDS_PER_EPISODE:
        raise ValueError(f"Expected exactly {WORDS_PER_EPISODE} words, got {len(cleaned)}.")
    if any(not word for word in cleaned):
        raise ValueError("Words must not be empty.")
    lowered = [word.lower() for word in cleaned]
    if len(set(lowered)) != len(lowered):
        raise ValueError(f"Words must be unique (case-insensitive): {cleaned}")
    return cleaned


def build_prompts(words: list[str], episode_number: int, level: str) -> tuple[str, str]:
    """Fill the prompt template. Returns (system_prompt, user_prompt)."""
    template = PROMPT_PATH.read_text(encoding="utf-8")
    _, _, body = template.partition(SYSTEM_MARKER)
    system_part, _, user_part = body.partition(USER_MARKER)
    if not system_part.strip() or not user_part.strip():
        raise ValueError(f"{PROMPT_PATH} must contain '{SYSTEM_MARKER}' followed by '{USER_MARKER}'.")

    values = {
        "{{target_level}}": level,
        "{{schema}}": json.dumps(load_schema(), indent=2, ensure_ascii=False),
        "{{episode_number}}": str(episode_number),
        "{{words}}": "\n".join(f"{index}. {word}" for index, word in enumerate(words, start=1)),
    }
    for placeholder, value in values.items():
        system_part = system_part.replace(placeholder, value)
        user_part = user_part.replace(placeholder, value)

    return system_part.strip(), user_part.strip()


def build_repair_prompt(previous_output: str, errors: list[str]) -> str:
    """Ask the model to fix only the listed problems in its previous output."""
    error_list = "\n".join(f"- {error}" for error in errors)
    return (
        "Your previous answer did not pass validation. These are the problems:\n"
        f"{error_list}\n\n"
        "Fix only these problems and keep everything else the same. "
        "Return the complete corrected JSON object, with nothing before or after it.\n\n"
        f"<previous_output>\n{previous_output}\n</previous_output>"
    )


def structured_output_schema(schema: Any) -> Any:
    """Copy of the schema without the keywords that structured outputs do not support."""
    if isinstance(schema, dict):
        cleaned = {}
        for key, value in schema.items():
            if key in UNSUPPORTED_FORMAT_KEYWORDS:
                continue
            if key == "minItems" and value > 1:
                continue
            if key in ("properties", "$defs"):
                # Keys here are field names, not keywords: keep them all.
                cleaned[key] = {name: structured_output_schema(sub) for name, sub in value.items()}
            else:
                cleaned[key] = structured_output_schema(value)
        return cleaned
    if isinstance(schema, list):
        return [structured_output_schema(item) for item in schema]
    return schema


# ---------------------------------------------------------------------------
# LLM call
# ---------------------------------------------------------------------------


def create_client() -> anthropic.Anthropic:
    """Create the API client from the environment.

    ANTHROPIC_API_KEY is read by the SDK itself. LLM_API_KEY (the project's
    .env.example name) is used if that is the only one set. With neither, the SDK
    falls back to an `ant auth login` profile.
    """
    if not os.getenv("ANTHROPIC_API_KEY"):
        project_key = os.getenv("LLM_API_KEY", "").strip()
        if project_key not in PLACEHOLDER_KEYS:
            return anthropic.Anthropic(api_key=project_key)
    return anthropic.Anthropic()


def call_llm(
    client: anthropic.Anthropic,
    model: str,
    system_prompt: str,
    user_prompt: str,
    use_structured_output: bool,
) -> LLMReply:
    """Send one request (streamed, because the output is long) and return the text."""
    output_config: dict[str, Any] = {"effort": os.getenv("LLM_EFFORT", DEFAULT_EFFORT)}
    if use_structured_output:
        output_config["format"] = {
            "type": "json_schema",
            "schema": structured_output_schema(load_schema()),
        }

    started = time.perf_counter()
    with client.beta.messages.stream(
        model=model,
        max_tokens=MAX_OUTPUT_TOKENS,
        # The system prompt (instructions + schema) is identical across episodes
        # and retries, so it is cached.
        system=[{"type": "text", "text": system_prompt, "cache_control": {"type": "ephemeral"}}],
        messages=[{"role": "user", "content": user_prompt}],
        thinking={"type": "adaptive"},
        output_config=output_config,
        betas=[FALLBACK_BETA],
        fallbacks="default",
    ) as stream:
        message = stream.get_final_message()
    elapsed = time.perf_counter() - started

    if message.stop_reason == "refusal":
        raise EpisodeGenerationError(f"The model declined the request: {message.stop_details}")

    usage = message.usage
    return LLMReply(
        text="".join(block.text for block in message.content if block.type == "text"),
        stop_reason=message.stop_reason,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cache_read_tokens=usage.cache_read_input_tokens or 0,
        elapsed_seconds=elapsed,
    )


# ---------------------------------------------------------------------------
# Post-processing and saving
# ---------------------------------------------------------------------------


def apply_known_fields(data: dict, words: list[str], episode_number: int, level: str) -> None:
    """Overwrite the fields the program already knows, and recompute scene start times.

    The LLM is told how to fill these, but the program has the exact values,
    so it does not depend on the model's arithmetic or clock.
    """
    data["schema_version"] = SCHEMA_VERSION
    data["status"] = "draft"  # a person approves it later (src/content/approve.py)
    data["episode"] = episode_number
    data["level"] = level
    data["input_words"] = list(words)
    data["created_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")

    scenes = data.get("scenes")
    if isinstance(scenes, list):
        elapsed = 0
        for scene in scenes:
            if not isinstance(scene, dict) or not isinstance(scene.get("duration_seconds"), int):
                break  # bad shape: leave it for the validator to report
            scene["start_time"] = format_timestamp(elapsed)
            elapsed += scene["duration_seconds"]


def episode_output_path(output_dir: Path, episode_number: int) -> Path:
    return output_dir / f"episode_{episode_number:03d}.json"


def save_episode(data: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def save_failure(output_dir: Path, episode_number: int, raw: str, errors: list[str]) -> Path:
    """Save the last raw response and its errors for debugging."""
    failed_dir = output_dir / "failed"
    failed_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    raw_path = failed_dir / f"episode_{episode_number:03d}_{stamp}_raw.txt"
    raw_path.write_text(raw, encoding="utf-8")
    raw_path.with_name(raw_path.name.replace("_raw.txt", "_errors.txt")).write_text(
        "\n".join(errors) + "\n", encoding="utf-8"
    )
    return raw_path


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


def generate_episode(
    words: list[str],
    episode_number: int,
    level: str = "B1-B2",
    *,
    client: anthropic.Anthropic | None = None,
    model: str | None = None,
    output_dir: Path | None = None,
    max_retries: int = 3,
    overwrite: bool = False,
    use_structured_output: bool = True,
) -> dict:
    """Generate, validate and save one episode. Returns the episode dict.

    Raises:
        ValueError: bad input words or episode number.
        FileExistsError: the episode JSON already exists and overwrite is False.
        EpisodeGenerationError: no valid episode after 1 + max_retries attempts.
    """
    words = clean_input_words(words)
    if not isinstance(episode_number, int) or isinstance(episode_number, bool) or episode_number < 1:
        raise ValueError(f"Episode number must be a positive integer, got {episode_number!r}")

    output_dir = Path(output_dir) if output_dir is not None else DEFAULT_OUTPUT_DIR
    output_path = episode_output_path(output_dir, episode_number)
    # Check before spending money on API calls.
    if output_path.exists() and not overwrite:
        raise FileExistsError(f"{output_path} already exists (use overwrite to replace it).")

    client = client or create_client()
    model = model or os.getenv("LLM_MODEL", DEFAULT_MODEL)
    system_prompt, initial_prompt = build_prompts(words, episode_number, level)

    user_prompt = initial_prompt
    last_raw, last_errors = "", ["no attempt was made"]
    total_attempts = max_retries + 1

    for attempt in range(1, total_attempts + 1):
        logger.info("Episode %d: attempt %d/%d with %s", episode_number, attempt, total_attempts, model)
        try:
            reply = call_llm(client, model, system_prompt, user_prompt, use_structured_output)
        except anthropic.BadRequestError as error:
            # Structured outputs may reject a schema this large or complex. Then
            # retry the same attempt with prompt-only JSON instructions.
            if not use_structured_output:
                raise
            logger.warning("Structured output rejected (%s); retrying without it.", error.message)
            use_structured_output = False
            reply = call_llm(client, model, system_prompt, user_prompt, use_structured_output)

        logger.info(
            "Attempt %d: %.1f s, input %d tokens (%d from cache), output %d tokens, stop=%s",
            attempt, reply.elapsed_seconds, reply.input_tokens, reply.cache_read_tokens,
            reply.output_tokens, reply.stop_reason,
        )
        if reply.stop_reason == "max_tokens":
            logger.warning("Attempt %d hit max_tokens; the JSON is probably cut off.", attempt)

        last_raw = reply.text
        try:
            data = parse_llm_output(reply.text)
        except LLMOutputParseError as error:
            last_errors = [f"The output is not valid JSON: {error}"]
        else:
            apply_known_fields(data, words, episode_number, level)
            result = validate_episode(data, words)
            for warning in result.warnings:
                logger.warning("Attempt %d warning: %s", attempt, warning)
            if result.is_valid:
                save_episode(data, output_path)
                logger.info("Episode %d is valid. Saved to %s", episode_number, output_path)
                return data
            last_errors = result.errors

        logger.warning("Attempt %d failed with %d error(s):", attempt, len(last_errors))
        for error in last_errors:
            logger.warning("  %s", error)
        user_prompt = build_repair_prompt(last_raw, last_errors)

    failure_path = save_failure(output_dir, episode_number, last_raw, last_errors)
    raise EpisodeGenerationError(
        f"No valid episode after {total_attempts} attempts. "
        f"Last response saved to {failure_path}"
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def configure_logging() -> None:
    """Log to the console and to logs/content_generator.log, at LOG_LEVEL."""
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        handlers=[logging.StreamHandler(), logging.FileHandler(LOG_FILE, encoding="utf-8")],
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate one vocabulary episode JSON with Claude.")
    parser.add_argument("--episode", type=int, required=True, help="Episode number, e.g. 1")
    parser.add_argument("--words", nargs="+", required=True, help="Exactly 5 English words")
    parser.add_argument("--level", default="B1-B2", help="Target CEFR level (default: B1-B2)")
    parser.add_argument("--model", help=f"Claude model (default: LLM_MODEL or {DEFAULT_MODEL})")
    parser.add_argument("--retries", type=int, default=3, help="Retries after a failed attempt (default: 3)")
    parser.add_argument("--overwrite", action="store_true", help="Replace an existing episode JSON")
    parser.add_argument(
        "--no-structured-output", action="store_true", help="Rely on prompt instructions only for JSON"
    )
    args = parser.parse_args(argv)

    # Load .env (API keys, LOG_LEVEL, LLM_MODEL) before anything reads the environment.
    from dotenv import load_dotenv

    load_dotenv(PROJECT_ROOT / ".env")
    configure_logging()

    try:
        data = generate_episode(
            args.words,
            args.episode,
            args.level,
            model=args.model,
            max_retries=args.retries,
            overwrite=args.overwrite,
            use_structured_output=not args.no_structured_output,
        )
    except (ValueError, FileExistsError, EpisodeGenerationError) as error:
        logger.error("%s", error)
        return 1
    except anthropic.APIError as error:
        logger.error("API error: %s", error)
        return 1

    print(f"Generated: {data['title']} -> {episode_output_path(DEFAULT_OUTPUT_DIR, args.episode)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
