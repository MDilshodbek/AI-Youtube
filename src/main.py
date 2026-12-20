"""Command-line entry point.

Run from the project root:

    python -m src.main new-episode 1
"""

import argparse
import sys

from src.automation.episodes import create_episode


def build_parser() -> argparse.ArgumentParser:
    """Define the available commands."""
    parser = argparse.ArgumentParser(description="AI YouTube production tools")
    commands = parser.add_subparsers(dest="command", required=True)

    new_episode = commands.add_parser("new-episode", help="Create a new episode folder")
    new_episode.add_argument("number", type=int, help="Episode number, e.g. 1 -> day-001")

    return parser


def main(argv: list[str] | None = None) -> int:
    """Parse arguments, run the requested command and return an exit code."""
    args = build_parser().parse_args(argv)

    if args.command == "new-episode":
        try:
            episode_path = create_episode(args.number)
        except FileExistsError as error:
            print(f"Episode already exists, nothing changed: {error.filename}", file=sys.stderr)
            return 1
        except ValueError as error:
            print(f"Error: {error}", file=sys.stderr)
            return 1
        print(f"Created episode: {episode_path}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
