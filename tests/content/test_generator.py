"""Tests for src/content/generator.py. The LLM is always mocked: no API calls."""

import json
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.content import generator
from src.content.generator import (
    EpisodeGenerationError,
    build_prompts,
    clean_input_words,
    generate_episode,
    structured_output_schema,
)
from src.content.validator import load_schema

FIXTURES = Path(__file__).parent / "fixtures"
WORDS = ["Exhausted", "Awkward", "Generous", "Whisper", "Stubborn"]
VALID_JSON = (FIXTURES / "valid_episode.json").read_text(encoding="utf-8")
MISSING_WORD_JSON = (FIXTURES / "invalid_episode_missing_word.json").read_text(encoding="utf-8")


def fake_message(text: str, stop_reason: str = "end_turn") -> SimpleNamespace:
    return SimpleNamespace(
        content=[SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=text)],
        stop_reason=stop_reason,
        stop_details=None,
        usage=SimpleNamespace(input_tokens=1000, output_tokens=5000, cache_read_input_tokens=0),
    )


class FakeClient:
    """Mimics client.beta.messages.stream(...) and returns the given replies in order."""

    def __init__(self, *replies: str):
        self.replies = list(replies)
        self.requests: list[dict] = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self._stream))

    @contextmanager
    def _stream(self, **kwargs):
        self.requests.append(kwargs)
        message = fake_message(self.replies.pop(0))
        yield SimpleNamespace(get_final_message=lambda: message)

    def user_text(self, request_index: int) -> str:
        return self.requests[request_index]["messages"][0]["content"]


# --- Input checks --------------------------------------------------------------------


@pytest.mark.parametrize(
    "words",
    [
        WORDS[:4],
        WORDS + ["Brave"],
        ["Exhausted", "Awkward", "", "Whisper", "Stubborn"],
        ["Exhausted", "awkward", "AWKWARD", "Whisper", "Stubborn"],
    ],
)
def test_rejects_bad_word_lists(words):
    with pytest.raises(ValueError):
        clean_input_words(words)


def test_strips_whitespace():
    assert clean_input_words([" Exhausted ", "Awkward", "Generous", "Whisper", "Stubborn\n"]) == WORDS


def test_bad_input_makes_no_api_call(tmp_path):
    client = FakeClient()
    with pytest.raises(ValueError):
        generate_episode(WORDS[:3], 1, client=client, output_dir=tmp_path)
    with pytest.raises(ValueError):
        generate_episode(WORDS, 0, client=client, output_dir=tmp_path)
    assert client.requests == []


# --- Prompt -----------------------------------------------------------------------------


def test_prompt_placeholders_are_all_filled():
    system_prompt, user_prompt = build_prompts(WORDS, 7, "B1-B2")
    assert "{{" not in system_prompt and "{{" not in user_prompt
    assert '"schema_version"' in system_prompt  # schema injected
    assert "B1-B2" in system_prompt
    assert "episode 7" in user_prompt
    assert "5. Stubborn" in user_prompt
    # Words stay out of the system prompt so it can be cached across episodes.
    assert "Stubborn" not in system_prompt


def test_structured_schema_drops_unsupported_keywords_only():
    schema = structured_output_schema(load_schema())
    text = json.dumps(schema)
    for keyword in ('"minLength"', '"maxItems"', '"pattern"', '"minimum"', '"$schema"'):
        assert keyword not in text
    assert schema["required"] == load_schema()["required"]
    assert schema["additionalProperties"] is False
    assert set(schema["properties"]) == set(load_schema()["properties"])


# --- Generation loop -----------------------------------------------------------------------


