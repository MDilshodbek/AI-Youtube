"""Score and rank stock candidates for a scene. Weights come from config/assets.yaml."""

import re
from dataclasses import dataclass, field

from src.assets.providers.base import Candidate

TARGET_ASPECT = 16 / 9
TOKEN = re.compile(r"[a-z]+")


@dataclass
class ScoredCandidate:
    candidate: Candidate
    score: float
    parts: dict[str, float] = field(default_factory=dict)


def tokens(text: str) -> set[str]:
    return set(TOKEN.findall(text.lower()))


def term_found(term: str, words: set[str]) -> bool:
    """A term counts as found if every word in it has a match sharing its first
    5 letters (so 'sleeping' matches 'sleep' and 'offices' matches 'office')."""
    parts = TOKEN.findall(term.lower())
    return bool(parts) and all(any(w[:5] == p[:5] for w in words) for p in parts)


def is_too_small(candidate: Candidate, media: dict) -> bool:
    long_side, short_side = max(candidate.width, candidate.height), min(candidate.width, candidate.height)
    if candidate.media_type == "video":
        return long_side < media["min_video_width"] or short_side < media["min_video_height"]
    return long_side < media["min_image_width"] or short_side < media["min_image_height"]


def score_candidate(
    candidate: Candidate, plan: dict, scene_duration: float, ranking: dict, media: dict, used: set[str]
) -> ScoredCandidate | None:
    """Return a ScoredCandidate, or None if the candidate is unusable."""
    if is_too_small(candidate, media):
        return None

    weights, penalties = ranking["weights"], ranking["penalties"]
    words = tokens(candidate.searchable_text())
    parts: dict[str, float] = {}

    # 1. Requested media type (an image for a video scene still works with Ken Burns).
    parts["media_type"] = 1.0 if candidate.media_type == plan["media_type"] else 0.3

    # 2. Orientation: how close the aspect ratio is to 16:9 (landscape plans).
    aspect = candidate.width / candidate.height
    if plan.get("orientation", "landscape") == "landscape":
        parts["orientation"] = max(0.0, 1 - abs(aspect - TARGET_ASPECT) / TARGET_ASPECT)
    else:
        parts["orientation"] = 1.0 if aspect < 1 else 0.0

    # 3. Resolution: share of 1920x1080 pixels reached (capped at 1).
    parts["resolution"] = min(1.0, candidate.width * candidate.height / (media["target_width"] * media["target_height"]))

    # 4. Duration: a video shorter than the scene has to loop.
    if candidate.media_type == "video":
        parts["duration"] = min(1.0, (candidate.duration or 0) / max(scene_duration, 1))
    else:
        parts["duration"] = 0.7

    # 5. Keywords: must_have terms and query words found in tags/description.
    terms = list(plan.get("must_have") or []) + TOKEN.findall(candidate.query.lower() or plan["primary_query"].lower())
    terms = list(dict.fromkeys(terms))
    parts["keywords"] = sum(term_found(t, words) for t in terms) / len(terms) if terms else 0.0

    # 6. Provider preference.
    parts["provider"] = ranking["provider_preference"].get(candidate.provider, 0.5)

    score = sum(weights[name] * value for name, value in parts.items())

    avoid_terms = set(plan.get("avoid") or []) | set(ranking.get("always_avoid") or [])
    avoid_hits = sum(term_found(term, words) for term in avoid_terms)
    if avoid_hits:
        parts["avoid_penalty"] = -penalties["avoid_term"] * avoid_hits
        score += parts["avoid_penalty"]
    if candidate.key in used:
        parts["reused_penalty"] = -penalties["reused"]
        score += parts["reused_penalty"]

    return ScoredCandidate(candidate, round(score, 3), {k: round(v, 3) for k, v in parts.items()})


def rank_candidates(
    candidates: list[Candidate], plan: dict, scene_duration: float, settings: dict, used: set[str] | None = None
) -> list[ScoredCandidate]:
    """Best first; drops duplicates, unusable candidates and scores below min_score."""
    ranking, media = settings["ranking"], settings["media"]
    seen: set[str] = set()
    scored = []
    for candidate in candidates:
        if candidate.key in seen:
            continue
        seen.add(candidate.key)
        result = score_candidate(candidate, plan, scene_duration, ranking, media, used or set())
        if result and result.score >= ranking["min_score"]:
            scored.append(result)
    return sorted(scored, key=lambda s: s.score, reverse=True)
