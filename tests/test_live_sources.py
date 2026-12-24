"""Tests for source-first verbatim reading: sentence splitting, full X/page/also
resolution, update ordering, unbounded visual chunking, batched full
localization, and per-chunk provenance."""

import json
import wave
from pathlib import Path

import httpx
import pytest

from news_channel.live.cli import resolve_broadcast_mode
from news_channel.live.pipeline import (
    adapt_source_entries,
    chunk_source_entries,
    localize_document,
)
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
            text="A0. A1. A2. A3. A4. A5. A6.",
            sentences=("A0.", "A1.", "A2.", "A3.", "A4.", "A5.", "A6."),
        ),
    ]

    # 3 chunks from entry 0 + 7 chunks from entry 1 = 10 chunks (no 2-beat cap!).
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
                {"sentence_start": 3, "sentence_end": 3, "visual_brief": "Signal trace"},
                {"sentence_start": 4, "sentence_end": 4, "visual_brief": "Clinic room"},
                {"sentence_start": 5, "sentence_end": 5, "visual_brief": "Chip wafer"},
                {"sentence_start": 6, "sentence_end": 6, "visual_brief": "Campus exterior"},
            ],
        }
    )
    # 10 beats splits across 2 localize batches (8 + 2).
    loc_batch_0 = localize_json_response(
        headline="Kaon lanza BCI de habla",
        caption="BCI de habla",
        texts=["ES0.", "ES1.", "ES2.", "EA0.", "EA1.", "EA2.", "EA3.", "EA4."],
    )
    loc_batch_1 = localize_json_response(
        headline="Kaon lanza BCI de habla",
        caption="BCI de habla",
        texts=["EA5.", "EA6."],
    )
    worker = FakeWorker(
        {"chunk": [chunk_resp_0, chunk_resp_1], "localize": [loc_batch_0, loc_batch_1]}
    )

    english = chunk_source_entries(story, entries, worker)
    assert len(english.beats) == 10
    # Verbatim text came straight from entry.sentences, never rewritten.
    assert [b.text for b in english.beats] == [
        "S0. S1.",
        "S2.",
        "S3.",
        "A0.",
        "A1.",
        "A2.",
        "A3.",
        "A4.",
        "A5.",
        "A6.",
    ]
    assert [b.id for b in english.beats] == [f"bci-01-b{i}" for i in range(10)]
    assert english.beats[0].author == "Eddie Chang"
    assert english.beats[0].url == "https://x.com/EddieChangMD/status/100"
    assert english.beats[3].author == "a16z"
    assert english.beats[3].url == "https://x.com/a16z/status/200"
    assert english.beats[3].source_kind == "also"

    spanish = localize_document(story, english, worker, "es")
    assert len([r for r in worker.requests if r["op"] == "localize"]) == 2
    assert [b.id for b in spanish.beats] == [b.id for b in english.beats]
    assert [b.text for b in spanish.beats] == [
        "ES0.",
        "ES1.",
        "ES2.",
        "EA0.",
        "EA1.",
        "EA2.",
        "EA3.",
        "EA4.",
        "EA5.",
        "EA6.",
    ]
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


def test_extract_html_article_strips_faqs_testimonials_and_sidebar_chrome():
    page = """
    <html><head><title>Enzyme discovery</title></head>
    <body>
      <main>
        <p>Researchers at the Broad Institute identified two enzymes that regulate immune receptors on cell surfaces.</p>
        <p>Their proteomics screen showed RNF19A and RNF19B recycle key immune signaling proteins across human cells.</p>
        <p>Collaborators at Calico Life Sciences verified the mechanism in follow-up cellular experiments.</p>
        <section class="faq-section">
          <img src="x.png">
          <p>Is it online or in person? Fully online and open to participants across India.</p>
        </section>
        <div id="student-testimonials">
          <p>I have achieved incredible results and I am so happy with everything I learned here.</p>
        </div>
        <div class="related-posts">
          <p>· Docker Do You Trust Your Agents? Five Quick Ways to Contain Them</p>
        </div>
      </main>
    </body></html>
    """
    title, body = extract_html_article(page)
    assert title == "Enzyme discovery"
    assert "Broad Institute" in body
    assert "Calico Life Sciences" in body
    assert "Is it online or in person" not in body
    assert "incredible results" not in body
    assert "Docker Do You Trust Your Agents" not in body


