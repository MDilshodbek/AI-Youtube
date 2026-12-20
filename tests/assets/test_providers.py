"""Pexels/Pixabay providers with a fake HTTP session."""

import pytest

from src.assets.providers.base import ProviderAuthError, ProviderError, SearchCache, pick_rendition
from src.assets.providers.pexels import PexelsProvider
from src.assets.providers.pixabay import PixabayProvider
from tests.assets.conftest import FakeResponse, FakeSession

PEXELS_VIDEOS = {
    "videos": [{
        "id": 101, "url": "https://www.pexels.com/video/woman-sleeping-on-sofa-101/", "duration": 12,
        "user": {"name": "Jane Doe", "url": "https://www.pexels.com/@jane"},
        "video_files": [
            {"quality": "hls", "file_type": "video/mp4", "width": None, "height": None, "link": "https://v/hls"},
            {"quality": "uhd", "file_type": "video/mp4", "width": 3840, "height": 2160, "link": "https://v/4k.mp4"},
            {"quality": "hd", "file_type": "video/mp4", "width": 1920, "height": 1080, "link": "https://v/1080.mp4"},
            {"quality": "hd", "file_type": "video/mp4", "width": 1280, "height": 720, "link": "https://v/720.mp4"},
        ],
    }]
}
PIXABAY_VIDEOS = {
    "hits": [{
        "id": 555, "pageURL": "https://pixabay.com/videos/parrot-555/", "tags": "parrot, bird, green",
        "duration": 8, "user": "birdfan", "user_id": 42,
        "videos": {
            "large": {"url": "https://p/large.mp4", "width": 3840, "height": 2160},
            "medium": {"url": "https://p/medium.mp4", "width": 1920, "height": 1080},
            "small": {"url": "https://p/small.mp4", "width": 1280, "height": 720},
            "tiny": {"url": "https://p/tiny.mp4", "width": 960, "height": 540},
        },
    }]
}


def test_pick_rendition_prefers_1080_and_skips_4k_and_tiny(settings):
    media = settings["media"]
    renditions = [(3840, 2160, "4k"), (960, 540, "tiny"), (1280, 720, "hd"), (1920, 1080, "fhd")]
    assert pick_rendition(renditions, media) == (1920, 1080, "fhd")
    assert pick_rendition([(1280, 720, "hd"), (960, 540, "tiny")], media) == (1280, 720, "hd")
    assert pick_rendition([(3840, 2160, "4k"), (640, 360, "small")], media) is None
    assert pick_rendition([(1080, 1920, "portrait")], media) is None  # landscape only


def test_pexels_video_search(settings):
    session = FakeSession([("https://api.pexels.com/v1/videos/search", FakeResponse(payload=PEXELS_VIDEOS))])
    provider = PexelsProvider("secret-pexels", settings, session=session)
    [candidate] = provider.search("woman sofa", "video", "landscape", 15)

    assert candidate.download_url == "https://v/1080.mp4"
    assert (candidate.width, candidate.height, candidate.duration) == (1920, 1080, 12.0)
    assert candidate.author == "Jane Doe"
    assert candidate.description == "woman sleeping on sofa"
    assert session.calls[0]["headers"]["Authorization"] == "secret-pexels"  # no "Bearer"
    assert session.calls[0]["params"]["query"] == "woman sofa"


def test_pexels_photo_is_resized_to_1920(settings):
    payload = {"photos": [{
        "id": 7, "url": "https://www.pexels.com/photo/donkey-field-7/", "width": 6000, "height": 4000,
        "photographer": "Sam", "photographer_url": "https://www.pexels.com/@sam", "alt": "Donkey in a field",
        "src": {"original": "https://images.pexels.com/photos/7/a.jpeg"},
    }]}
    session = FakeSession([("https://api.pexels.com/v1/search", FakeResponse(payload=payload))])
    [candidate] = PexelsProvider("k", settings, session=session).search("donkey field", "image", "landscape", 15)
    assert candidate.download_url.endswith("?auto=compress&cs=tinysrgb&w=1920")
    assert (candidate.width, candidate.height) == (1920, 1280)
    assert "donkey in a field" in candidate.searchable_text()


