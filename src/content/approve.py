"""Approve a reviewed episode so production can start.

Validates the episode, sets "status": "approved" and puts it into its
workspace (output/episodes/episode_NNN/episode_NNN.json).

CLI:
    python -m src.content.approve output/episodes/episode_001.json
    python -m src.content.approve --episode 1          # file already in the workspace
"""

import argparse
import json
import sys
from pathlib import Path

from src.automation.workspace import Workspace, save_json, workspace_for
from src.content.validator import parse_llm_output, validate_episode


class ApprovalError(RuntimeError):
    pass


def approve_episode(source: Path, episodes_root: Path | None = None, force: bool = False) -> Workspace:
    """Validate `source` and save it, approved, into its workspace."""
    data = parse_llm_output(Path(source).read_text(encoding="utf-8"))
    result = validate_episode(data, data.get("input_words") or [])
    if not result.is_valid:
        raise ApprovalError(
            "Episode is not valid, so it cannot be approved:\n" + "\n".join(f"  - {e}" for e in result.errors)
        )

    workspace = workspace_for(data["episode"], episodes_root)
    target = workspace.episode_json
    same_file = target.exists() and target.resolve() == Path(source).resolve()
    if target.exists() and not same_file and not force:
        existing = json.loads(target.read_text(encoding="utf-8"))
        if existing.get("status") != "draft":
            raise ApprovalError(
                f"{target} already exists with status '{existing.get('status')}'. Use --force to replace it."
            )

    if data["status"] == "assets_ready" and not force:
        raise ApprovalError("Episode already has assets_ready status; use --force to reset it to approved.")
    data["status"] = "approved"
    save_json(target, data)
    return workspace


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Approve a reviewed episode JSON.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("path", nargs="?", type=Path, help="Episode JSON to approve")
    group.add_argument("--episode", type=int, help="Approve the JSON already in this episode's workspace")
    parser.add_argument("--force", action="store_true", help="Replace an approved/assets_ready workspace copy")
    args = parser.parse_args(argv)

    source = args.path or workspace_for(args.episode).episode_json
    try:
        workspace = approve_episode(source, force=args.force)
    except (OSError, ValueError, ApprovalError) as error:
        print(f"Not approved: {error}", file=sys.stderr)
        return 1
    print(f"Approved: {workspace.episode_json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