def test_adapt_source_entries_binds_provenance_and_skips_promos():
    news_story = Story(
        id="bio-01",
        title="Broad Institute enzyme finding",
        synopsis="Two enzymes control immune receptors.",
        url="https://x.com/broadinstitute/status/500",
        room="technology",
    )
    entries = [
        SourceEntry(
            entry_id="e0",
            story_id="bio-01",
            url="https://x.com/broadinstitute/status/500",
            author="Broad Institute",
            handle="@broadinstitute",
            kind="post",
            title="",
            text="We just published our RNF19A study on immune receptors.",
            sentences=("We just published our RNF19A study on immune receptors.",),
        ),
        SourceEntry(
            entry_id="e1",
            story_id="bio-01",
            url="https://medicalxpress.com/news/rnf19a",
            author="medicalxpress.com",
            handle="medicalxpress.com",
            kind="page",
            title="Immune receptor recycling",
            text="Scientists found RNF19A and RNF19B regulate key immune-related receptors.",
            sentences=(
                "Scientists found RNF19A and RNF19B regulate key immune-related receptors.",
            ),
        ),
    ]
    adapted_json = json.dumps(
        {
            "skip": False,
            "skip_reason": "",
            "headline": "Broad Institute uncovers immune receptor switch",
            "caption": "Cell biology breakthrough",
            "beats": [
                {
                    "source_entry_id": "S0",
                    "text": "Researchers at the Broad Institute have published a new study on immune receptors. The work spotlights an enzyme called RNF19A.",
                    "visual_brief": "Modern molecular biology laboratory with glass slides under soft cool lighting",
                },
                {
                    "source_entry_id": "S1",
                    "text": "According to the Medical Xpress report, both RNF19A and RNF19B help recycle immune signaling receptors on the cell surface.",
                    "visual_brief": "Macro artistic visualization of glowing cellular membranes in deep blue light",
                },
            ],
        }
    )
    worker = FakeWorker({"adapt": [adapted_json]})
    result = adapt_source_entries(news_story, entries, worker)
    assert not result.skipped
    assert result.document is not None
    assert len(result.document.beats) == 2
    assert result.document.beats[0].author == "Broad Institute"
    assert result.document.beats[0].url == "https://x.com/broadinstitute/status/500"
    assert result.document.beats[0].source_kind == "post"
    assert result.document.beats[1].author == "medicalxpress.com"
    assert result.document.beats[1].url == "https://medicalxpress.com/news/rnf19a"
    assert result.document.beats[1].source_kind == "page"


def test_produce_stories_adapt_skips_promos_records_provenance_and_has_safety_floor(tmp_path):
    promo = Story(
        id="promo-01",
        title="Join our paid spatial design course",
        synopsis="Register now for our weekend workshop.",
        url="https://x.com/course/status/1",
        room="technology",
    )
    real = Story(
        id="news-01",
        title="Researchers decode immune switch",
        synopsis="Broad Institute publishes new findings.",
        url="https://x.com/broadinstitute/status/2",
        room="technology",
    )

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

    def resolver(story):
        return [
            SourceEntry(
                entry_id=f"{story.id}-s0",
                story_id=story.id,
                url=story.url,
                author="Author",
                handle="@author",
                kind="post",
                title=story.title,
                text=story.synopsis,
                sentences=(story.synopsis,),
            )
        ]

    # Seed source-notes.json to verify skipped promo provenance gets recorded cleanly.
    (tmp_path / "source-notes.json").write_text(
        json.dumps({"pulse": "ai-organizations"}) + "\n", encoding="utf-8"
    )
    # Seed a stale verbatim checkpoint for news-01 (no mode="adapt") to confirm it rebuilds.
    (tmp_path / "news-01-text.json").write_text(
        json.dumps({"languages": {"en": {"story_id": "news-01"}}}) + "\n",
        encoding="utf-8",
    )

    skip_resp = json.dumps(
        {
            "skip": True,
            "skip_reason": "paid course advertisement",
            "headline": "",
            "caption": "",
            "beats": [],
        }
    )
    keep_resp = json.dumps(
        {
            "skip": False,
            "skip_reason": "",
            "headline": "Immune receptor switch decoded",
            "caption": "Broad Institute study",
            "beats": [
                {
                    "source_entry_id": "S0",
                    "text": "Scientists at the Broad Institute have identified how two enzymes regulate immune receptors.",
                    "visual_brief": "Research lab bench with glowing microscopy monitors in the background",
                }
            ],
        }
    )
    loc_resp = localize_json_response(
        texts=["Científicos del Broad Institute han identificado cómo dos enzimas regulan receptores inmunes."]
    )
    worker = FakeWorker({"adapt": [skip_resp, keep_resp], "localize": [loc_resp]})

    bundle = produce_stories(
        [promo, real],
        tmp_path,
        ["en", "es"],
        text_worker=worker,
        media_worker=StubMedia(),
        broadcast_mode="adapt",
        source_resolver=resolver,
    )
    assert len(bundle["channels"]["en"]["beats"]) == 1
    assert bundle["channels"]["en"]["beats"][0]["id"] == "news-01-b0"
    assert [s["story_id"] for s in bundle["channels"]["en"]["stories"]] == ["news-01"]
    notes = json.loads((tmp_path / "source-notes.json").read_text(encoding="utf-8"))
    assert notes["skippedStories"] == [
        {
            "id": "promo-01",
            "title": promo.title,
            "url": promo.url,
            "reason": "paid course advertisement",
        }
    ]

    # Safety floor: if EVERY story is flagged skip, the top story is kept with allow_skip=False.
    floor_dir = tmp_path / "floor"
    floor_worker = FakeWorker(
        {
            "adapt": [skip_resp, keep_resp],
            "localize": [loc_resp],
        }
    )
    floor_bundle = produce_stories(
        [promo],
        floor_dir,
        ["en", "es"],
        text_worker=floor_worker,
        media_worker=StubMedia(),
        broadcast_mode="adapt",
        source_resolver=resolver,
    )
    assert len(floor_bundle["channels"]["en"]["beats"]) == 1
    assert floor_worker.requests[0]["allow_skip"] is True
    assert floor_worker.requests[1]["allow_skip"] is False


