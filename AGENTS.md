# Agent guide — DAP.news / Alice’s News Channel

Read [README.md](README.md) for the exact operator commands and [PRD.md](PRD.md) for the target contract. The PRD is not a statement that every target is implemented. Its status preface and the README’s **Current boundaries** are authoritative about remaining work. Historical assignments in `docs/archive/` are reference material, not instructions.

## Current product and safety

The working MVP is a browser-composed channel with local QVAC text, localization, speech, and beat imagery. Production currently publishes one AAC (`.m4a`) narration file per language per edition (not HLS; beat WAVs remain the timing source, and the WAV is published only if ffmpeg is missing or fails) and WebP beat illustrations (falling back to PNG if ffmpeg is missing or fails). Viewers use Cloudflare only; they never contact the producer.

Production is live at `https://dap.news`. Use staging for publication and recovery tests. Never point fixture editions or smoke tests at production. Do not deploy straight to production without staging evidence.

Exactly one producer may publish to a channel. Before starting or restarting, inspect `pgrep -af "news-channel air"` and follow the README’s established output directory, port, freshness window, and token path. Do not start a second output directory against production, use broad process kills, delete queue state, or restart merely because a packet is still generating.

Publisher tokens live in Cloudflare secrets and gitignored mode-0600 files under `data/`. Never print or commit them. Keep `data/`, `output/`, model caches, and `node_modules/` out of Git. Do not run `npm audit fix --force`: the currently suggested remediation can change the pinned QVAC SDK. Assess dependency advisories against the pinned runtime and test a compatible upgrade explicitly.

## Editorial input and scheduling

One complete topic-feed edition occupies one newsroom visit. Preserve every accepted news item in source order and never interrupt a visit (in default `adapt` broadcast mode, pure non-news promotional pages such as course/hackathon ads may be skipped in the single `op: "adapt"` pass and recorded in `source-notes.json`, with a safety floor that never leaves an edition empty). Keep only the newest unstarted edition per pulse, claim and schedule pulses round-robin (with a bounded per-edition retry cap), apply expiry before preparation and scheduling, and record the original edition time in replay descriptors. The browser never shows a replay label (owner decision, 8 December 2026).

Use the configured News Pulse base URL. Read exact license wording from `/api/v1/index.json`, prefer `/api/v1/latest.json`, and fall back per topic to `/feeds/{slug}.xml` when latest JSON fails or omits a topic (RSS XML parsing is size-capped and rejects `DOCTYPE`/`ENTITY` declarations; linked pages are capped at 2 MB and 30 s and may not resolve to private hosts). Use combined RSS only when pulse and edition identity are unambiguous. Preserve raw source snapshots, canonical item identity, and original reporting links. Write `edition.json`, `source.json`, and `source-notes.json` for every prepared edition.

Record exact license wording in source notes. Omit optional provider credits from speech, text, graphics, and user-facing documentation. Do not confuse a source link with optional provider attribution.

A ready edition selected for air must supply the bundle for that same edition ID. Checkpoint current and pending generations. Preserve restart behavior with regression tests, including a pre-existing ready edition and a pending generation.

## Local QVAC production

Pin `@qvac/sdk` 0.26.0 and its lockfile. The current production profiles are Qwen3.5 9B for verbatim chunking/writing and localization, Supertonic 3 at 24 kHz for multilingual speech (parallelizable across languages via `--speech-workers`; on the GPU host `QVAC_SPEECH_DEVICE=gpu` with an explicit `--speech-threads` cap), and step-distilled FLUX.2 Klein 4B at 4 steps for shared beat imagery. Optional Stage 2 passes use ABot-World 0.5B (`QVAC_VIDEO_ENGINE=world`) or Wan 2.1 I2V 14B (`--animate-beats N`, `-1` for every beat), ABot-World 0.5B (`news-channel studio`), and Whisper Tiny / TranscribePsy2 EU (`--asr transcribepsy-eu`) + Silero VAD + Llama 3.2 1B / Qwen3.5 9B for the private off-channel `interview/` prototype. Qwen4 and OpenCode are excluded. Only the producer (or the private interview server) loads models.

Production is autonomous and uses model output as delivered. Do not add routine human review, transcription checks, model judging, back-translation, semantic quality control, or image-quality models. Handle malformed protocol responses and technically unusable files only. Mock speech and other legacy speech engines are not production fallbacks.

