"""CLI tests: nonzero on failure, and a successful fixture run producing
both en.json and es.json. Only the worker transport is replaced."""

import json

from news_channel.cli import main
from tests.fakes import FakeWorker, localize_json_response, write_json_response

STORY_FIXTURE = "tests/fixtures/qvac_story.json"


def make_factory(worker):
    def factory(worker_path=None, timeout=None):
        return worker

    return factory


def beats_args(tmp_path):
    return [
        "beats",
        "--story",
        STORY_FIXTURE,
        "--language",
        "es",
        "--output-dir",
        str(tmp_path / "output"),
    ]


def test_cli_failure_returns_nonzero(tmp_path, capsys):
    worker = FakeWorker({"write": [None]})  # worker-level failure
    code = main(beats_args(tmp_path), worker_factory=make_factory(worker))
    assert code != 0
    captured = capsys.readouterr()
    assert "simulated worker failure" in captured.err


def test_cli_bad_story_returns_nonzero(tmp_path, capsys):
    bad = tmp_path / "bad-story.json"
    bad.write_text('{"title": "no id here"}', encoding="utf-8")
    code = main(
        ["beats", "--story", str(bad), "--language", "es", "--output-dir", str(tmp_path)],
        worker_factory=make_factory(FakeWorker({})),
    )
    assert code == 1
    assert "error" in capsys.readouterr().err


def test_cli_success_writes_both_documents(tmp_path):
    worker = FakeWorker(
        {
            "write": [write_json_response()],
            "localize": [localize_json_response()],
        }
    )
    code = main(beats_args(tmp_path), worker_factory=make_factory(worker))
    assert code == 0
    out = tmp_path / "output"
    en = json.loads((out / "en.json").read_text(encoding="utf-8"))
    es = json.loads((out / "es.json").read_text(encoding="utf-8"))

    # Story ID and source URL preserved in both documents.
    for doc in (en, es):
        assert doc["story_id"] == "robotics-04"
        assert doc["url"] == "https://example.test/original"

    # Beat order and IDs identical across languages.
    assert [b["id"] for b in en["beats"]] == [b["id"] for b in es["beats"]]
    assert [b["id"] for b in en["beats"]] == ["robotics-04-b0"]
    assert en["headline"] and es["headline"]
    assert en["beats"][0]["visual_brief"]


def test_cli_two_beat_story_roundtrip(tmp_path):
    write_text = write_json_response(
        sentences=[
            "First factual sentence.",
            "Second factual sentence.",
            "Third factual sentence.",
        ],
        beats=[
            {"sentence_start": 0, "sentence_end": 1, "visual_brief": "brief a"},
            {"sentence_start": 2, "sentence_end": 2, "visual_brief": "brief b"},
        ],
    )
    worker = FakeWorker(
        {
            "write": [write_text],
            "localize": [localize_json_response(texts=["Uno y dos.", "Tres."])],
        }
    )
    code = main(beats_args(tmp_path), worker_factory=make_factory(worker))
    assert code == 0
    out = tmp_path / "output"
    en = json.loads((out / "en.json").read_text(encoding="utf-8"))
    es = json.loads((out / "es.json").read_text(encoding="utf-8"))
    assert [b["id"] for b in en["beats"]] == ["robotics-04-b0", "robotics-04-b1"]
    assert [b["id"] for b in es["beats"]] == ["robotics-04-b0", "robotics-04-b1"]
    assert [(b["sentence_start"], b["sentence_end"]) for b in es["beats"]] == [(0, 1), (2, 2)]
    assert es["beats"][0]["text"] == "Uno y dos."
    assert es["beats"][1]["text"] == "Tres."
