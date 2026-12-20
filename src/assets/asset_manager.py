"""Collect visual assets for an approved episode (Phase 3 orchestrator).

approved episode → keywords → search Pexels + Pixabay → rank → download best + backups
→ verify → assets/ folders → asset_manifest.json (+ credits.txt)

Files in assets/manual/ named scene_01.* (or scene_01_<anything>.*) override a scene.

CLI:
    python -m src.assets.asset_manager --episode 1
    python -m src.assets.asset_manager --episode 1 --offline --allow-missing   # no API calls
"""

import argparse
import json
import logging
import os
import sys
from pathlib import Path

import requests

from src.assets.downloader import DownloadError, download_file
from src.assets.keyword_generator import get_keyword_plans
from src.assets.manifest import asset_entry, build_manifest, credits_text, validate_manifest
from src.assets.providers.base import BaseProvider, Candidate, ProviderAuthError, ProviderError, SearchCache
from src.assets.providers.pexels import PexelsProvider
from src.assets.providers.pixabay import PixabayProvider
from src.assets.ranker import ScoredCandidate, rank_candidates
from src.assets.verifier import media_type_for, verify_media
from src.automation.workspace import Workspace, load_episode, relative_to_workspace, save_json, workspace_for
from src.content.validator import validate_episode
from src.settings import PROJECT_ROOT, configure_logging, load_config, load_env

logger = logging.getLogger(__name__)

PROVIDER_CLASSES = {"pexels": PexelsProvider, "pixabay": PixabayProvider}


class AssetError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------


def check_episode_ready(episode: dict, force: bool) -> None:
    """Only approved, valid episodes may be processed."""
    status = episode.get("status")
    allowed = {"approved", "assets_ready"} if force else {"approved"}
    if status not in allowed:
        hint = " (use --force to collect assets again)" if status == "assets_ready" else \
            ". Review it, then run: python -m src.content.approve --episode N"
        raise AssetError(f"Episode {episode.get('episode')} has status '{status}', not 'approved'{hint}")
    result = validate_episode(episode, episode.get("input_words") or [])
    if not result.is_valid:
        raise AssetError("Episode JSON is not valid:\n" + "\n".join(f"  - {e}" for e in result.errors[:20]))


def build_providers(settings: dict, session: requests.Session | None = None) -> list[BaseProvider]:
    """Create a provider for every enabled provider with an API key."""
    cache = SearchCache(PROJECT_ROOT / settings["cache"]["directory"], settings["cache"]["ttl_hours"])
    providers = []
    for name, cls in PROVIDER_CLASSES.items():
        if not settings["providers"].get(name, {}).get("enabled", True):
            continue
        key = os.getenv(f"{name.upper()}_API_KEY", "").strip()
        if not key or key.startswith("your-"):
            logger.warning("%s_API_KEY is not set; skipping %s.", name.upper(), name)
            continue
        providers.append(cls(key, settings, cache=cache, session=session))
    if not providers:
        raise AssetError(
            "No stock provider is available: set PEXELS_API_KEY and/or PIXABAY_API_KEY in .env, "
            "or run with --offline to use only files in assets/manual/."
        )
    return providers


def find_manual_file(workspace: Workspace, scene_id: int) -> Path | None:
    """A file in assets/manual/ named scene_01.ext or scene_01_<anything>.ext."""
    if not workspace.manual_dir.exists():
        return None
    prefix = f"scene_{scene_id:02d}"
    for path in sorted(workspace.manual_dir.iterdir()):
        if (path.stem == prefix or path.stem.startswith(prefix + "_")) and media_type_for(path):
            return path
    return None


# ---------------------------------------------------------------------------
# Per scene
# ---------------------------------------------------------------------------