Chunk only at final English sentence boundaries. In broadcast-adaptation mode (`--broadcast-mode adapt`, default), Python resolves the primary source post, cleaned linked article body (stripping nav/FAQ/testimonial/sidebar chrome), `also` posts, and later updates in source order, then asks Qwen in a single `op: "adapt"` pass to either skip pure non-news promotional items or adapt the full substance into spoken BBC-style broadcast beats (1:1 on screen and in audio, with attributed third-person voice, smooth transitions, wordless cinematic visual briefs, and `source_entry_id` provenance binding Python uses to attach exact `author`/`url`/`source_kind`), and translates full beat text without summarizing. Raw verbatim sentence chunking (`--broadcast-mode verbatim`, `op: "chunk"`) and legacy summary mode (`--broadcast-mode summary`, `op: "write"`) remain selectable. Visual briefs describe wordless scenes: no headlines, captions, labels, signs, maps, charts, or split panels. Generate narration from localized text and derive per-language timings from decoded samples without silence padding. Image failure uses a room still; optional beat video failure keeps the still as poster and fallback. Load each model family once per edition (text, then speech by language, then images, then optional video). Name media files by content digest and checkpoint story text (keyed by mode) so an interrupted edition resumes without repeating finished model work; write files atomically. An African language requires both a configured TranslatePsy pair and a working QVAC speech profile before it becomes selectable.

Worker requests use one JSON object per line, response IDs, configurable deadlines, and clean child-process teardown. Preserve real-model smoke commands separately from CI doubles.

## Browser and publication

The current browser player uses real HTML text, cached images, and range-capable narration audio. Audio time drives text and images. Language switching preflights the target, maps beat ID and within-beat fraction, preserves the shared image, and restores the previous language on failure. Deliberate pause freezes presentation; resume rejoins the current channel position.

Poll lightweight status (about every 30 s with jitter, plus just after `next.in` and when the edition loops), not the full multilingual descriptor. Load a new generation's immutable descriptor from `/api/channel?generation=<id>` (served from R2); ask the coordinator for its full descriptor only for media recovery. Status reads must never write coordinator storage. Keep the deployed player in `cloudflare/assets/` identical to the loopback player in `src/news_channel/live/player/`; the synchronization command and tests are in README.

Publish immutable bytes before descriptors. Verify public media with a cache-busted HEAD and expected byte size, include SHA-256 hashes, and submit complete authenticated generations only. Ordinary `PUT /api/media/` accepts `editions/` only; permanent studio transition assets use the dedicated authenticated `/api/studio/media/<version>/` and `/api/studio/manifest` routes (`keep/studio/`). Both the outer Worker and `ChannelCoordinator` enforce constant-time Bearer `PUBLISH_TOKEN` auth (fail-closed) and bind all beat media (`audio`, `image`, optional `video`) and provenance URLs to the channel's exact deployment origin and `/media/editions/<generation>/` prefix (and studio manifest URLs to `/media/keep/studio/<version>/`). Reused generation IDs must be idempotent for identical content and rejected for different content; an unpromoted pending generation must not be overwritten. Failed preparation or publication preserves the current public generation. Keep outer Worker and Durable Object versions compatible during deferred updates; use the documented one-off immediate mode only when a correctness update cannot wait.

R2 lifecycle owns ordinary edition expiry. `keep/`, `recovery/`, and `descriptors/` are intentionally permanent. Keep a verified emergency replay under `keep/`; coordinator reconstruction uses committed R2 state or that emergency replay. Ordinary application paths issue no R2 deletes. Preview, legacy video, and distribution failures remain isolated from live playout.

Audio-only HLS, moving playlists, hls.js, and media/discontinuity sequence counters are target work, not current claims. Do not reintroduce burned-in video or require legacy MP3 mounts for production. Full-screen was deliberately removed in the accepted UI handoff.

## Verification and handover

Before finishing a change, run:

```bash
.venv/bin/python -m ruff check .
.venv/bin/python -m pytest -q
npm test
npm run test:syntax
```

Run real-model and staging-dependent checks separately and report their exact evidence. Browser acceptance covers muted entry, language success and failure, no visible replay label, next-newsroom header, image rotation, pause/live resume, reconnection, and generation handoff. Staging publication also checks byte ranges, descriptor persistence, and coordinator recovery. Do not describe an unrun load test or real-model case as passing.

Leave a clean, reviewable Git diff. Update README, PRD status, and this guide whenever behavior, commands, architecture, or operational invariants change. Report production actions and any remaining target work explicitly.

Go-to-market notes (not engineering) live in ATLAS.md, GTM.md and LOG.md; coding agents can ignore them.
