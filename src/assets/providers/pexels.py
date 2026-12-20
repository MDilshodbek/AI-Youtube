"""Pexels API provider. Docs: https://www.pexels.com/api/documentation/

- Auth: header `Authorization: <key>` (no "Bearer").
- Limits: 200 requests/hour, 20,000/month. A 429 carries no rate-limit headers.
- Guidelines: link to Pexels and credit photographers where possible.
"""

from urllib.parse import urlencode

from src.assets.providers.base import BaseProvider, Candidate, as_int, pick_rendition, slug_words

PHOTO_SEARCH_URL = "https://api.pexels.com/v1/search"
VIDEO_SEARCH_URL = "https://api.pexels.com/v1/videos/search"
MAX_PER_PAGE = 80


class PexelsProvider(BaseProvider):
    name = "pexels"
    licence = "Pexels License: free to use and modify; attribution not required but appreciated (https://www.pexels.com/license/)"

    def _auth(self) -> tuple[dict, dict]:
        return {"Authorization": self.api_key}, {}

    def search(self, query: str, media_type: str, orientation: str, per_page: int) -> list[Candidate]:
        params = {"query": query, "orientation": orientation, "per_page": min(max(per_page, 1), MAX_PER_PAGE)}
        if media_type == "video":
            data = self.get_json(VIDEO_SEARCH_URL, params)
            items = (self._video_candidate(video, orientation) for video in data.get("videos", []))
        else:
            data = self.get_json(PHOTO_SEARCH_URL, params)
            items = (self._photo_candidate(photo) for photo in data.get("photos", []))
        candidates = [item for item in items if item]
        for candidate in candidates:
            candidate.query = query
        return candidates

    def _video_candidate(self, video: dict, orientation: str) -> Candidate | None:
        # Skip HLS streams (no width/height) and non-mp4 files.
        renditions = [
            (as_int(f.get("width")), as_int(f.get("height")), f.get("link", ""))
            for f in video.get("video_files", [])
            if f.get("file_type") == "video/mp4"
        ]
        best = pick_rendition(renditions, self.media, landscape=orientation == "landscape")
        if not best:
            return None
        width, height, link = best
        user = video.get("user") or {}
        page_url = video.get("url", "")
        return Candidate(
            provider=self.name,
            asset_id=str(video["id"]),
            media_type="video",
            page_url=page_url,
            download_url=link,
            width=width,
            height=height,
            duration=float(video.get("duration") or 0),
            author=user.get("name", "Unknown"),
            author_url=user.get("url", ""),
            licence=self.licence,
            tags=[str(t) for t in video.get("tags") or []],
            description=slug_words(page_url),
            file_extension="mp4",
        )

    def _photo_candidate(self, photo: dict) -> Candidate | None:
        original = (photo.get("src") or {}).get("original")
        width, height = as_int(photo.get("width")), as_int(photo.get("height"))
        if not original or not width or not height:
            return None
        # Ask Pexels' image CDN for a 1920 px wide version instead of the huge original.
        target = self.media["pexels_image_width"]
        if width > target:
            original = f"{original}?{urlencode({'auto': 'compress', 'cs': 'tinysrgb', 'w': target})}"
            width, height = target, round(height * target / width)
        page_url = photo.get("url", "")
        return Candidate(
            provider=self.name,
            asset_id=str(photo["id"]),
            media_type="image",
            page_url=page_url,
            download_url=original,
            width=width,
            height=height,
            duration=None,
            author=photo.get("photographer", "Unknown"),
            author_url=photo.get("photographer_url", ""),
            licence=self.licence,
            tags=[],
            description=" ".join(filter(None, [photo.get("alt", ""), slug_words(page_url)])),
            file_extension="jpg",
        )
