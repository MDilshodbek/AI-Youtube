"""Pipeline stages (n8n entry points) and the n8n workflow definition."""

import json
from pathlib import Path

import pytest

from src.automation import pipeline
from src.automation.pipeline import parse_words
from src.automation.workspace import create_new_workspace, next_episode_number, workspace_for
from tests.media_fakes import FIXTURE_EPISODE

WORKFLOW = Path(__file__).parents[2] / "workflows" / "daily_vocabulary_production.json"
WORDS = "Exhausted, Awkward, Generous, Whisper, Stubborn"


@pytest.fixture(autouse=True)
def no_credentials(monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "LLM_API_KEY", "ANTHROPIC_PROFILE", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.setenv(name, "")
    monkeypatch.setattr(pipeline, "load_env", lambda: None)


def run(capsys, *args) -> tuple[int, dict]:
    code = pipeline.main(list(args))
    lines = [line for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert len(lines) == 1, "exactly one JSON line on stdout"
    return code, json.loads(lines[0])


@pytest.mark.parametrize("text", [WORDS, "Exhausted Awkward Generous Whisper Stubborn", "Exhausted;Awkward;Generous;Whisper;Stubborn"])
def test_parse_words(text):
    assert parse_words(text) == ["Exhausted", "Awkward", "Generous", "Whisper", "Stubborn"]


def test_parse_words_rejects_four():
    with pytest.raises(ValueError):
        parse_words("One, Two, Three, Four")


def test_new_never_reuses_an_episode_number(tmp_path, capsys):
    code1, out1 = run(capsys, "new", "--words", WORDS, "--episodes-root", str(tmp_path))
    code2, out2 = run(capsys, "new", "--words", WORDS, "--episodes-root", str(tmp_path))
    assert (code1, code2) == (0, 0)
    assert (out1["episode"], out2["episode"]) == (1, 2)
    assert next_episode_number(tmp_path) == 3
    (tmp_path / "episode_007").mkdir()
    assert create_new_workspace(tmp_path).episode_number == 8


def test_manual_content_flow(tmp_path, capsys):
    run(capsys, "new", "--words", WORDS, "--episodes-root", str(tmp_path))
    ws = workspace_for(1, tmp_path)

    # No API key and no pasted answer: writes the prompt and stops with instructions.
    code, out = run(capsys, "content", "--episode", "1", "--episodes-root", str(tmp_path))
    assert code == 1 and "Manual step needed" in out["error"]
    assert "Exhausted" in ws.llm_prompt.read_text(encoding="utf-8")

    # A pasted answer with ```json fences is imported as a draft.
    ws.llm_response.write_text("Here you go:\n```json\n" + FIXTURE_EPISODE.read_text(encoding="utf-8") + "\n```", encoding="utf-8")
    code, out = run(capsys, "content", "--episode", "1", "--episodes-root", str(tmp_path))
    assert code == 0 and out["source"] == "manual"
    assert json.loads(ws.episode_json.read_text(encoding="utf-8"))["status"] == "draft"

    # Validation waits for a person unless --approve is given.
    code, out = run(capsys, "validate", "--episode", "1", "--episodes-root", str(tmp_path))
    assert code == 1 and "waiting for review" in out["error"]
    code, out = run(capsys, "validate", "--episode", "1", "--approve", "--episodes-root", str(tmp_path))
    assert code == 0 and out["status"] == "approved"


def test_invalid_pasted_json_stops_with_useful_error(tmp_path, capsys):
    run(capsys, "new", "--words", WORDS, "--episodes-root", str(tmp_path))
    ws = workspace_for(1, tmp_path)
    episode = json.loads(FIXTURE_EPISODE.read_text(encoding="utf-8"))
    episode["words"] = episode["words"][:4]
    ws.llm_response.write_text(json.dumps(episode), encoding="utf-8")
    code, out = run(capsys, "content", "--episode", "1", "--episodes-root", str(tmp_path))
    assert code == 1
    assert "input word 'stubborn' is missing" in out["error"]
    assert not ws.episode_json.exists()

    ws.llm_response.write_text('{"broken": ', encoding="utf-8")
    code, out = run(capsys, "content", "--episode", "1", "--episodes-root", str(tmp_path))
    assert code == 1 and "not valid JSON" in out["error"]


def test_later_stage_without_earlier_output_fails_clearly(tmp_path, capsys):
    run(capsys, "new", "--words", WORDS, "--episodes-root", str(tmp_path))
    code, out = run(capsys, "voice", "--episode", "1", "--episodes-root", str(tmp_path))
    assert code == 1 and "No episode JSON" in out["error"]


def test_notify_refuses_unfinished_episode(tmp_path, capsys):
    run(capsys, "new", "--words", WORDS, "--episodes-root", str(tmp_path))
    workspace_for(1, tmp_path).episode_json.write_text(FIXTURE_EPISODE.read_text(encoding="utf-8"), encoding="utf-8")
    code, out = run(capsys, "notify", "--episode", "1", "--episodes-root", str(tmp_path))
    assert code == 1 and "not finished" in out["error"]


def test_relative_episodes_root_is_made_absolute(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert workspace_for(1, Path("rel")).root == tmp_path / "rel" / "episode_001"


def test_workflow_definition():
    workflow = json.loads(WORKFLOW.read_text(encoding="utf-8"))
    assert workflow["name"] == "Daily Vocabulary Production"
    names = [node["name"] for node in workflow["nodes"]]
    assert len(names) == len(set(names))
    for required in ("Manual Trigger", "Input Five Words", "Generate or Receive LLM Content", "Validate JSON",
                     "Create Episode Folder", "Collect Visual Assets", "Generate Voice", "Generate Subtitles",
                     "Assemble Video", "Check Output", "Notify User"):
        assert required in names

    # A single chain: every node except the last connects to exactly one next node.
    chain = [names[0]]
    while chain[-1] in workflow["connections"]:
        chain.append(workflow["connections"][chain[-1]]["main"][0][0]["node"])
    assert chain == names

    # Every command calls a real pipeline stage.
    for node in workflow["nodes"]:
        if node["type"] == "n8n-nodes-base.executeCommand":
            stage = node["parameters"]["command"].split("src.automation.pipeline ")[1].split()[0]
            assert stage in pipeline.STAGES, stage