def search_candidates(plan: dict, providers: list[BaseProvider], settings: dict) -> tuple[list[Candidate], list[str]]:
    """Run the primary query, then fallbacks, until there are enough candidates."""
    search = settings["search"]
    queries = [plan["primary_query"], *plan["fallback_queries"]][: search["max_queries_per_scene"]]
    media_types = [plan["media_type"]]
    if plan["media_type"] == "video" and search.get("image_fallback_for_video"):
        media_types.append("image")

    candidates: list[Candidate] = []
    tried: list[str] = []
    for media_type in media_types:
        for query in queries:
            tried.append(f"{media_type}: {query}")
            for provider in providers:
                try:
                    candidates += provider.search(query, media_type, plan.get("orientation", "landscape"), search["per_page"])
                except ProviderAuthError:
                    raise
                except ProviderError as error:
                    logger.warning("Scene %s: %s", plan["scene_id"], error)
            if len(candidates) >= search["enough_candidates"]:
                return candidates, tried
        if candidates:  # only fall back to images if no video was found at all
            break
    return candidates, tried


def file_name(scene_id: int, candidate: Candidate, backup_number: int = 0) -> str:
    alt = f"_alt{backup_number}" if backup_number else ""
    return f"scene_{scene_id:02d}{alt}_{candidate.provider}_{candidate.asset_id}.{candidate.file_extension}"


def download_and_verify(
    ranked: list[ScoredCandidate], workspace: Workspace, scene_id: int, settings: dict, session
) -> tuple[dict | None, list[dict]]:
    """Download the best verified candidate as primary, then N backups."""
    backups_wanted = int(settings["download"]["backups_per_scene"])
    primary, backups = None, []
    max_attempts = 1 + backups_wanted + 3  # a few spares for broken downloads

    for scored in ranked[:max_attempts]:
        candidate = scored.candidate
        if primary is None:
            folder = workspace.videos_dir if candidate.media_type == "video" else workspace.images_dir
            target = folder / file_name(scene_id, candidate)
        else:
            target = workspace.backups_dir / file_name(scene_id, candidate, len(backups) + 1)
        try:
            download_file(candidate.download_url, target, settings, session=session)
        except DownloadError as error:
            logger.warning("Scene %d: %s", scene_id, error)
            continue
        check = verify_media(target, settings["media"])
        if not check.ok:
            logger.warning("Scene %d: %s failed verification (%s); trying the next one.", scene_id, target.name, check.error)
            target.unlink(missing_ok=True)
            continue
        entry = asset_entry(relative_to_workspace(workspace, target), candidate, check, scored.score)
        if primary is None:
            primary = entry
        else:
            backups.append(entry)
        if len(backups) >= backups_wanted:
            break
    return primary, backups


def process_scene(
    scene: dict, plan: dict, providers: list[BaseProvider], workspace: Workspace,
    settings: dict, used: set[str], session,
) -> dict:
    """Return the manifest entry for one scene."""
    entry = {
        "scene_id": scene["scene_id"], "section": scene["section"], "duration_seconds": scene["duration_seconds"],
        "requested_media_type": plan["media_type"], "queries_tried": [], "status": "missing",
        "primary": None, "backups": [],
    }

    manual = find_manual_file(workspace, scene["scene_id"])
    if manual:
        check = verify_media(manual, settings["media"])
        if check.ok:
            entry.update(status="manual", primary=asset_entry(relative_to_workspace(workspace, manual), None, check, None))
            logger.info("Scene %d: using manual file %s", scene["scene_id"], manual.name)
            return entry
        logger.warning("Scene %d: manual file %s is not usable (%s)", scene["scene_id"], manual.name, check.error)

    if not providers:
        entry["note"] = "offline run: add a file to assets/manual/ or run with API keys"
        return entry

    candidates, entry["queries_tried"] = search_candidates(plan, providers, settings)
    ranked = rank_candidates(candidates, plan, scene["duration_seconds"], settings, used)
    logger.info("Scene %d: %d candidates, %d usable", scene["scene_id"], len(candidates), len(ranked))
    primary, backups = download_and_verify(ranked, workspace, scene["scene_id"], settings, session)
    if primary:
        entry.update(status="found", primary=primary, backups=backups)
        used.add(f"{primary['provider']}:{primary['asset_id']}")
    else:
        entry["note"] = "no usable result; add a file to assets/manual/ to fix"
    return entry


