"""Turn each scene's long visual_prompt into short stock-library search queries.

Primary: the LLM with prompts/keyword_prompt.md, in batched calls.
Offline fallback (no credentials, or --no-llm): simple word rules.
Results are cached in assets/keywords.json, so re-runs never call the LLM again.
"""

import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from src.content.validator import LLMOutputParseError, parse_llm_output

logger = logging.getLogger(__name__)

PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "keyword_prompt.md"
MEDIA_TYPES = ("video", "image")
ORIENTATIONS = ("landscape", "portrait", "square")
VIDEO_SECTIONS = {"hook", "intro", "story", "recap_quiz", "outro"}
TITLES = {"mr", "mrs", "ms", "miss", "dr", "sir", "uncle", "aunt", "grandpa", "grandma"}

KEYWORD_ITEM_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["scene_id", "media_type", "primary_query", "fallback_queries", "must_have", "avoid", "mood", "orientation"],
    "properties": {
        "scene_id": {"type": "integer"},
        "media_type": {"type": "string", "enum": list(MEDIA_TYPES)},
        "primary_query": {"type": "string"},
        "fallback_queries": {"type": "array", "items": {"type": "string"}},
        "must_have": {"type": "array", "items": {"type": "string"}},
        "avoid": {"type": "array", "items": {"type": "string"}},
        "mood": {"type": "string"},
        "orientation": {"type": "string", "enum": list(ORIENTATIONS)},
    },
}
KEYWORDS_RESPONSE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["scenes"],
    "properties": {"scenes": {"type": "array", "items": KEYWORD_ITEM_SCHEMA}},
}


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def character_name_words(episode: dict) -> set[str]:
    """Lower-case words of character names, without titles ('Mr. Park' -> {'park'})."""
    words = set()
    for character in episode.get("story", {}).get("characters", []):
        for word in re.findall(r"[A-Za-z]+", character.get("name", "")):
            if word.lower() not in TITLES and len(word) > 2:
                words.add(word.lower())
    return words


def validate_plans(plans: list[dict], episode: dict) -> list[str]:
    """Return a list of problems with the keyword plans (empty = OK)."""
    errors = []
    scene_ids = [scene["scene_id"] for scene in episode["scenes"]]
    plan_ids = [plan.get("scene_id") for plan in plans]
    if plan_ids != scene_ids:
        errors.append(f"scene_id values must be exactly {scene_ids} in order, got {plan_ids}")
    names = character_name_words(episode)

    for plan in plans:
        sid = plan.get("scene_id")
        missing = [key for key in KEYWORD_ITEM_SCHEMA["required"] if key not in plan]
        if missing:
            errors.append(f"scene {sid}: missing {', '.join(missing)}")
            continue
        if plan["media_type"] not in MEDIA_TYPES:
            errors.append(f"scene {sid}: media_type must be video or image")
        if plan["orientation"] not in ORIENTATIONS:
            errors.append(f"scene {sid}: orientation must be one of {ORIENTATIONS}")
        queries = [plan["primary_query"], *plan["fallback_queries"]]
        if not plan["fallback_queries"]:
            errors.append(f"scene {sid}: needs at least one fallback query")
        for query in queries:
            count = len(query.split())
            if not 2 <= count <= 4:
                errors.append(f"scene {sid}: query '{query}' has {count} words, needs 2-4")
            used_names = names & {w.lower() for w in re.findall(r"[A-Za-z]+", query)}
            if used_names:
                errors.append(f"scene {sid}: query '{query}' uses character name(s) {sorted(used_names)}")
    return errors


# ---------------------------------------------------------------------------
# Offline fallback
# ---------------------------------------------------------------------------

