import pytest

from news_channel.live.pipeline import (
    beat_id,
    build_english_document,
    build_spanish_document,
    parse_model_json,
    request_json,
    strip_leading_reasoning_block,
    validate_beat_coverage,
)
from news_channel.live.types import Story
from tests.fakes import FakeWorker, localize_json_response, write_json_response

STORY = Story(
    id="robotics-04",
    title="Humanoid robot enters warehouse trials",
    synopsis="A robotics company has begun a warehouse trial.",
    url="https://example.test/original",
    why_it_matters="The trial tests commercial viability.",
    pulse="robotics",
    room="technology",
)


# -- beat coverage ---------------------------------------------------------


def test_single_beat_story():
    data = parse_model_json(
        write_json_response(
            sentences=["One factual sentence about the robot trial."],
            beats=[
                {"sentence_start": 0, "sentence_end": 0, "visual_brief": "A robot in a warehouse"}
            ],
        )
    )
    validate_beat_coverage(data["sentences"], data["beats"])
    doc = build_english_document(STORY, data)
    assert len(doc.beats) == 1
    assert doc.beats[0].id == "robotics-04-b0"


def test_multi_sentence_contiguous_coverage():
    sentences = [f"Sentence {i}." for i in range(1, 4)]
    beats = [
        {"sentence_start": 0, "sentence_end": 1, "visual_brief": "brief a"},
        {"sentence_start": 2, "sentence_end": 2, "visual_brief": "brief b"},
    ]
    validate_beat_coverage(sentences, beats)  # no raise


def test_missing_sentence_coverage_raises():
    sentences = ["A.", "B.", "C."]
    beats = [{"sentence_start": 0, "sentence_end": 0, "visual_brief": "x"}]
    with pytest.raises(ValueError, match="cover only up to sentence"):
        validate_beat_coverage(sentences, beats)


def test_duplicated_sentence_coverage_raises():
    sentences = ["A.", "B."]
    beats = [
        {"sentence_start": 0, "sentence_end": 0, "visual_brief": "x"},
        {"sentence_start": 0, "sentence_end": 1, "visual_brief": "y"},
    ]
    with pytest.raises(ValueError, match="gap or overlap"):
        validate_beat_coverage(sentences, beats)


def test_gap_in_beat_coverage_raises():
    sentences = ["A.", "B.", "C."]
    beats = [
        {"sentence_start": 0, "sentence_end": 0, "visual_brief": "x"},
        {"sentence_start": 2, "sentence_end": 2, "visual_brief": "y"},
    ]
    with pytest.raises(ValueError, match="gap or overlap"):
        validate_beat_coverage(sentences, beats)


# -- deterministic beat IDs shared across languages ------------------------


def test_deterministic_beat_ids_shared_en_es():
    write_data = parse_model_json(
        write_json_response(
            sentences=["First sentence.", "Second sentence.", "Third sentence."],
            beats=[
                {"sentence_start": 0, "sentence_end": 1, "visual_brief": "a"},
                {"sentence_start": 2, "sentence_end": 2, "visual_brief": "b"},
            ],
        )
    )
    en = build_english_document(STORY, write_data)
    loc = parse_model_json(localize_json_response(texts=["Primera.", "Segunda y tercera."]))
    es = build_spanish_document(STORY, en, loc)
    assert [b.id for b in en.beats] == ["robotics-04-b0", "robotics-04-b1"]
    assert [b.id for b in es.beats] == [b.id for b in en.beats]
    assert beat_id("robotics-04", 0) == "robotics-04-b0"


def test_localize_beat_count_mismatch_raises():
    write_data = parse_model_json(
        write_json_response(
            sentences=["First.", "Second.", "Third."],
            beats=[
                {"sentence_start": 0, "sentence_end": 1, "visual_brief": "a"},
                {"sentence_start": 2, "sentence_end": 2, "visual_brief": "b"},
            ],
        )
    )
    en = build_english_document(STORY, write_data)
    assert len(en.beats) == 2
    loc = parse_model_json(localize_json_response(texts=["Solo uno."]))
    with pytest.raises(ValueError, match="expected 2"):
        build_spanish_document(STORY, en, loc)


# -- reasoning-block stripping ---------------------------------------------


def test_strip_leading_completed_reasoning_block():
    raw = '<|thinking|>Let me think about this story carefully.<|/thinking|>{"headline": "H"}'
    assert parse_model_json(raw) == {"headline": "H"}


def test_strip_leading_think_block_from_recorded_smoke_output():
    # The recorded Qwen smoke output (smoke.log) uses `...` markers.
    raw = '\u003cthink\u003eLet me think about this story carefully.\u003c/think\u003e{"headline": "H"}'
    assert parse_model_json(raw) == {"headline": "H"}


