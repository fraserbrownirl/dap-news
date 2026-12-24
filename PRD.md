# Alice’s News — V1 Product and Implementation Requirements

> **Status, 24 December 2026:** this is the target contract, not an implementation-complete claim. The live MVP already uses complete editions, persistent round-robin scheduling, local QVAC text/speech/FLUX imagery, multilingual AAC playback (one `.m4a` per language), replay provenance in descriptors (the browser deliberately shows no replay label, by owner decision on 8 December 2026), and Cloudflare Worker/Durable Object/R2 publication. Stage 2 adds full-depth BBC-style spoken broadcast adaptation (`--broadcast-mode adapt`, default; stripping web boilerplate and skipping pure non-news promos with `source-notes.json` provenance, alongside `--broadcast-mode verbatim|summary`), per-beat `author`/`url` provenance, ordered `also` posts, appended updates, opening-beat newsroom anchor desk framing (`--anchor-desk`, cutting to chunk visuals thereafter), optional beat motion clips (`--animate-beats N` or `-1` for every beat via `QVAC_VIDEO_ENGINE=world` ABot-World 0.5B or Wan 2.1 I2V 14B), parallel CPU or GPU speech (`--speech-workers`, `--overlap-speech`, `QVAC_SPEECH_DEVICE=gpu`), 36-language player labels with RTL (`ar`/`he`), one-off ABot-World studio room transitions (`news-channel studio`, live under permanent `keep/studio/studio-v1/` with explicit `transitionStart`/`narrationStart` scheduling), and the private off-channel live interview studio (`interview/`, supporting Whisper Tiny + `PARAKEET_TRANSCRIBEPSY_250M_EU_Q8_0` and exporting recorded guest/host WAVs into `--interview-inbox` for multilingual dual-voice broadcast segments). Audio-only HLS, moving playlists, hls.js, and their sequence counters remain unimplemented targets. Full-screen was deliberately removed in the accepted UI handoff. The production operator currently overrides the two-hour freshness default to 24 hours because of source-edition age. Use README for exact current commands and verification evidence.

## 1. Product

Alice’s News is an always-available, multilingual web news channel produced entirely by local models through QVAC.

A viewer opens one page and sees:

- a persistent newsroom label and current headline;
- real scrolling news text;
- a relevant editorial illustration that changes as the narration moves between points;
- synchronized narration in the selected language.

The experience should feel like watching a television newsroom. Its primary delivery format is not video. The browser composes audio, images, and HTML text from one shared schedule.

**North Star:** a person can join at any moment, with or without sound, and immediately understand which newsroom is on air, what story is being told, and what is happening now.

V1 is both a working channel and a demonstration of what local QVAC models can produce without a cloud AI service.

## 2. Scope and simplicity rules

V1 includes:

- complete-edition News Pulse ingest;
- local writing, localization, speech, and story imagery;
- synchronized browser presentation;
- English, Spanish, French, and any explicitly configured African language with a working QVAC speech profile;
- continuous scheduling, failure preservation, and labeled replays;
- one GPU producer plus a Cloudflare Worker with static assets, Durable Objects, and R2;
- automated technical and playback tests.

V1 does not include:

- a burned-in video stream or per-language video encoding;
- a production MP3/Icecast service;
- live or per-viewer model inference;
- speech-to-text verification, model judging, back-translation checks, or image-quality models;
- a routine human approval or quality-review step;
- lip sync, generated video, advertising, or social posting;
- per-viewer encoders.

Production uses the selected models’ output as delivered. Reject only malformed protocol responses or technically unusable files. Do not build a semantic quality-control subsystem.

## 3. Architecture

```text
                         Cloudflare
              ┌────────────────────────────────┐
              │ Worker assets: web application │
              │ Worker: API and live playlists │
              │ Durable Object: channel clock  │
              └───────────────┬────────────────┘
                              │
                              ▼
                    R2 immutable edition assets
          audio segments / timelines / images / descriptors
                              ▲
                              │ authenticated publication
              ┌───────────────┴────────────────┐
              │ One private GPU producer       │
              │ Python: ingest and scheduling  │
              │ Node worker: pinned QVAC SDK   │
              │ FFmpeg: audio packaging only   │
              └────────────────────────────────┘
```

Only the producer loads model weights. Viewers never contact it.

Cloudflare Worker static assets serve the player. The same Worker serves the authenticated media/generation publisher endpoints and public channel status. One Durable Object is the single coordinator for the current generation, schedule, and sequence counters. Its scheduled alarm advances visit boundaries even when no viewer or producer is connected. R2 stores all immutable public assets and committed descriptors.

