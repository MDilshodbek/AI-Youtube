"""Build, validate and save the asset manifest and the YouTube credits text."""

import json
from datetime import datetime, timezone
from pathlib import Path

from jsonschema import Draft202012Validator

from src.assets.providers.base import Candidate
from src.assets.verifier import VerifyResult
from src.content.validator import format_path

SCHEMA_PATH = Path(__file__).resolve().parent / "schemas" / "asset_manifest_schema.json"
PROVIDER_NAMES = {"pexels": "Pexels", "pixabay": "Pixabay"}


def asset_entry(file: str, candidate: Candidate | None, check: VerifyResult, score: float | None) -> dict:
    """Manifest entry for one file. Width/height/duration come from the real file."""
    if candidate is None:  # manual file
        return {
            "file": file, "media_type": check.media_type, "provider": "manual", "asset_id": Path(file).stem,
            "page_url": "", "width": check.width, "height": check.height, "duration": check.duration,
            "author": "", "author_url": "", "licence": "Added manually: check you have the right to use it.",
            "score": None, "verified": check.ok,
        }
    return {
        "file": file, "media_type": candidate.media_type, "provider": candidate.provider,
        "asset_id": candidate.asset_id, "page_url": candidate.page_url,
        "width": check.width or candidate.width, "height": check.height or candidate.height,
        "duration": check.duration if check.duration is not None else candidate.duration,
        "author": candidate.author, "author_url": candidate.author_url, "licence": candidate.licence,
        "query": candidate.query, "score": score, "verified": check.ok,
    }


def credit_lines(scenes: list[dict]) -> list[str]:
    """One line per used provider asset, e.g. 'Video by Jane Doe on Pexels: https://...'."""
    lines = []
    for scene in scenes:
        asset = scene.get("primary")
        if not asset or asset["provider"] == "manual":
            continue
        kind = "Video" if asset["media_type"] == "video" else "Photo"
        site = PROVIDER_NAMES.get(asset["provider"], asset["provider"])
        line = f"{kind} by {asset['author']} on {site}: {asset['page_url']}"
        if line not in lines:
            lines.append(line)
    return lines


def build_manifest(episode_number: int, keywords_source: str, scenes: list[dict]) -> dict:
    status = "complete" if all(s["status"] != "missing" for s in scenes) else "incomplete"
    return {
        "episode": episode_number,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "status": status,
        "keywords_source": keywords_source,
        "scenes": scenes,
        "credits": credit_lines(scenes),
    }


def validate_manifest(manifest: dict) -> list[str]:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    return [f"{format_path(e.absolute_path)}: {e.message}" for e in Draft202012Validator(schema).iter_errors(manifest)]


def credits_text(manifest: dict) -> str:
    """Text block for the YouTube description (Pexels/Pixabay API guidelines ask for credit)."""
    if not manifest["credits"]:
        return ""
    return "Stock footage and photos from Pexels and Pixabay:\n" + "\n".join(manifest["credits"]) + "\n"
