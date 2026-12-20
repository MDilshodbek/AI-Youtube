"""Ranker and keyword generator."""

import json
from types import SimpleNamespace

from src.assets.keyword_generator import get_keyword_plans, heuristic_plan, validate_plans
from src.assets.providers.base import Candidate
from src.assets.ranker import rank_candidates

PLAN = {
    "scene_id": 4, "media_type": "video", "primary_query": "tired woman sofa",
    "fallback_queries": ["woman sleeping couch"], "must_have": ["woman", "sofa"],
    "avoid": ["text", "logo"], "mood": "funny", "orientation": "landscape",
}


def make(asset_id, media_type="video", width=1920, height=1080, duration=30.0, tags=(), description="", provider="pexels"):
    return Candidate(
        provider=provider, asset_id=str(asset_id), media_type=media_type, page_url="", download_url="",
        width=width, height=height, duration=duration if media_type == "video" else None, author="a",
        author_url="", licence="", tags=list(tags), description=description, query="tired woman sofa",
    )


def test_ranker_prefers_matching_full_hd_video(settings):
    good = make(1, description="tired woman lying on sofa")
    wrong_topic = make(2, description="city traffic at night")
    image = make(3, media_type="image", description="tired woman on sofa")
    short = make(4, duration=3, description="tired woman sofa")
    ranked = rank_candidates([wrong_topic, image, short, good], PLAN, 22, settings)
    assert ranked[0].candidate.asset_id == "1"
    assert [r.candidate.asset_id for r in ranked].index("2") > [r.candidate.asset_id for r in ranked].index("4")


def test_ranker_drops_too_small_and_duplicates(settings):
    tiny = make(1, width=960, height=540, description="tired woman sofa")
    ranked = rank_candidates([tiny, make(2, description="tired woman sofa"), make(2, description="tired woman sofa")], PLAN, 22, settings)
    assert [r.candidate.asset_id for r in ranked] == ["2"]


def test_ranker_penalises_avoid_terms_and_reuse(settings):
    clean = make(1, description="tired woman sofa")
    logo = make(2, tags=["tired", "woman", "sofa", "logo"])
    reused = make(3, description="tired woman sofa")
    ranked = rank_candidates([logo, reused, clean], PLAN, 22, settings, used={"pexels:3"})
    assert ranked[0].candidate.asset_id == "1"
    scores = {r.candidate.asset_id: r for r in ranked}
    assert scores["2"].parts["avoid_penalty"] < 0
    assert scores["3"].parts["reused_penalty"] < 0


def test_heuristic_plans_are_valid_and_name_free(episode):
    plans = [heuristic_plan(scene, episode) for scene in episode["scenes"]]
    assert validate_plans(plans, episode) == []
    by_id = {p["scene_id"]: p for p in plans}
    assert by_id[14]["primary_query"].split()[0] == "woman"       # Mina -> woman
    assert by_id[14]["media_type"] == "video"                     # story scene
    assert by_id[4]["media_type"] == "image"                      # vocabulary scene


def test_validate_plans_catches_names_and_bad_lengths(episode):
    plans = [heuristic_plan(scene, episode) for scene in episode["scenes"]]
    plans[0]["primary_query"] = "Mina tired"
    plans[1]["fallback_queries"] = ["one"]
    errors = validate_plans(plans, episode)
    assert any("character name" in e and "mina" in e for e in errors)
    assert any("has 1 words" in e for e in errors)


class FakeKeywordClient:
    def __init__(self, episode):
        self.calls = 0
        self.episode = episode
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls += 1
        plans = [{**heuristic_plan(s, self.episode), "mood": "funny"} for s in self.episode["scenes"]]
        text = json.dumps({"scenes": plans})
        return SimpleNamespace(
            stop_reason="end_turn", content=[SimpleNamespace(type="text", text=text)],
            usage=SimpleNamespace(input_tokens=10, output_tokens=10),
        )


def test_llm_keywords_are_cached(episode, settings, tmp_path):
    cache = tmp_path / "keywords.json"
    client = FakeKeywordClient(episode)
    plans = get_keyword_plans(episode, cache, settings, client=client, model="test-model")
    assert client.calls == 1 and plans[0]["mood"] == "funny"
    assert json.loads(cache.read_text(encoding="utf-8"))["source"] == "llm:test-model"

    again = get_keyword_plans(episode, cache, settings, client=client, model="test-model")
    assert client.calls == 1  # served from keywords.json
    assert again == plans


def test_offline_keywords_without_llm(episode, settings, tmp_path, monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "LLM_API_KEY", "ANTHROPIC_PROFILE", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    plans = get_keyword_plans(episode, tmp_path / "k.json", settings)
    assert len(plans) == len(episode["scenes"])
    assert json.loads((tmp_path / "k.json").read_text(encoding="utf-8"))["source"] == "heuristic"
