"""Pixabay API provider. Docs: https://pixabay.com/api/docs/

- Auth: `key` query parameter. It is never cached or logged (see BaseProvider).
- Limits: 100 requests per 60 s; headers X-RateLimit-Remaining / X-RateLimit-Reset.
- Rules: responses must be cached for 24 h; download files, don't hotlink;
  standard accounts get images up to 1280 px (largeImageURL).
"""

import requests

from src.assets.providers.base import BaseProvider, Candidate, as_int, pick_rendition

IMAGE_SEARCH_URL = "https://pixabay.com/api/"
VIDEO_SEARCH_URL = "https://pixabay.com/api/videos/"
MIN_PER_PAGE, MAX_PER_PAGE = 3, 200
MAX_QUERY_LENGTH = 100
LARGE_IMAGE_MAX_SIDE = 1280
ORIENTATIONS = {"landscape": "horizontal", "portrait": "vertical", "square": "all"}


class PixabayProvider(BaseProvider):
    name = "pixabay"
    licence = "Pixabay Content License: free to use and modify; attribution not required (https://pixabay.com/service/license-summary/)"

    def _auth(self) -> tuple[dict, dict]:
        return {}, {"key": self.api_key}

    def _is_auth_failure(self, response: requests.Response) -> bool:
        # An invalid key returns HTTP 400 with a message about "key".
        return response.status_code in (401, 403) or (
            response.status_code == 400 and "key" in response.text.lower()
        )

    def _rate_limit_wait(self, response: requests.Response) -> float | None:
        reset = response.headers.get("X-RateLimit-Reset")
        return float(reset) + 1 if reset and reset.isdigit() else None

    def search(self, query: str, media_type: str, orientation: str, per_page: int) -> list[Candidate]:
        params = {
            "q": query[:MAX_QUERY_LENGTH],
            "per_page": min(max(per_page, MIN_PER_PAGE), MAX_PER_PAGE),
            "safesearch": "true" if self.settings["search"].get("safesearch", True) else "false",
            "lang": "en",
        }
        if media_type == "video":
            params["video_type"] = "film"
            data = self.get_json(VIDEO_SEARCH_URL, params)
            items = (self._video_candidate(hit, orientation) for hit in data.get("hits", []))
        else:
            params.update(image_type="photo", orientation=ORIENTATIONS.get(orientation, "all"))
            data = self.get_json(IMAGE_SEARCH_URL, params)
            items = (self._image_candidate(hit) for hit in data.get("hits", []))
        candidates = [item for item in items if item]
        for candidate in candidates:
            candidate.query = query
        return candidates

    def _common(self, hit: dict) -> dict:
        user, user_id = hit.get("user", "Unknown"), hit.get("user_id", "")
        return {
            "provider": self.name,
            "asset_id": str(hit["id"]),
            "page_url": hit.get("pageURL", ""),
            "author": user,
            "author_url": f"https://pixabay.com/users/{user}-{user_id}/" if user_id else "",
            "licence": self.licence,
            "tags": [t.strip() for t in str(hit.get("tags", "")).split(",") if t.strip()],
            "description": "",
        }

    def _video_candidate(self, hit: dict, orientation: str) -> Candidate | None:
        # 'large' is usually 4K and is filtered out by max_video_width; 'medium' is usually 1080p.
        renditions = [
            (as_int(v.get("width")), as_int(v.get("height")), v.get("url", ""))
            for v in (hit.get("videos") or {}).values()
        ]
        best = pick_rendition(renditions, self.media, landscape=orientation == "landscape")
        if not best:
            return None
        width, height, url = best
        return Candidate(
            **self._common(hit), media_type="video", download_url=url, width=width, height=height,
            duration=float(hit.get("duration") or 0), file_extension="mp4",
        )

    def _image_candidate(self, hit: dict) -> Candidate | None:
        url = hit.get("largeImageURL")
        width, height = as_int(hit.get("imageWidth")), as_int(hit.get("imageHeight"))
        if not url or not width or not height:
            return None
        # largeImageURL is scaled so its longest side is at most 1280 px.
        scale = min(1.0, LARGE_IMAGE_MAX_SIDE / max(width, height))
        return Candidate(
            **self._common(hit), media_type="image", download_url=url,
            width=round(width * scale), height=round(height * scale), duration=None,
            file_extension=url.rsplit(".", 1)[-1].lower() if "." in url[-6:] else "jpg",
        )