STOPWORDS = set("""
a an the and or of in on at to with from by for into onto over under above below behind next near
his her their its one two three is are was were be being who that which while as up down out off
very small large tiny big tall short little slightly soft warm cool bright dark dim golden pale deep
late early middle aged young old elderly round neat
""".split())
STYLE_WORDS = set("""
shot close close-up closeup medium wide extreme angle eye-level eye level low high over-the-shoulder
light lighting lit lamp sunlight moonlight daylight sunset morning afternoon evening mood palette
style film animated animation feature rendering render cinematic soft shapes rounded 3d text image
no comedic funny cheerful tense playful mood colors color tones
red orange yellow green blue teal navy pink purple gray grey brown beige cream white black gold
silver mustard aqua lilac pastel earthy chalk
""".split())
SUBJECT_WORDS = (
    "woman", "man", "girl", "boy", "child", "baby", "grandmother", "grandfather", "father", "mother",
    "teacher", "student", "friend", "couple", "family", "people", "parrot", "bird", "dog", "cat",
    "donkey", "horse", "farmer", "travelers", "strangers",
)


def simplify_prompt(visual_prompt: str, episode: dict) -> str:
    """Replace 'Name, <description>' with a generic subject and keep the first clause."""
    text = visual_prompt
    for character in episode.get("story", {}).get("characters", []):
        name, description = character.get("name", ""), character.get("description", "")
        subject = next((w for w in SUBJECT_WORDS if re.search(rf"\b{w}\b", description.lower())), "person")
        text = text.replace(f"{name}, {description}", subject).replace(name, subject)
    return text.split(";")[0]


def content_words(text: str) -> list[str]:
    words = [w.lower() for w in re.findall(r"[A-Za-z]+(?:-[A-Za-z]+)?", text)]
    return [w for w in words if w not in STOPWORDS and w not in STYLE_WORDS and len(w) > 2]


def heuristic_plan(scene: dict, episode: dict) -> dict:
    """Rule-based plan: subject + first concrete words of the main clause."""
    words = list(dict.fromkeys(content_words(simplify_prompt(scene["visual_prompt"], episode))))
    subject = next((w for w in words if w in SUBJECT_WORDS), words[0] if words else "people")
    rest = [w for w in words if w != subject]
    primary = " ".join([subject, *rest[:3]]) if rest else f"{subject} smiling"
    fallbacks = [" ".join([subject, *rest[3:5]]) if len(rest) > 3 else f"{subject} {rest[0] if rest else 'happy'}"]
    if len(rest) > 1:
        fallbacks.append(" ".join(rest[:2]))
    media_type = "video" if scene["section"] in VIDEO_SECTIONS else "image"
    return {
        "scene_id": scene["scene_id"],
        "media_type": media_type,
        "primary_query": primary,
        "fallback_queries": [q for q in dict.fromkeys(fallbacks) if 2 <= len(q.split()) <= 4 and q != primary] or [f"{subject} indoors"],
        "must_have": [subject],
        "avoid": ["text", "logo"],
        "mood": "warm",
        "orientation": "landscape",
    }


# ---------------------------------------------------------------------------
# LLM
# ---------------------------------------------------------------------------


def build_keyword_prompts(scenes: list[dict], episode: dict) -> tuple[str, str]:
    template = PROMPT_PATH.read_text(encoding="utf-8")
    _, _, body = template.partition("<!-- SYSTEM -->")
    system_part, _, user_part = body.partition("<!-- USER -->")
    characters = "\n".join(
        f"- {c['name']}: {c['description']}" for c in episode.get("story", {}).get("characters", [])
    ) or "- (none)"
    scene_lines = json.dumps(
        [
            {"scene_id": s["scene_id"], "section": s["section"], "visual_prompt": s["visual_prompt"], "narration": s["narration"]}
            for s in scenes
        ],
        indent=1,
        ensure_ascii=False,
    )
    user_part = user_part.replace("{{characters}}", characters).replace("{{scenes}}", scene_lines)
    return system_part.strip(), user_part.strip()


