"""One command per production stage, for n8n (Execute Command nodes) or a terminal.

Every stage prints exactly one JSON line to stdout, e.g.
    {"ok": true, "stage": "voice", "episode": 3, ...}
and exits with code 0. On failure it prints {"ok": false, "error": "..."} and
exits with code 1, so n8n stops the workflow and shows the error. Logs go to
stderr and to logs/pipeline.log.

Stages, in order:
    new --words "Exhausted, Awkward, Generous, Whisper, Stubborn"   -> creates the next episode folder
    content   --episode N      LLM API, or a pasted answer in llm_response.txt (manual ChatGPT/Claude step)
    validate  --episode N [--approve]
    assets    --episode N [--offline] [--allow-missing]
    voice     --episode N
    subtitles --episode N
    assemble  --episode N [--music FILE]
    check     --episode N      output checks + qc_report.md
    shorts    --episode N
    notify    --episode N
    run --words "..." [--approve] [--offline]   all stages in one go

Example:
    python -m src.automation.pipeline new --words "Exhausted, Awkward, Generous, Whisper, Stubborn"
"""

import argparse
import json
import logging
import re
import sys
import traceback
from datetime import datetime, timezone
from pathlib import Path

from src.automation.workspace import create_new_workspace, load_episode, save_json, workspace_for
from src.settings import LOGS_DIR, configure_logging, load_env

logger = logging.getLogger("pipeline")


class StageError(RuntimeError):
    """A stage failed in an expected way; the message is shown to the user."""


# ---------------------------------------------------------------------------
# Stages. Each returns a dict that is merged into the JSON output line.
# ---------------------------------------------------------------------------


def parse_words(text: str) -> list[str]:
    from src.content.generator import clean_input_words

    words = [w for w in re.split(r"[,\n;]+|\s{2,}", text) if w.strip()]
    if len(words) == 1:  # "A B C D E" with single spaces
        words = words[0].split()
    return clean_input_words(words)


def stage_new(args) -> dict:
    words = parse_words(args.words)
    workspace = create_new_workspace(args.episodes_root)
    save_json(workspace.request_json, {
        "episode": workspace.episode_number,
        "words": words,
        "level": args.level,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    })
    return {"episode": workspace.episode_number, "words": words, "workspace": str(workspace.root)}


def stage_content(args) -> dict:
    from src.content.generator import (
        apply_known_fields, build_prompts, generate_episode,
    )
    from src.content.validator import LLMOutputParseError, parse_llm_output, validate_episode
    from src.assets.keyword_generator import credentials_available

    workspace = workspace_for(args.episode, args.episodes_root)
    request = json.loads(workspace.request_json.read_text(encoding="utf-8"))
    words, level = request["words"], request.get("level", "B1-B2")

    if workspace.episode_json.exists():
        return {"source": "existing", "file": str(workspace.episode_json)}

    if workspace.llm_response.exists():
        # Manual step: an answer pasted from ChatGPT or claude.ai.
        try:
            data = parse_llm_output(workspace.llm_response.read_text(encoding="utf-8"))
        except LLMOutputParseError as error:
            raise StageError(f"llm_response.txt is not valid JSON: {error}") from error
        apply_known_fields(data, words, args.episode, level)
        result = validate_episode(data, words)
        if not result.is_valid:
            raise StageError("Pasted lesson is invalid:\n" + "\n".join(f"- {e}" for e in result.errors[:25]))
        save_json(workspace.episode_json, data)
        return {"source": "manual", "file": str(workspace.episode_json), "warnings": result.warnings}

    if credentials_available() and not args.manual:
        generate_episode(words, args.episode, level, output_dir=workspace.root)
        return {"source": "llm", "file": str(workspace.episode_json)}

    system_prompt, user_prompt = build_prompts(words, args.episode, level)
    workspace.llm_prompt.write_text(f"{system_prompt}\n\n---\n\n{user_prompt}\n", encoding="utf-8")
    raise StageError(
        f"Manual step needed: paste {workspace.llm_prompt} into ChatGPT or claude.ai, save the JSON answer as "
        f"{workspace.llm_response}, then run this stage again."
    )


def stage_validate(args) -> dict:
    from src.content.approve import approve_episode
    from src.content.validator import validate_episode

    workspace = workspace_for(args.episode, args.episodes_root)
    episode = load_episode(workspace)
    result = validate_episode(episode, episode.get("input_words") or [])
    if not result.is_valid:
        raise StageError("Episode JSON is invalid:\n" + "\n".join(f"- {e}" for e in result.errors[:25]))
    if args.approve and episode["status"] == "draft":
        approve_episode(workspace.episode_json, args.episodes_root)
        episode = load_episode(workspace)
    if episode["status"] == "draft":
        raise StageError(
            f"Episode {args.episode} is valid but waiting for review. Read {workspace.episode_json}, then run: "
            f"python -m src.content.approve --episode {args.episode}"
        )
    return {"status": episode["status"], "warnings": result.warnings}


def stage_assets(args) -> dict:
    from src.assets.asset_manager import collect_assets

    episode = load_episode(workspace_for(args.episode, args.episodes_root))
    manifest = collect_assets(
        args.episode, offline=args.offline, allow_missing=args.allow_missing,
        force=episode.get("status") == "assets_ready", episodes_root=args.episodes_root,
    )
    counts = {k: sum(s["status"] == k for s in manifest["scenes"]) for k in ("found", "manual", "missing")}
    return {"assets": counts, "manifest_status": manifest["status"]}


