"""Shared project settings: paths, YAML config, .env loading and logging."""

import logging
import os
from functools import cache
from pathlib import Path

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = PROJECT_ROOT / "config"
LOGS_DIR = PROJECT_ROOT / "logs"


@cache
def load_config(name: str) -> dict:
    """Load config/<name>.yaml as a dict (cached)."""
    path = CONFIG_DIR / f"{name}.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a YAML mapping at the top level.")
    return data


def load_env() -> None:
    """Load .env from the project root, if present. Existing variables win."""
    from dotenv import load_dotenv

    load_dotenv(PROJECT_ROOT / ".env")


def configure_logging(log_name: str) -> None:
    """Log to the console (stderr) and logs/<log_name>.log at LOG_LEVEL."""
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(LOGS_DIR / f"{log_name}.log", encoding="utf-8"),
        ],
        force=True,
    )