The producer is disposable. Losing it must not remove published assets or interrupt the Cloudflare-hosted player and schedule. Provisioning scripts must be able to reconstruct it.

## 4. Editorial input and scheduling

### 4.1 Complete editions

One complete topic-feed edition occupies one newsroom visit. Preserve every accepted item and its source order. Never switch rooms during that visit, including for Security or Top 20.

Use the configured News Pulse base URL:

1. Prefer `GET /api/v1/latest.json` and use `pulses.json` for catalog metadata.
2. Group items by `pulse` and `editionAt`.
3. Use complete, unique `rank` values for ordering; otherwise retain source-array order.
4. Fall back per topic to `/feeds/{slug}.xml` when JSON is unavailable or omits a required topic.
5. Use `/feeds/all.xml` only when topic and edition identity can be recovered unambiguously.

Normalize `id`, `pulse`, `editionAt`, `rank`, `title`, `synopsis`, `whyItMatters`, `url`, `also`, and `image`. Preserve the raw source snapshot.

Build the edition key from pulse plus `editionAt`. For an undated edition, use pulse plus a digest of its ordered canonical item IDs. To match JSON and RSS identities, retain the RSS GUID and derive the documented JSON ID where possible: the first 16 hexadecimal characters of SHA-256 over `pulse + "\n" + guid`.

A repeated snapshot creates one edition. A cross-listed story in a different complete edition is not removed.

### 4.2 Freshness without a growing backlog

Keep only the newest unstarted edition for each pulse. A newer observed edition supersedes an older pending or prepared edition for that pulse; it never interrupts an airing visit.

At a visit boundary, select the next eligible pulse using round-robin among pulses with ready editions. Preserve complete editions and story order. This avoids permanent starvation of feeds that happen to appear late in a combined snapshot.

The producer applies this rule and submits at most one next candidate to Cloudflare. The Durable Object does not independently reorder editions: at the boundary it promotes the accepted candidate or selects a replay.

Default freshness limit: two hours from source `editionAt`, or persisted first-observed time when undated. Check expiry before preparation and before scheduling. Expire an unstarted edition as a whole. An airing edition always finishes.

If no fresh edition is ready, schedule a retained edition as a replay. Its metadata must record the original edition time. (Status: the browser deliberately does not show a replay label.) Replays may reference the original immutable assets again; do not copy media solely to create a new airing.

## 5. Local QVAC production

### 5.1 Runtime

Pin `@qvac/sdk` **0.26.0**, its package lock, model sources/revisions, local cache paths, and companion files in provisioning configuration.

Initial profiles:

| Task | Profile |
| --- | --- |
| English writing and visual briefs | Qwen3.5 9B multimodal Q4_K_M (Qwen4 is explicitly excluded) |
| Spanish and French localization | The same local Qwen model |
| African-language localization | TranslatePsy-AfriNano or AfriSLM, selected by configured language pair |
| Speech | Supertonic 3 for the shared English/Spanish/French profile; CosyVoice3 is an alternate QVAC profile |
| Story illustrations | Qwen-Image-2.1 Q4_K |
| Lower-capacity image profile | FLUX.2 Klein 4B |
| CI speech | Existing deterministic mock backend only |

Start with the smallest suitable AfriNano/AfriSLM profile. An African language becomes publicly selectable only when configuration supplies both a TranslatePsy pair and a QVAC speech profile for it. Do not claim that translation coverage alone provides spoken-language coverage.

The production path uses local QVAC speech. Do not enable CPU Kokoro, Piper, MMS, mock speech, or cloud model calls as an implicit production fallback. Compatibility commands may retain legacy engines outside the QVAC production path.

Run model inference on the producer. Process one story at a time. Serialize model-family use where memory requires it. A saved edition and installed weights must be sufficient to build with external AI and feed networking disabled.

### 5.2 Worker boundary

Start one Node worker from Python. Exchange one JSON object per line over stdin/stdout, with logs on stderr and binary media on disk. Every response echoes its request ID.

Operations:

- `write`: one source item to canonical English story sentences and visual beats.
- `localize`: one canonical story to one target language, retaining every beat ID.
- `speak`: one localized beat to one mono PCM WAV at 24 kHz.
- `plate`: one visual brief and room style to one image file.

A configurable deadline covers each operation. A malformed response may be retried once with the same input. A worker crash, repeated malformed response, missing required output, or undecodable required audio fails preparation of that edition. Image failure alone falls back to an existing still.

There is no transcription, semantic scoring, model-based judging, or routine human review after generation.

## 6. Story chunking and visual beats