def stage_voice(args) -> dict:
    from src.audio.voice import generate_voice

    timeline = generate_voice(args.episode, args.episodes_root)
    return {"narration_seconds": timeline["total_seconds"], "scenes": len(timeline["scenes"])}


def stage_subtitles(args) -> dict:
    from src.subtitles.srt import check_subtitles, generate_subtitles

    path = generate_subtitles(args.episode, args.episodes_root)
    errors = check_subtitles(args.episode, args.episodes_root)
    if errors:
        raise StageError("Subtitle checks failed:\n" + "\n".join(f"- {e}" for e in errors[:20]))
    return {"srt": str(path)}


def stage_assemble(args) -> dict:
    from src.video.assemble import assemble_video

    return {"video": str(assemble_video(args.episode, args.episodes_root, music_file=args.music))}


def stage_check(args) -> dict:
    from src.automation.quality_check import write_qc_report
    from src.video.check_output import check_video

    report = check_video(args.episode, args.episodes_root)
    qc = write_qc_report(args.episode, args.episodes_root)
    failed = [r["check"] for r in report["checks"] if not r["passed"]]
    if failed:
        raise StageError(f"Output checks failed: {', '.join(failed)} (see {qc['path']})")
    return {"output_checks": "passed", "qc_report": qc["path"], "qc_automated_passed": qc["automated_passed"]}


def stage_shorts(args) -> dict:
    from src.video.shorts import make_all_shorts

    result = make_all_shorts(args.episode, args.episodes_root)
    if not result["passed"]:
        raise StageError("Shorts checks failed: " + "; ".join(result["errors"][:10]))
    return {"shorts": result["files"]}


def stage_notify(args) -> dict:
    """Write a completion summary. Replace with an Email/Telegram node in n8n if you like."""
    workspace = workspace_for(args.episode, args.episodes_root)
    episode = load_episode(workspace)
    check = json.loads(workspace.output_check_json.read_text(encoding="utf-8")) if workspace.output_check_json.exists() else None
    if not workspace.final_video.exists() or not check or not all(c["passed"] for c in check["checks"]):
        raise StageError(f"Episode {args.episode} is not finished: the video is missing or its output checks failed.")
    message = (
        f"Episode {args.episode} is ready: {episode['youtube_metadata']['title']}\n"
        f"  Video: {workspace.final_video}\n  QC checklist: {workspace.qc_report}\n  Shorts: {workspace.shorts_dir}"
    )
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    with (LOGS_DIR / "notifications.log").open("a", encoding="utf-8") as log:
        log.write(f"{datetime.now().isoformat(timespec='seconds')} {message}\n")
    return {"message": message}


STAGES = {
    "new": stage_new, "content": stage_content, "validate": stage_validate, "assets": stage_assets,
    "voice": stage_voice, "subtitles": stage_subtitles, "assemble": stage_assemble, "check": stage_check,
    "shorts": stage_shorts, "notify": stage_notify,
}
RUN_ORDER = ["content", "validate", "assets", "voice", "subtitles", "assemble", "check", "shorts", "notify"]


def stage_run(args) -> dict:
    """All stages in order; stops at the first failure."""
    result = stage_new(args)
    args.episode = result["episode"]
    done = ["new"]
    for name in RUN_ORDER:
        logger.info("=== Stage %s (episode %d) ===", name, args.episode)
        try:
            STAGES[name](args)
        except Exception as error:
            raise StageError(f"stage '{name}' failed after {done}: {error}") from error
        done.append(name)
    return {"episode": args.episode, "stages": done}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="AI YouTube production pipeline stages.")
    sub = parser.add_subparsers(dest="stage", required=True)
    for name in [*STAGES, "run"]:
        p = sub.add_parser(name)
        p.add_argument("--episodes-root", type=Path, default=None, help=argparse.SUPPRESS)
        if name in ("new", "run"):
            p.add_argument("--words", required=True, help='Five words, e.g. "Exhausted, Awkward, Generous, Whisper, Stubborn"')
            p.add_argument("--level", default="B1-B2")
        else:
            p.add_argument("--episode", type=int, required=True)
        if name in ("content", "run"):
            p.add_argument("--manual", action="store_true", help="Always use the manual ChatGPT/Claude step")
        if name in ("validate", "run"):
            p.add_argument("--approve", action="store_true", help="Approve automatically if valid (skips human review)")
        if name in ("assets", "run"):
            p.add_argument("--offline", action="store_true", help="No stock API calls; manual assets only")
            p.add_argument("--allow-missing", action="store_true", help="Use placeholder cards for scenes without assets")
        if name in ("assemble", "run"):
            p.add_argument("--music", type=Path, default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    load_env()
    configure_logging("pipeline")
    handler = STAGES.get(args.stage, stage_run)
    try:
        result = handler(args)
        output = {"ok": True, "stage": args.stage, "episode": getattr(args, "episode", None), **result}
        code = 0
    except Exception as error:  # noqa: BLE001 - every failure becomes a clear JSON error for n8n
        expected = isinstance(error, (StageError, FileNotFoundError, ValueError))
        logger.error("Stage '%s' failed: %s", args.stage, error)
        if not expected:
            logger.error("%s", traceback.format_exc())
        output = {"ok": False, "stage": args.stage, "episode": getattr(args, "episode", None), "error": str(error)}
        code = 1
    print(json.dumps(output, ensure_ascii=False, default=str))
    if code:
        print(f"ERROR in stage '{args.stage}': {output['error']}", file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
