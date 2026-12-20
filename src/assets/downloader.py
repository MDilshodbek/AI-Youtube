"""Download a file safely: stream to a .part file, enforce a size limit, retry, then rename."""

import logging
import time
from pathlib import Path
from typing import Callable

import requests

from src.assets.providers.base import USER_AGENT

logger = logging.getLogger(__name__)


class DownloadError(RuntimeError):
    pass


def download_file(
    url: str,
    destination: Path,
    settings: dict,
    session: requests.Session | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> Path:
    """Download `url` to `destination`. An existing non-empty file is kept (no re-download)."""
    destination = Path(destination)
    if destination.exists() and destination.stat().st_size > 0:
        logger.info("Already downloaded: %s", destination.name)
        return destination

    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(destination.name + ".part")
    max_bytes = int(settings["download"]["max_file_mb"]) * 1024 * 1024
    chunk_size = int(settings["download"]["chunk_kb"]) * 1024
    http = settings["http"]
    session = session or requests.Session()
    attempts = int(http["max_retries"]) + 1
    problem = ""

    for attempt in range(1, attempts + 1):
        try:
            with session.get(url, stream=True, timeout=http["timeout_seconds"], headers={"User-Agent": USER_AGENT}) as response:
                if response.status_code in (429,) or response.status_code >= 500:
                    problem = f"HTTP {response.status_code}"
                elif not response.ok:
                    raise DownloadError(f"HTTP {response.status_code} for {destination.name}")
                else:
                    written = 0
                    with partial.open("wb") as handle:
                        for chunk in response.iter_content(chunk_size):
                            written += len(chunk)
                            if written > max_bytes:
                                raise DownloadError(f"{destination.name} is larger than {settings['download']['max_file_mb']} MB")
                            handle.write(chunk)
                    if written == 0:
                        raise DownloadError(f"{destination.name}: empty download")
                    partial.replace(destination)
                    return destination
        except (requests.Timeout, requests.ConnectionError) as error:
            problem = type(error).__name__
        except DownloadError:
            partial.unlink(missing_ok=True)
            raise

        partial.unlink(missing_ok=True)
        if attempt < attempts:
            wait = min(float(http["backoff_seconds"]) * 2 ** (attempt - 1), float(http["max_wait_seconds"]))
            logger.warning("Download of %s failed (%s); retrying in %.0f s", destination.name, problem, wait)
            sleep(wait)

    raise DownloadError(f"Could not download {destination.name}: {problem}")
