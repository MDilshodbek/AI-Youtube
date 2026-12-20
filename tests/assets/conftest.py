"""Shared fakes for asset tests: no network, no API keys."""

import io
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from PIL import Image

from src.settings import load_config

FIXTURE_EPISODE = Path(__file__).parents[1] / "content" / "fixtures" / "valid_episode.json"


class FakeResponse:
    def __init__(self, status_code=200, payload=None, body=b"", headers=None, text=""):
        self.status_code = status_code
        self.ok = 200 <= status_code < 300
        self._payload = payload
        self._body = body
        self.headers = headers or {}
        self.text = text or (json.dumps(payload) if payload is not None else "")

    def json(self):
        return self._payload

    def iter_content(self, chunk_size):
        for start in range(0, len(self._body), chunk_size):
            yield self._body[start : start + chunk_size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeSession:
    """Answers GET requests from a list of (url_prefix, response-or-callable) rules."""

    def __init__(self, routes=None):
        self.routes = list(routes or [])
        self.calls = []
        self.headers = {}

    def get(self, url, params=None, headers=None, timeout=None, stream=False):
        self.calls.append({"url": url, "params": dict(params or {}), "headers": dict(headers or {})})
        for prefix, answer in self.routes:
            if url.startswith(prefix):
                return answer(url, params) if callable(answer) else answer
        return FakeResponse(404, text="not found")


@pytest.fixture
def settings():
    return load_config("assets")


@pytest.fixture
def episode():
    return json.loads(FIXTURE_EPISODE.read_text(encoding="utf-8"))


def jpeg_bytes(width=1920, height=1080, color=(90, 140, 200)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buffer, "JPEG")
    return buffer.getvalue()