### 6.1 One request produces text and beats

The feed item is the story boundary. Do not mechanically split source text by token or word count.

`write` returns exactly:

```json
{
  "story_id": "robotics-04",
  "headline": "Humanoid robot enters warehouse trials",
  "caption": "Warehouse robot trial",
  "sentences": [
    "A robotics company has begun testing its humanoid robot in a commercial warehouse.",
    "The trial involves moving packages between storage and dispatch areas.",
    "The company says the next phase will measure reliability over longer shifts."
  ],
  "beats": [
    {
      "beat_id": "robotics-04-b1",
      "sentence_start": 0,
      "sentence_end": 1,
      "visual_brief": "Editorial illustration of a humanoid robot carrying packages in a warehouse, no lettering"
    },
    {
      "beat_id": "robotics-04-b2",
      "sentence_start": 2,
      "sentence_end": 2,
      "visual_brief": "Editorial illustration of the robot working through successive warehouse shifts, no lettering"
    }
  ]
}
```

The model itself returns beats that carry their own sentences (`{"beats": [{"sentences": [...], "visual_brief": "..."}]}`), so coverage and order are structural; Python flattens that into the form above. Sentence ranges are inclusive, zero-based, contiguous, and cover the story exactly once. Python assigns a deterministic beat ID if the model omits one; localized output always uses that assigned ID.

Chunking rules:

- split only at sentence boundaries;
- group one point or closely related sentences;
- aim for a visual change every 10–15 seconds;
- use one beat for a short item;
- never divide a sentence merely to hit a timing target;
- reuse a preceding story image when a new image would add no meaningful visual information.

The visual brief must derive from the supplied story and describe an illustration without lettering. Do not introduce reportage through the image prompt.

### 6.2 Narration determines timing

For each beat, synthesize every configured language. Measure duration from decoded sample count, not text length.

Each language keeps its natural decoded narration duration. Do not pad shorter speech with silence. Beat IDs and image references are shared, while each language has its own measured beat boundaries. A language switch maps the current beat ID and within-beat fraction into the target language.

Accumulate beat boundaries once for the edition:

```json
{
  "beat_id": "robotics-04-b2",
  "start_sec": 12.3,
  "end_sec": 22.9,
  "image": "images/robotics-04-b2.avif"
}
```

All languages share story and beat IDs and image references. Localized timelines contain different text, audio URLs, and natural measured `start_sec`/`end_sec` values.

Python generates short room-handoff text from deterministic templates. Handoffs occupy their own timed slots and use the same scheduling path as story beats.

## 7. Edition bundle and audio packaging

A ready edition is one immutable bundle:

```text
editions/{edition-id}/
├── edition.json
├── source.json
├── source-notes.json
├── timelines/
│   ├── en.json
│   ├── es.json
│   └── fr.json
├── audio/
│   ├── en/...
│   ├── es/...
│   └── fr/...
└── images/...
```

`edition.json` contains edition identity, room, original edition time, ordered stories, shared beats, enabled languages, asset URLs, byte sizes, SHA-256 digests, model profiles, and total duration.

Each localized timeline contains room labels, headline, caption, ordered beat text, and its natural narration timings. Original reporting links remain attached to each story. Record the feed’s exact license wording and retrieval time in `source-notes.json`.

Optional provider attribution must not appear in spoken copy, images, public text, or user-facing documentation. Original reporting links remain public where the interface offers a source link.

Package narration as audio-only HLS using AAC in fragmented MP4, with a common initial segment and approximately four-second media segments. Use one timebase and identical segment boundaries for every language. Image changes do not need to align with audio segments.

Decode the packaged audio and parse every timeline before publication. These are technical integrity checks, not editorial or speech-quality gates.

## 8. Browser player

### 8.1 Presentation

Serve a responsive page at `/` with:

- upper story image with restrained cuts or crossfades;
- persistent newsroom label and current headline;
- real HTML scrolling text and a readable final-line hold;
- source link for the current story;
- labeled play/pause, sound, language, and fullscreen controls;
- a visible live or replay state and original edition time for replays.

On phones, keep the image, headline, text, and controls usable within the visible viewport and safe areas. On desktop, center the newsroom presentation with adjacent or stacked controls.

Text must remain selectable and accessible. Provide a readable current-story transcript. Do not announce every scrolling update through an assertive screen-reader live region. Support keyboard navigation, visible focus, reduced motion, and high-contrast text.

### 8.2 Audio

Use a media element with `autoplay muted playsinline`. Prefer native HLS on Safari and a pinned hls.js version where Media Source Extensions are supported. Set `liveSyncDurationCount: 2`.