def test_strip_only_one_leading_think_block():
    raw = '\u003cthink\u003efirst\u003c/think\u003e\u003cthink\u003esecond\u003c/think\u003e{"headline": "H"}'
    assert (
        strip_leading_reasoning_block(raw)
        == '\u003cthink\u003esecond\u003c/think\u003e{"headline": "H"}'
    )


def test_unclosed_think_block_falls_back_to_brace_extraction():
    raw = '\u003cthink\u003ereasoning without a closing tag {"headline": "H"}'
    assert parse_model_json(raw) == {"headline": "H"}


def test_text_containing_think_words_inside_json_is_untouched():
    raw = '{"headline": "Think before you test", "caption": "C"}'
    assert parse_model_json(raw) == {"headline": "Think before you test", "caption": "C"}


def test_strip_only_one_leading_block():
    # Only the first block is stripped; the second block remains in the text.
    raw = "<|thinking|>first<|/thinking|><|thinking|>second<|/thinking|>{}"
    assert strip_leading_reasoning_block(raw) == "<|thinking|>second<|/thinking|>{}"


def test_no_reasoning_block_passes_through():
    assert parse_model_json('{"headline": "H"}') == {"headline": "H"}


# -- malformed JSON then successful retry ----------------------------------


def test_malformed_json_then_successful_retry():
    worker = FakeWorker({"write": ["{not json at all", write_json_response()]})
    data = request_json(worker, {"op": "write", "story": {}})
    assert data["headline"]
    assert len(worker.requests) == 2
    assert "previous_error" not in worker.requests[0]
    assert "malformed JSON" in worker.requests[1]["previous_error"]


def test_structurally_invalid_output_retried_once_then_fails():
    worker = FakeWorker({"write": ['{"headline": 42}', '{"caption": "x"}']})
    import pytest as _pytest

    with _pytest.raises(ValueError, match="still invalid after one retry"):
        request_json(worker, {"op": "write", "story": {}})
    assert len(worker.requests) == 2
    assert "headline" in worker.requests[1]["previous_error"]


# -- response-ID mismatch and worker failure --------------------------------


def test_response_id_mismatch_raises():
    import queue
    import threading

    from news_channel.live.worker import QvacWorker, WorkerError

    client = QvacWorker.__new__(QvacWorker)
    client._responses = queue.Queue()
    client._responses.put('{"id": "wrong", "ok": true}')
    client._lock = threading.Lock()
    client._next_id = 0
    client._timeout = 1.0
    client._proc = _FakeProc()
    with pytest.raises(WorkerError, match="response-ID mismatch"):
        client.request({"op": "write"})


class _FakeProc:
    def __init__(self):
        import io

        self.stdin = io.StringIO()
        self.pid = -1

    def poll(self):
        return None

    def kill(self):
        pass

    def terminate(self):
        pass

    def wait(self, timeout=None):
        return 0


def test_worker_error_propagates():
    worker = FakeWorker({"write": [None]})
    from news_channel.live.worker import WorkerError

    with pytest.raises(WorkerError, match="simulated worker failure"):
        request_json(worker, {"op": "write", "story": {}})


# -- localisation recovery ----------------------------------------------------


def _english(beat_count):
    from news_channel.live.types import BroadcastDocument, VisualBeat

    return BroadcastDocument(
        story_id=STORY.id,
        url=STORY.url,
        headline="Headline",
        caption="Caption",
        language="en",
        beats=[
            VisualBeat(id=f"{STORY.id}-b{i}", sentence_start=i, sentence_end=i, text=f"T{i}.", visual_brief="a")
            for i in range(beat_count)
        ],
    )


def test_truncated_localization_splits_the_batch_and_keeps_beat_order():
    from news_channel.live.pipeline import localize_document

    whole = localize_json_response(texts=["Uno.", "Dos.", "Tres."])
    truncated = whole[: whole.index("Tres")]  # reply cut off at the token limit
    worker = FakeWorker(
        {
            "localize": [
                truncated,
                truncated,
                localize_json_response(texts=["Uno."]),
                localize_json_response(texts=["Dos.", "Tres."]),
            ]
        }
    )
    document = localize_document(STORY, _english(3), worker, "es")
    assert [beat.text for beat in document.beats] == ["Uno.", "Dos.", "Tres."]
    assert [len(r["beats"]) for r in worker.requests] == [3, 3, 1, 2]


def test_single_beat_localization_failure_still_raises():
    from news_channel.live.pipeline import localize_document

    worker = FakeWorker({"localize": ["{bad", "{bad"]})
    with pytest.raises(ValueError, match="still invalid"):
        localize_document(STORY, _english(1), worker, "es")