def call_keyword_llm(client, model: str, effort: str, system_prompt: str, user_prompt: str) -> str:
    """One small, non-streamed request with a structured-output JSON schema."""
    from src.content.generator import FALLBACK_BETA

    message = client.beta.messages.create(
        model=model,
        max_tokens=16000,
        system=[{"type": "text", "text": system_prompt, "cache_control": {"type": "ephemeral"}}],
        messages=[{"role": "user", "content": user_prompt}],
        output_config={"effort": effort, "format": {"type": "json_schema", "schema": KEYWORDS_RESPONSE_SCHEMA}},
        betas=[FALLBACK_BETA],
        fallbacks="default",
    )
    if message.stop_reason == "refusal":
        raise LLMOutputParseError("The model declined the keyword request.")
    logger.info("Keyword LLM call: input %d tokens, output %d tokens", message.usage.input_tokens, message.usage.output_tokens)
    return "".join(block.text for block in message.content if block.type == "text")


def llm_plans(episode: dict, client, model: str, settings: dict) -> list[dict]:
    """Generate plans in batches; each batch gets one retry with the error list."""
    batch_size = int(settings["keywords"]["batch_size"])
    effort = settings["keywords"]["effort"]
    scenes = episode["scenes"]
    plans: list[dict] = []
    for start in range(0, len(scenes), batch_size):
        batch = scenes[start : start + batch_size]
        batch_episode = {**episode, "scenes": batch}
        system_prompt, user_prompt = build_keyword_prompts(batch, episode)
        errors: list[str] = []
        for attempt in (1, 2):
            prompt = user_prompt if attempt == 1 else (
                user_prompt + "\n\nYour previous answer had these problems; fix them:\n" + "\n".join(f"- {e}" for e in errors)
            )
            try:
                batch_plans = parse_llm_output(call_keyword_llm(client, model, effort, system_prompt, prompt))["scenes"]
            except (LLMOutputParseError, KeyError, TypeError) as error:
                errors = [f"invalid JSON: {error}"]
                continue
            errors = validate_plans(batch_plans, batch_episode)
            if not errors:
                plans.extend(batch_plans)
                break
        else:
            raise LLMOutputParseError("Keyword generation failed: " + "; ".join(errors[:5]))
    return plans


def credentials_available() -> bool:
    return bool(os.getenv("ANTHROPIC_API_KEY") or os.getenv("LLM_API_KEY", "").strip() not in ("", "your-llm-api-key-here")
                or os.getenv("ANTHROPIC_PROFILE") or os.getenv("ANTHROPIC_AUTH_TOKEN"))


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def get_keyword_plans(
    episode: dict,
    cache_path: Path,
    settings: dict,
    *,
    use_llm: bool = True,
    refresh: bool = False,
    client=None,
    model: str | None = None,
) -> list[dict]:
    """Return one plan per scene, from the cache when it matches the episode."""
    scene_ids = [scene["scene_id"] for scene in episode["scenes"]]
    if cache_path.exists() and not refresh:
        cached = json.loads(cache_path.read_text(encoding="utf-8"))
        if [p.get("scene_id") for p in cached.get("scenes", [])] == scene_ids and not validate_plans(cached["scenes"], episode):
            logger.info("Using cached keywords from %s (%s)", cache_path, cached.get("source"))
            return cached["scenes"]
        logger.warning("Cached keywords do not match this episode; generating new ones.")

    plans, source = None, "heuristic"
    if use_llm and (client is not None or credentials_available()):
        from src.content.generator import DEFAULT_MODEL, create_client

        model = model or os.getenv("LLM_MODEL", DEFAULT_MODEL)
        try:
            plans = llm_plans(episode, client or create_client(), model, settings)
            source = f"llm:{model}"
        except Exception as error:  # noqa: BLE001 - any LLM failure falls back to rules
            logger.warning("LLM keyword generation failed (%s); using offline rules instead.", error)
    elif use_llm:
        logger.warning("No LLM credentials found; using offline keyword rules (edit %s to improve them).", cache_path)

    if plans is None:
        plans = [heuristic_plan(scene, episode) for scene in episode["scenes"]]

    from src.automation.workspace import save_json

    save_json(cache_path, {
        "episode": episode["episode"],
        "source": source,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "scenes": plans,
    })
    return plans