Handle the `play()` promise. If autoplay is blocked, show an explicit Play control. Unmute only after a user gesture. Reconnect temporary failures with bounded exponential backoff and a visible reconnecting state.

A deliberate pause freezes local presentation. Resume returns to the live edge unless the player explicitly supports a retained timeshift position.

### 8.3 One clock for sound, text, and images

While audio is playing, the audio program timestamp is the presentation clock. Do not advance the edition using accumulated JavaScript timer intervals.

Map the HLS `EXT-X-PROGRAM-DATE-TIME` position to the current edition and relative beat position. On every rendered frame or meaningful playback event:

1. find the current story and beat;
2. display its localized text;
3. display its referenced image;
4. update room, headline, source, and replay state;
5. preload the next image.

Raw media-element `currentTime` alone is insufficient when the live playlist window moves; retain its mapping to program time.

After tab suspension, phone sleep, reconnection, or buffering, recalculate the complete presentation from the restored program position. Do not replay queued animation events.

Muted playback continues to use the audio clock. If autoplay is completely blocked, a read-only presentation may follow the origin’s live clock until the viewer presses Play.

### 8.4 Language switching

The picker lists only configured languages available for the current schedule. A valid explicit `?lang=` value overrides stored preference; otherwise persist selection locally.

On selection:

1. capture the current program timestamp and play/mute state;
2. load the target localized timeline and audio playlist;
3. seek to the matching program timestamp once seekable;
4. restore play/mute state;
5. retain the current story and shared image.

If that timestamp has left the live window, join the target at the live edge. If loading fails, remain on the preceding language and announce the error. The target should be within one audio segment of the captured position. A language change must not invoke the producer.

## 9. Publication and continuous playout

### 9.1 Publish complete bundles only

The producer:

1. reserves an edition ID and immutable object keys;
2. uploads every required asset;
3. performs a cache-busted public HEAD until it returns 200 with the expected size, using bounded retries;
4. submits an authenticated generation descriptor to the Worker.

The publisher authenticates requests, validates descriptor shape and allowed object prefixes, and rejects stale or reused generation IDs. Failed uploads or unresolved assets create no public reference.

The Durable Object stores the pending generation and atomically advances one current-generation pointer at a visit boundary. All language playlists and public status derive from that same committed generation.

### 9.2 Live audio playlists

Serve the most recent 20 available audio segments per language. Maintain monotonically increasing media sequence numbers across visits, even when replaying an existing asset URL.

Include `EXT-X-PROGRAM-DATE-TIME`, a common sufficient `EXT-X-TARGETDURATION`, and discontinuities where media timestamps reset. Advance discontinuity sequence counters as boundaries leave the window. Do not emit `EXT-X-ENDLIST` for the live channel.

Cache live playlists and public status for one second. Serve immutable audio, images, timelines, and descriptors with long-lived immutable caching. Use a separate media hostname for R2 and configure CORS for the actual site and local development origins, including GET/HEAD, Range, and exposed Content-Length/Content-Range.

### 9.3 Retention and recovery

Declare every R2 prefix and its lifecycle in deployment configuration. Use expiring prefixes for ordinary editions and an explicitly permanent prefix for the retained emergency replay bundle.

Promote a verified fallback bundle to the permanent prefix before its assets expire. Update its reference only after every required asset is available. Ordinary application paths issue no R2 DELETE requests.

Persist each committed descriptor and the channel’s sequence high-water mark in R2. On coordinator reconstruction, resume at or beyond the last advertised sequence without republishing a partial generation.

No Hostinger backup is an authoritative copy. Model caches and scratch files are disposable; R2 and reproducible provisioning hold recovery state.

## 10. Configuration and commands

Extend the existing YAML loader rather than creating a second configuration system.

```yaml
qvac:
  worker: ["node", "worker/qvac.mjs"]
  text_profile: qwen3_5_9b_q4_k_m
  speech_profile: supertonic3
  image_profile: qwen_image_2_1
  deadlines_sec: {write: 120, localize: 120, speak: 180, plate: 120}
playout:
  state_path: data/editions.sqlite
  poll_interval_sec: 300
  freshness_sec: 7200
  segment_duration_sec: 4
  live_window_segments: 20
languages:
  - {code: en, label: English, translator: qwen, voice: default}
  - {code: es, label: Español, translator: qwen, voice: default}
  - {code: fr, label: Français, translator: qwen, voice: default}
cloudflare:
  site_origin: ""
  media_base: ""
  publisher_url: ""
```

African-language entries name their `translatepsy` profile and explicit QVAC voice profile. Do not enable a placeholder language without both.

