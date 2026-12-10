"""Tests for source-first verbatim reading: sentence splitting, full X/page/also
resolution, update ordering, unbounded visual chunking, batched full
localization, and per-chunk provenance."""

import json
import wave
from pathlib import Path

import httpx

from news_channel.live.pipeline import chunk_source_entries, localize_document
from news_channel.live.producer import produce_stories
from news_channel.live.queue import EditionQueue
from news_channel.live.sources import (
    SourceEntry,
    extract_html_article,
    order_story_urls_with_updates,
    resolve_story_sources,
    split_sentences,
)
from news_channel.live.types import Story
from tests.fakes import FakeWorker, localize_json_response


def test_split_sentences_preserves_verbatim_words_and_abbreviations():
    raw = (
        "Dr. Eddie Chang raised $265.5M in the U.S. today.\n\n"
        "His team mapped 1,000 patients at UCSF. Did it work? Yes!\n"
        "https://t.co/AbCdEf1234"
    )
    sentences = split_sentences(raw)
    assert sentences == [
        "Dr. Eddie Chang raised $265.5M in the U.S. today.",
        "His team mapped 1,000 patients at UCSF.",
        "Did it work?",
        "Yes!",
    ]


def test_extract_html_article_strips_chrome_and_keeps_article_paragraphs():
    page = """
    <html><head><title>Decipher the neural code</title><style>.x{}</style></head>
    <body>
      <nav>Home About Subscribe</nav>
      <article>
        <p>First real paragraph of the essay with enough words to be kept cleanly.</p>
        <p>Second real paragraph describing the clinical hardware milestone in detail.</p>
        <p>Third real paragraph explaining the long-term research goals and context.</p>
      </article>
      <footer>Copyright 2026</footer>
    </body></html>
    """
    title, body = extract_html_article(page)
    assert title == "Decipher the neural code"
    assert "Home About" not in body
    assert "Copyright" not in body
    assert "First real paragraph" in body
    assert "Third real paragraph" in body


def test_resolve_story_sources_reads_primary_linked_page_and_also_in_order():
    story = Story(
        id="bci-01",
        title="Kaon launches",
        synopsis="Fallback blurb.",
        url="https://x.com/EddieChangMD/status/100",
        also=(
            "https://x.com/a16z/status/200",
            "https://x.com/KaonBrain/status/300",
        ),
        room="planet",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://api.fxtwitter.com/EddieChangMD/status/100":
            return httpx.Response(
                200,
                json={
                    "tweet": {
                        "author": {"name": "Eddie Chang", "screen_name": "EddieChangMD"},
                        "text": (
                            "We are launching Kaon today. Read our full essay:\n"
                            "https://eddiechangmd.substack.com/p/neural-code"
                        ),
                    }
                },
            )
        if url == "https://eddiechangmd.substack.com/p/neural-code":
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html; charset=utf-8"},
                text=(
                    "<html><head><title>Neural Code</title></head><body><article>"
                    "<p>Essay sentence one explaining how speech decoding works across cortex.</p>"
                    "<p>Essay sentence two explaining chronic wireless recording stability.</p>"
                    "</article></body></html>"
                ),
            )
        if url == "https://api.fxtwitter.com/a16z/status/200":
            return httpx.Response(
                200,
                json={
                    "tweet": {
                        "author": {"name": "a16z", "screen_name": "a16z"},
                        "text": "We are proud to lead Kaon's Series A. First-principles hardware.",
                    }
                },
            )
        if url == "https://api.fxtwitter.com/KaonBrain/status/300":
            return httpx.Response(
                200,
                json={
                    "tweet": {
                        "author": {"name": "Kaon", "screen_name": "KaonBrain"},
                        "text": "Our mission is restoring speech to patients.",
                    }
                },
            )
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        entries = resolve_story_sources(story, client=client)

    assert [(e.kind, e.author, e.url) for e in entries] == [
        ("post", "Eddie Chang", "https://x.com/EddieChangMD/status/100"),
        ("page", "eddiechangmd.substack.com", "https://eddiechangmd.substack.com/p/neural-code"),
        ("also", "a16z", "https://x.com/a16z/status/200"),
        ("also", "Kaon", "https://x.com/KaonBrain/status/300"),
    ]
    assert entries[0].sentences == ("We are launching Kaon today.", "Read our full essay:")
    assert len(entries[1].sentences) == 2