def test_resolve_broadcast_mode_defaults_to_adapt_and_respects_legacy_flags():
    class Args:
        def __init__(self, broadcast_mode=None, verbatim=None):
            self.broadcast_mode = broadcast_mode
            self.verbatim = verbatim

    assert resolve_broadcast_mode(Args()) == "adapt"
    assert resolve_broadcast_mode(Args(verbatim=True)) == "verbatim"
    assert resolve_broadcast_mode(Args(verbatim=False)) == "summary"
    assert resolve_broadcast_mode(Args(broadcast_mode="adapt", verbatim=False)) == "adapt"
    assert resolve_broadcast_mode(Args(broadcast_mode="verbatim")) == "verbatim"
    assert resolve_broadcast_mode(Args(broadcast_mode="summary")) == "summary"


@pytest.mark.parametrize(
    ("address", "allowed"),
    [
        ("127.0.0.1", False),
        ("169.254.169.254", False),
        ("10.0.0.5", False),
        ("::1", False),
        ("93.184.216.34", True),
    ],
)
def test_linked_pages_cannot_reach_private_hosts(monkeypatch, address, allowed):
    from news_channel.live import sources

    monkeypatch.setattr(
        sources.socket, "getaddrinfo", lambda *_a, **_k: [(0, 0, 0, "", (address, 443))]
    )
    page = "<html><body><article><p>" + "A public paragraph of reporting. " * 10 + "</p></article></body></html>"

    def handler(request):
        if request.url.path == "/start":
            return httpx.Response(302, headers={"Location": "https://second.test/page"})
        return httpx.Response(200, headers={"Content-Type": "text/html"}, text=page)

    with httpx.Client(
        transport=httpx.MockTransport(handler),
        follow_redirects=True,
        event_hooks={"request": [sources.require_public_host]},
    ) as client:
        result = sources.fetch_web_page("https://first.test/start", client)
    assert (result is not None) is allowed


def test_oversized_and_trickling_pages_are_abandoned(monkeypatch):
    from news_channel.live import sources

    monkeypatch.setattr(sources, "MAX_PAGE_BYTES", 1_000_000)
    sent = []

    def body():
        for _ in range(100):
            sent.append(1)
            yield b"x" * 100_000

    def handler(_request):
        return httpx.Response(200, headers={"Content-Type": "text/html"}, content=body())

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert sources.fetch_web_page("https://big.test/", client) is None
        assert len(sent) < 20  # stopped at the cap, not after the whole body
        sent.clear()
        monkeypatch.setattr(sources, "MAX_PAGE_SECONDS", -1.0)
        assert sources.fetch_web_page("https://slow.test/", client) is None
        assert len(sent) == 1


def test_utility_classes_do_not_hide_the_article():
    from news_channel.live.sources import extract_html_article

    body = "The article body reports what happened in detail. " * 5
    page = (
        f'<main><div class="w-full toc-visible:md:grid-cols-10"><p>{body}</p></div>'
        '<div class="toc md:block"><p>Contents list that should never be read aloud.</p></div></main>'
    )
    _title, text = extract_html_article(page)
    assert "what happened in detail" in text
    assert "Contents list" not in text