Commands:

- `news-channel ingest`: fetch and print normalized editions without removing queue entries.
- `news-channel run --edition-file PATH --no-promote`: build a saved single-pulse edition through the normal preparation path into a staging directory.
- `news-channel preview --edition PATH`: serve the browser player and a completed bundle on loopback without contacting Cloudflare.
- `news-channel air`: continuously poll, prepare, publish, and reconcile editions.
- `news-channel stream`: retain the legacy MP3 development command, but do not deploy it as part of v1.
- `news-channel distribute --dry-run`: retain the legacy entry point; distribution is outside v1 playout.

A saved-file preview must not consume the continuous queue or publish a generation. Missing required media returns nonzero. Existing fixture tests and documented legacy commands should remain working unless deliberately migrated with equivalent coverage.

## 11. Failure behavior

| Condition | Required behavior |
| --- | --- |
| Current edition airing, next build fails | Current presentation and schedule remain intact |
| Required text or speech fails | Edition remains unready and eligible for retry until expired or superseded |
| Image generation fails | Use the previous relevant story image or configured room still |
| Language not configured for an edition | Do not advertise it for that edition |
| Producer offline | Cloudflare continues the current schedule and retained replays |
| No fresh ready edition | Schedule a clearly labeled replay |
| Public asset verification fails | Publish no reference to that asset |
| Player cannot load a language | Restore the previous language and announce the error |
| Phone resumes after suspension | Recompute story, text, and image from current program time |

No editorial or model-output failure requires routine human approval. Infrastructure replacement follows the reproducible provisioning and recovery commands rather than a manual content-review process.

## 12. Acceptance

### Saved local production

With provisioned weights and a saved two-story edition, disable feed and external AI networking. Build real localized text, real QVAC narration for every enabled language, and at least one generated image. Confirm the output bundle opens in the local player without contacting the producer.

### Beat timing

Use unequal narration lengths and at least one three-sentence story. Verify that:

- sentence ranges are contiguous and ordered;
- every language shares beat IDs and image references while keeping its own measured beat boundaries;
- the first image appears at story start;
- the second image begins at the measured first-beat end;
- shorter languages keep natural narration durations without inserted silence;
- the next room’s text begins on its scheduled boundary;
- an image failure produces a usable still without delaying audio.

### Viewer behavior

Exercise muted entry, blocked autoplay, tap-to-unmute, deliberate pause/resume, reconnect, tab suspension, portrait rotation, and mid-story language changes. Verify that sound, text, story, and image agree after each transition and that an expired position rejoins live.

### Scheduling and failure

Supply repeated editions, same-refresh ties, a newer edition superseding an unstarted one, and editions from every configured pulse. Verify complete source order within visits and round-robin progress across ready pulses. Expire an unstarted visit with a simulated clock. Fail preparation and confirm that the current generation remains playable and a replay is labeled.

### Enabled African language

For each African language enabled in release configuration, run a saved story through its configured TranslatePsy and QVAC speech profiles. Confirm its localized timeline and audio are published and selectable through the same language-switching path. Do not enable additional languages as text-only within the spoken picker.

### Delivery

Using staging Cloudflare configuration, run 1,000 simulated viewers for 15 minutes, including a language switch and edition handoff. Require zero missing published assets and no requests for model inference or media bytes reaching the GPU producer. Record playlist latency, cache behavior, and producer preparation time.

Target preparation capacity is at most 45 seconds of wall time per 60 seconds of playable audio. If exceeded, benchmark FLUX.2 Klein or fewer visual beats before increasing hardware.

## 13. Implementation order

1. **Canonical editions:** normalized ingest, stable identity, per-pulse superseding state, round-robin scheduling, and saved-edition fixtures.
2. **QVAC worker:** pinned worker, `write`, `localize`, `speak`, and `plate`, with real saved-edition output and deterministic CI doubles.
3. **Shared timeline:** beat chunking, decoded durations, aligned localized audio, HLS audio packaging, and immutable bundle manifests.
4. **Browser player:** local preview first; then synchronized images/text, language switching, accessibility, reconnection, and replay presentation.
5. **Cloudflare publication:** authenticated Worker, one Durable Object coordinator, R2 lifecycle/CORS, continuous `air`, recovery descriptors, and staging delivery tests.
6. **Release evidence:** run the existing pytest suite and every acceptance scenario above. Record enabled model profiles, language list, preparation ratio, and any infrastructure-dependent checks not yet run.

The v1 release is the autonomous local-QVAC newsroom and its browser-composed channel—not a legacy video pipeline with additional features attached.