def test_updates_append_after_earlier_posts_instead_of_replacing(tmp_path):
    queue = EditionQueue(tmp_path / "queue.db")
    queue.record_story_sources("robotics", "story-1", ["https://x.com/lab/status/10"])
    prior = queue.prior_story_sources("robotics", "story-1")
    assert prior == ["https://x.com/lab/status/10"]

    updated_story = Story(
        id="story-1",
        title="Later update headline",
        synopsis="Update synopsis",
        url="https://x.com/lab/status/20",
        also=("https://x.com/commenter/status/30",),
    )
    ordered = order_story_urls_with_updates(updated_story, prior)
    assert ordered == [
        ("https://x.com/lab/status/10", "post"),
        ("https://x.com/lab/status/20", "update"),
        ("https://x.com/commenter/status/30", "also"),
    ]


def test_unbounded_verbatim_chunking_and_batched_full_localization():
    story = Story(
        id="bci-01",
        title="Kaon launches",
        synopsis="Fallback",
        url="https://x.com/EddieChangMD/status/100",
        room="planet",
    )
    entries = [
        SourceEntry(
            entry_id="bci-01-s0",
            story_id="bci-01",
            url="https://x.com/EddieChangMD/status/100",
            author="Eddie Chang",
            handle="@EddieChangMD",
            kind="post",
            title="Kaon launches",
            text="S0. S1. S2. S3.",
            sentences=("S0.", "S1.", "S2.", "S3."),
        ),
        SourceEntry(
            entry_id="bci-01-s1",
            story_id="bci-01",
            url="https://x.com/a16z/status/200",
            author="a16z",
            handle="@a16z",
            kind="also",
            title="Kaon launches",
            text="A0. A1. A2.",
            sentences=("A0.", "A1.", "A2."),
        ),
    ]

    # 3 chunks from entry 0 + 3 chunks from entry 1 = 6 chunks (no 2-beat cap!).
    chunk_resp_0 = json.dumps(
        {
            "headline": "Kaon launches speech BCI",
            "caption": "Speech BCI",
            "chunks": [
                {"sentence_start": 0, "sentence_end": 1, "visual_brief": "Lab scene"},
                {"sentence_start": 2, "sentence_end": 2, "visual_brief": "Neural array"},
                {"sentence_start": 3, "sentence_end": 3, "visual_brief": "Patient room"},
            ],
        }
    )
    chunk_resp_1 = json.dumps(
        {
            "headline": "a16z backs Kaon",
            "caption": "a16z backing",
            "chunks": [
                {"sentence_start": 0, "sentence_end": 0, "visual_brief": "Hardware bench"},
                {"sentence_start": 1, "sentence_end": 1, "visual_brief": "Cleanroom"},
                {"sentence_start": 2, "sentence_end": 2, "visual_brief": "Team meeting"},
            ],
        }
    )
    # 6 beats splits across 2 localize batches (4 + 2).
    loc_batch_0 = localize_json_response(
        headline="Kaon lanza BCI de habla",
        caption="BCI de habla",
        texts=["ES0.", "ES1.", "ES2.", "EA0."],
    )
    loc_batch_1 = localize_json_response(
        headline="Kaon lanza BCI de habla",
        caption="BCI de habla",
        texts=["EA1.", "EA2."],
    )
    worker = FakeWorker(
        {"chunk": [chunk_resp_0, chunk_resp_1], "localize": [loc_batch_0, loc_batch_1]}
    )

    english = chunk_source_entries(story, entries, worker)
    assert len(english.beats) == 6
    # Verbatim text came straight from entry.sentences, never rewritten.
    assert [b.text for b in english.beats] == ["S0. S1.", "S2.", "S3.", "A0.", "A1.", "A2."]
    assert [b.id for b in english.beats] == [f"bci-01-b{i}" for i in range(6)]
    assert english.beats[0].author == "Eddie Chang"
    assert english.beats[0].url == "https://x.com/EddieChangMD/status/100"
    assert english.beats[3].author == "a16z"
    assert english.beats[3].url == "https://x.com/a16z/status/200"
    assert english.beats[3].source_kind == "also"

    spanish = localize_document(story, english, worker, "es")
    assert len([r for r in worker.requests if r["op"] == "localize"]) == 2
    assert [b.id for b in spanish.beats] == [b.id for b in english.beats]
    assert [b.text for b in spanish.beats] == ["ES0.", "ES1.", "ES2.", "EA0.", "EA1.", "EA2."]
    assert spanish.beats[3].author == "a16z"
    assert spanish.beats[3].url == "https://x.com/a16z/status/200"