def test_success_on_first_attempt(tmp_path):
    client = FakeClient(VALID_JSON)
    data = generate_episode(WORDS, 1, client=client, output_dir=tmp_path)

    assert len(client.requests) == 1
    saved_path = tmp_path / "episode_001.json"
    saved = json.loads(saved_path.read_text(encoding="utf-8"))
    assert saved == data
    assert saved["input_words"] == WORDS
    # Non-ASCII IPA is written as-is (ensure_ascii=False).
    assert "ɪɡˈzɔːstɪd" in saved_path.read_text(encoding="utf-8")

    request = client.requests[0]
    assert request["max_tokens"] >= 32000
    assert request["output_config"]["format"]["type"] == "json_schema"
    assert request["system"][0]["cache_control"] == {"type": "ephemeral"}


def test_known_fields_and_start_times_are_set_by_program(tmp_path):
    episode = json.loads(VALID_JSON)
    episode["episode"] = 99
    episode["created_at"] = "yesterday"
    for scene in episode["scenes"]:
        scene["start_time"] = "0:00"  # wrong arithmetic from the "LLM"
    data = generate_episode(WORDS, 4, client=FakeClient(json.dumps(episode)), output_dir=tmp_path)

    assert data["episode"] == 4
    assert data["created_at"] != "yesterday"
    assert [scene["start_time"] for scene in data["scenes"][:4]] == ["0:00", "0:12", "0:20", "0:40"]
    assert (tmp_path / "episode_004.json").exists()


def test_retries_with_errors_then_succeeds(tmp_path):
    client = FakeClient("this is not json", MISSING_WORD_JSON, "```json\n" + VALID_JSON + "\n```")
    generate_episode(WORDS, 2, client=client, output_dir=tmp_path)

    assert len(client.requests) == 3
    assert "not valid JSON" in client.user_text(1)
    assert "input word 'stubborn' is missing" in client.user_text(2)
    assert "<previous_output>" in client.user_text(2)
    assert (tmp_path / "episode_002.json").exists()


def test_gives_up_after_max_retries_and_saves_raw(tmp_path):
    client = FakeClient(*[MISSING_WORD_JSON] * 4)
    with pytest.raises(EpisodeGenerationError, match="after 4 attempts"):
        generate_episode(WORDS, 3, client=client, output_dir=tmp_path, max_retries=3)

    assert len(client.requests) == 4
    assert not (tmp_path / "episode_003.json").exists()
    raw_files = list((tmp_path / "failed").glob("episode_003_*_raw.txt"))
    error_files = list((tmp_path / "failed").glob("episode_003_*_errors.txt"))
    assert len(raw_files) == 1 and len(error_files) == 1
    assert raw_files[0].read_text(encoding="utf-8") == MISSING_WORD_JSON
    assert "stubborn" in error_files[0].read_text(encoding="utf-8")


def test_existing_episode_is_not_overwritten(tmp_path):
    existing = tmp_path / "episode_005.json"
    existing.write_text('{"keep": true}', encoding="utf-8")
    client = FakeClient(VALID_JSON)

    with pytest.raises(FileExistsError):
        generate_episode(WORDS, 5, client=client, output_dir=tmp_path)
    assert client.requests == []  # no money spent
    assert existing.read_text(encoding="utf-8") == '{"keep": true}'

    generate_episode(WORDS, 5, client=client, output_dir=tmp_path, overwrite=True)
    assert json.loads(existing.read_text(encoding="utf-8"))["episode"] == 5


def test_refusal_raises(tmp_path, monkeypatch):
    client = FakeClient(VALID_JSON)

    @contextmanager
    def refusing_stream(**kwargs):
        yield SimpleNamespace(get_final_message=lambda: fake_message("", stop_reason="refusal"))

    client.beta.messages.stream = refusing_stream
    with pytest.raises(EpisodeGenerationError, match="declined"):
        generate_episode(WORDS, 6, client=client, output_dir=tmp_path)


def test_cli_rejects_bad_words_without_api_call(monkeypatch, tmp_path):
    monkeypatch.setattr(generator, "LOG_FILE", tmp_path / "test.log")
    monkeypatch.setattr(generator, "create_client", lambda: pytest.fail("must not create a client"))
    assert generator.main(["--episode", "1", "--words", "One", "Two"]) == 1