def test_pixabay_video_uses_medium_rendition(settings):
    session = FakeSession([("https://pixabay.com/api/videos/", FakeResponse(payload=PIXABAY_VIDEOS))])
    [candidate] = PixabayProvider("secret-pixabay", settings, session=session).search("green parrot", "video", "landscape", 15)
    assert candidate.download_url == "https://p/medium.mp4"
    assert candidate.tags == ["parrot", "bird", "green"]
    assert candidate.author_url == "https://pixabay.com/users/birdfan-42/"
    params = session.calls[0]["params"]
    assert params["key"] == "secret-pixabay" and params["per_page"] == 15


def test_pixabay_per_page_minimum_is_3(settings):
    session = FakeSession([("https://pixabay.com/api/", FakeResponse(payload={"hits": []}))])
    PixabayProvider("k", settings, session=session).search("cat", "image", "landscape", 1)
    assert session.calls[0]["params"]["per_page"] == 3
    assert session.calls[0]["params"]["orientation"] == "horizontal"


def test_missing_key_fails_fast(settings):
    with pytest.raises(ProviderAuthError):
        PexelsProvider("", settings)


@pytest.mark.parametrize(
    "provider_cls, response",
    [
        (PexelsProvider, FakeResponse(401, text="Unauthorized")),
        (PixabayProvider, FakeResponse(400, text='[ERROR 400] "key" is out of range or invalid.')),
    ],
)
def test_invalid_key_fails_fast_without_retry(settings, provider_cls, response):
    session = FakeSession([("https://", response)])
    sleeps = []
    provider = provider_cls("bad-key", settings, session=session, sleep=sleeps.append)
    with pytest.raises(ProviderAuthError):
        provider.search("cat sofa", "image", "landscape", 5)
    assert len(session.calls) == 1 and sleeps == []


def test_429_waits_for_pixabay_reset_header_then_succeeds(settings):
    answers = iter([
        FakeResponse(429, text="API rate limit exceeded", headers={"X-RateLimit-Reset": "7"}),
        FakeResponse(payload={"hits": []}),
    ])
    session = FakeSession([("https://pixabay.com", lambda url, params: next(answers))])
    sleeps = []
    PixabayProvider("k", settings, session=session, sleep=sleeps.append).search("cat", "image", "landscape", 5)
    assert sleeps == [8.0]
    assert len(session.calls) == 2


def test_server_errors_retry_with_exponential_backoff_then_give_up(settings):
    session = FakeSession([("https://", FakeResponse(503, text="busy"))])
    sleeps = []
    with pytest.raises(ProviderError, match="giving up"):
        PexelsProvider("k", settings, session=session, sleep=sleeps.append).search("cat", "video", "landscape", 5)
    assert sleeps == [2.0, 4.0, 8.0, 16.0]


def test_cache_avoids_second_request_and_never_stores_key(settings, tmp_path):
    cache = SearchCache(tmp_path, ttl_hours=24)
    session = FakeSession([("https://pixabay.com", FakeResponse(payload=PIXABAY_VIDEOS))])
    provider = PixabayProvider("super-secret-key", settings, cache=cache, session=session)
    provider.search("green parrot", "video", "landscape", 15)
    provider.search("green parrot", "video", "landscape", 15)

    assert len(session.calls) == 1
    cached_files = list(tmp_path.rglob("*.json"))
    assert cached_files
    assert all("super-secret-key" not in f.read_text(encoding="utf-8") for f in cached_files)


def test_key_is_redacted_from_error_messages(settings):
    session = FakeSession([("https://", FakeResponse(418, text="teapot says super-secret-key"))])
    with pytest.raises(ProviderError) as error:
        PixabayProvider("super-secret-key", settings, session=session).search("cat", "image", "landscape", 5)
    assert "super-secret-key" not in str(error.value)