def test_produce_stories_verbatim_persists_per_chunk_provenance_and_resumes(tmp_path):
    story = Story(
        id="bci-01",
        title="Kaon launches",
        synopsis="First verbatim sentence. Second verbatim sentence.",
        url="https://x.com/EddieChangMD/status/100",
        room="planet",
    )
    entries = [
        SourceEntry(
            entry_id="bci-01-s0",
            story_id="bci-01",
            url="https://x.com/EddieChangMD/status/100",
            author="Eddie Chang",
            handle="@EddieChangMD",
            kind="post",
            title="Kaon launches",
            text="First verbatim sentence. Second verbatim sentence.",
            sentences=("First verbatim sentence.", "Second verbatim sentence."),
        ),
        SourceEntry(
            entry_id="bci-01-s1",
            story_id="bci-01",
            url="https://example.org/essay",
            author="example.org",
            handle="example.org",
            kind="page",
            title="Essay",
            text="Third sentence from the linked essay.",
            sentences=("Third sentence from the linked essay.",),
        ),
    ]

    class StubMedia:
        def start(self):
            pass

        def close(self):
            pass

        def request(self, payload, timeout=None):
            op = payload["op"]
            if op == "speak":
                path = Path(payload["output"])
                path.parent.mkdir(parents=True, exist_ok=True)
                with wave.open(str(path), "wb") as out:
                    out.setnchannels(1)
                    out.setsampwidth(2)
                    out.setframerate(24000)
                    out.writeframes(b"\0\0" * 24000)
                return {"ok": True, "result": {"path": str(path), "durationSeconds": 1.0}}
            if op == "plate":
                path = Path(payload["output"])
                path.write_bytes(b"png")
                return {"ok": True, "result": {"path": str(path)}}
            return {"ok": True, "result": {"released": payload.get("family")}}

    chunk0 = json.dumps(
        {
            "headline": "Kaon launches",
            "caption": "Kaon",
            "chunks": [
                {"sentence_start": 0, "sentence_end": 1, "visual_brief": "Brain lab"},
            ],
        }
    )
    chunk1 = json.dumps(
        {
            "headline": "Essay",
            "caption": "Essay",
            "chunks": [
                {"sentence_start": 0, "sentence_end": 0, "visual_brief": "Research notebook"},
            ],
        }
    )
    loc = localize_json_response(texts=["Primera y segunda.", "Tercera del ensayo."])
    text_worker = FakeWorker({"chunk": [chunk0, chunk1], "localize": [loc]})
    resolve_calls = []

    def resolver(s):
        resolve_calls.append(s.id)
        return entries

    bundle = produce_stories(
        [story],
        tmp_path,
        ["en", "es"],
        text_worker=text_worker,
        media_worker=StubMedia(),
        verbatim=True,
        source_resolver=resolver,
    )
    en_beats = bundle["channels"]["en"]["beats"]
    es_beats = bundle["channels"]["es"]["beats"]
    assert len(en_beats) == 2
    assert en_beats[0]["author"] == "Eddie Chang"
    assert en_beats[0]["url"] == "https://x.com/EddieChangMD/status/100"
    assert en_beats[1]["author"] == "example.org"
    assert en_beats[1]["url"] == "https://example.org/essay"
    assert es_beats[1]["url"] == "https://example.org/essay"
    assert (tmp_path / "bci-01-sources.json").is_file()

    # Resuming from checkpoints skips both HTTP source resolution and model calls.
    idle_worker = FakeWorker({})
    produce_stories(
        [story],
        tmp_path,
        ["en", "es"],
        text_worker=idle_worker,
        media_worker=StubMedia(),
        verbatim=True,
        source_resolver=resolver,
    )
    assert resolve_calls == ["bci-01"]
    assert idle_worker.requests == []
