"""Common provider interface: Candidate, HTTP with retries/rate limits, and a disk cache."""

import hashlib
import json
import logging
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

import requests

logger = logging.getLogger(__name__)

USER_AGENT = "AI-YouTube-asset-manager/1.0"


class ProviderError(RuntimeError):
    """A provider request failed."""


class ProviderAuthError(ProviderError):
    """The API key is missing or invalid. Not retried: fail fast."""


@dataclass
class Candidate:
    provider: str
    asset_id: str
    media_type: str          # "video" | "image"
    page_url: str
    download_url: str
    width: int
    height: int
    duration: float | None   # seconds, videos only
    author: str
    author_url: str
    licence: str
    tags: list[str] = field(default_factory=list)
    description: str = ""
    file_extension: str = "mp4"
    query: str = ""

    @property
    def key(self) -> str:
        return f"{self.provider}:{self.asset_id}"

    def searchable_text(self) -> str:
        return " ".join([*self.tags, self.description]).lower()

    def to_dict(self) -> dict:
        return asdict(self)


class SearchCache:
    """Caches API responses on disk as JSON, keyed by provider + endpoint + params."""

    def __init__(self, directory: Path, ttl_hours: float):
        self.directory = Path(directory)
        self.ttl_seconds = ttl_hours * 3600

    def _path(self, provider: str, url: str, params: dict) -> Path:
        key = json.dumps({"url": url, "params": params}, sort_keys=True)
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
        return self.directory / provider / f"{digest}.json"

    def get(self, provider: str, url: str, params: dict) -> dict | None:
        path = self._path(provider, url, params)
        if not path.exists() or time.time() - path.stat().st_mtime > self.ttl_seconds:
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def set(self, provider: str, url: str, params: dict, data: dict) -> None:
        path = self._path(provider, url, params)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")


def pick_rendition(
    renditions: list[tuple[int, int, str]], media: dict, landscape: bool = True
) -> tuple[int, int, str] | None:
    """Pick the best (width, height, url): 1920x1080 if present, else the closest
    rendition between the minimum (1280x720) and max_video_width (no 4K)."""
    target_w, target_h = media["target_width"], media["target_height"]
    usable = []
    for width, height, url in renditions:
        if not url or not width or not height:
            continue
        long_side, short_side = max(width, height), min(width, height)
        if long_side > media["max_video_width"]:
            continue
        if long_side < media["min_video_width"] or short_side < media["min_video_height"]:
            continue
        if landscape and height > width:
            continue
        usable.append((abs(long_side - target_w) + abs(short_side - target_h), width, height, url))
    if not usable:
        return None
    _, width, height, url = min(usable)
    return width, height, url


class BaseProvider:
    """Shared HTTP logic. Subclasses implement search() and _auth()."""

    name = "base"
    licence = ""

    def __init__(
        self,
        api_key: str,
        settings: dict,
        cache: SearchCache | None = None,
        session: requests.Session | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        if not api_key:
            raise ProviderAuthError(f"{self.name}: API key is missing. Set it in .env.")
        self.api_key = api_key
        self.settings = settings
        self.media = settings["media"]
        self.http = settings["http"]
        self.cache = cache
        self.session = session or requests.Session()
        self.session.headers.setdefault("User-Agent", USER_AGENT)
        self.sleep = sleep

    # --- to implement -------------------------------------------------------

    def search(self, query: str, media_type: str, orientation: str, per_page: int) -> list[Candidate]:
        raise NotImplementedError

    def _auth(self) -> tuple[dict, dict]:
        """Return (headers, params) that carry the API key."""
        raise NotImplementedError

    def _is_auth_failure(self, response: requests.Response) -> bool:
        return response.status_code in (401, 403)

    def _rate_limit_wait(self, response: requests.Response) -> float | None:
        """Seconds to wait after a 429, from the provider's headers (None = unknown)."""
        value = response.headers.get("Retry-After")
        return float(value) if value and value.replace(".", "", 1).isdigit() else None

    # --- shared ---------------------------------------------------------------

    def redact(self, text: str) -> str:
        """Remove the API key from any text before it is logged or raised."""
        return str(text).replace(self.api_key, "***") if self.api_key else str(text)

    def get_json(self, url: str, params: dict) -> dict:
        """GET with caching, retries, exponential backoff and rate-limit handling.

        `params` must not contain the API key: it is added here and is never part
        of the cache key or of log messages.
        """
        if self.cache:
            cached = self.cache.get(self.name, url, params)
            if cached is not None:
                logger.debug("%s cache hit: %s", self.name, params)
                return cached

        headers, auth_params = self._auth()
        backoff = float(self.http["backoff_seconds"])
        attempts = int(self.http["max_retries"]) + 1
        last_problem = "no attempt made"

        for attempt in range(1, attempts + 1):
            try:
                response = self.session.get(
                    url, params={**params, **auth_params}, headers=headers, timeout=self.http["timeout_seconds"]
                )
            except (requests.Timeout, requests.ConnectionError) as error:
                last_problem = self.redact(f"{type(error).__name__}: {error}")
                wait = backoff * 2 ** (attempt - 1)
            else:
                if response.ok:
                    data = response.json()
                    if self.cache:
                        self.cache.set(self.name, url, params, data)
                    return data
                if self._is_auth_failure(response):
                    raise ProviderAuthError(
                        f"{self.name}: the API key was rejected (HTTP {response.status_code}). "
                        f"Check {self.name.upper()}_API_KEY in .env."
                    )
                if response.status_code == 429:
                    wait = self._rate_limit_wait(response) or backoff * 2 ** attempt
                    last_problem = "rate limit reached (HTTP 429)"
                elif response.status_code >= 500:
                    wait = backoff * 2 ** (attempt - 1)
                    last_problem = f"server error HTTP {response.status_code}"
                else:
                    raise ProviderError(
                        f"{self.name}: HTTP {response.status_code}: {self.redact(response.text[:200])}"
                    )

            if attempt == attempts:
                break
            wait = min(wait, float(self.http["max_wait_seconds"]))
            logger.warning("%s: %s; retrying in %.0f s (attempt %d/%d)", self.name, last_problem, wait, attempt, attempts)
            self.sleep(wait)

        raise ProviderError(f"{self.name}: giving up after {attempts} attempts: {last_problem}")


def slug_words(url: str) -> str:
    """'https://www.pexels.com/video/woman-sleeping-on-sofa-123/' -> 'woman sleeping on sofa'."""
    slug = url.rstrip("/").rsplit("/", 1)[-1]
    words = [w for w in slug.split("-") if w and not w.isdigit()]
    return " ".join(words)


def as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0