# ---------------------------------------------------------------------------
# Episode
# ---------------------------------------------------------------------------


def collect_assets(
    episode_number: int,
    *,
    offline: bool = False,
    use_llm: bool = True,
    refresh_keywords: bool = False,
    allow_missing: bool = False,
    force: bool = False,
    providers: list[BaseProvider] | None = None,
    episodes_root: Path | None = None,
    session: requests.Session | None = None,
    llm_client=None,
) -> dict:
    """Collect assets for every scene and write the manifest. Returns the manifest."""
    settings = load_config("assets")
    workspace = workspace_for(episode_number, episodes_root)
    episode = load_episode(workspace)
    check_episode_ready(episode, force)

    for folder in (workspace.videos_dir, workspace.images_dir, workspace.backups_dir, workspace.manual_dir):
        folder.mkdir(parents=True, exist_ok=True)

    session = session or requests.Session()
    if providers is None:
        providers = [] if offline else build_providers(settings, session)

    plans = get_keyword_plans(
        episode, workspace.keywords_json, settings, use_llm=use_llm, refresh=refresh_keywords, client=llm_client
    )
    plans_by_id = {plan["scene_id"]: plan for plan in plans}
    keywords_source = json.loads(workspace.keywords_json.read_text(encoding="utf-8")).get("source", "unknown")

    used: set[str] = set()
    scenes = []
    for scene in episode["scenes"]:
        try:
            scenes.append(process_scene(scene, plans_by_id[scene["scene_id"]], providers, workspace, settings, used, session))
        except ProviderAuthError as error:
            raise AssetError(str(error)) from error

    manifest = build_manifest(episode_number, keywords_source, scenes)
    problems = validate_manifest(manifest)
    if problems:
        raise AssetError("Generated manifest is invalid (bug):\n" + "\n".join(problems))
    save_json(workspace.manifest_json, manifest)
    workspace.credits_txt.write_text(credits_text(manifest), encoding="utf-8")

    missing = [s["scene_id"] for s in scenes if s["status"] == "missing"]
    if missing:
        logger.warning("Scenes without assets: %s (a placeholder card will be used)", missing)
    if not missing or allow_missing:
        episode["status"] = "assets_ready"
        save_json(workspace.episode_json, episode)
    else:
        raise AssetError(
            f"{len(missing)} scene(s) have no asset: {missing}. Add files to {workspace.manual_dir} "
            "and run again, or use --allow-missing to continue with placeholder cards."
        )
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Collect stock visual assets for an approved episode.")
    parser.add_argument("--episode", type=int, required=True)
    parser.add_argument("--offline", action="store_true", help="No provider API calls; use only assets/manual/")
    parser.add_argument("--no-llm", action="store_true", help="Use offline keyword rules instead of the LLM")
    parser.add_argument("--refresh-keywords", action="store_true", help="Ignore cached keywords.json")
    parser.add_argument("--allow-missing", action="store_true", help="Mark assets_ready even if scenes are missing")
    parser.add_argument("--force", action="store_true", help="Run again on an assets_ready episode")
    args = parser.parse_args(argv)

    load_env()
    configure_logging("assets")
    try:
        manifest = collect_assets(
            args.episode, offline=args.offline, use_llm=not args.no_llm, refresh_keywords=args.refresh_keywords,
            allow_missing=args.allow_missing, force=args.force,
        )
    except (AssetError, FileNotFoundError, ValueError) as error:
        logger.error("%s", error)
        return 1
    counts = {status: sum(s["status"] == status for s in manifest["scenes"]) for status in ("found", "manual", "missing")}
    print(f"Assets for episode {args.episode}: {counts} -> {workspace_for(args.episode).manifest_json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
