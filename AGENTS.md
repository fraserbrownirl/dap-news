# Agent notes — Alice’s News Channel

Use [PRD.md](PRD.md) as the v1 implementation and acceptance contract. The existing hourly command, MP4 renderer, audio fanout, and wheel tests describe legacy behavior. Keep existing tests green where practical and retain documented legacy CLI entry points; migrate behavior with equivalent coverage when v1 replaces it.

## Programming and inputs

One complete topic-feed edition occupies one newsroom visit. Preserve every accepted item in source order and never interrupt a visit. Keep only the newest unstarted edition per pulse, use round-robin across ready pulses, apply expiry before scheduling, and label replays.

Use the configured News Pulse base URL and prefer `GET /api/v1/latest.json`. Fall back per topic to `/feeds/{slug}.xml`; use `/feeds/all.xml` only when topic and edition identity are recoverable. Preserve source snapshots, canonical item identity, and original reporting links.

Record exact license wording in source notes. Omit optional provider credits from speech, text, graphics, and user-facing documentation.

## Local QVAC production

Use the pinned QVAC SDK worker and local profiles in the PRD. The configured local text model writes English stories and visual beats; Qwen3.5 9B is the initial profile and Qwen4 is excluded. The text model or TranslatePsy localizes configured languages; QVAC speech profiles narrate them; FLUX.2 Klein supplies shared beat imagery initially. An African language needs both a configured TranslatePsy pair and a QVAC speech profile.

Production is autonomous and uses model output as delivered. Do not add routine human review, transcription checks, model judging, back-translation, or image-quality models. Handle malformed protocol responses and technically unusable files only. Mock speech is for CI, not production.

Chunk only at final English sentence boundaries. Generate one visual brief per beat, retain beat IDs through localization, and derive natural per-language timings from decoded narration without padding shorter speech with silence. Image failure uses a previous relevant image or room still.

## Browser and publication

The primary channel is a browser-composed experience: audio-only HLS, ordinary cached images, and real HTML text. Do not reintroduce burned-in video or require the legacy MP3 mounts for production. Audio program time drives text and images; language switching selects prepared assets without calling the producer.

Deploy one private GPU producer plus a Cloudflare Worker with static assets, one Durable Object coordinator, and R2. Only the producer loads models. Publish complete verified bundles through one authenticated generation descriptor. The Durable Object owns the current-generation pointer, schedule, and sequence counters; R2 serves immutable media and committed recovery descriptors.

A failed build preserves the current generation. Replays reuse immutable assets and set replay metadata instead of copying media. Declare lifecycle policy for every storage prefix and keep an emergency replay bundle on a permanent prefix. Preview and legacy distribution failures remain isolated from playout.

## Verification

Run the existing pytest suite and the saved-edition, beat-timing, language-switching, scheduling-failure, and Cloudflare acceptance scenarios in the PRD. Keep real-model and staging-dependent checks distinct from CI fixtures. Update this guide whenever the architecture, commands, or invariants change.
