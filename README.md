# DAP.news — Decentralized Autonomous Press

**A 24-hour multilingual television-style news channel written, voiced, and illustrated by local AI on one Mac. Zero cloud AI APIs. Zero video encoders.**

Live news works best when it feels like a newsroom you can drop into at any moment—not a wall of links. Open [dap.news](https://dap.news) and a broadcast is already on air: a persistent newsroom header, scrolling story copy, an editorial illustration that cuts on each point, and synchronized narration in English, Spanish, or French. Every story links straight back to its original post.

**The vision:** anyone with a single computer can run an independent, always-on, multilingual broadcast channel on any set of topics they curate. All AI runs locally through open models on the [QVAC SDK](https://qv.ac) ($0 per edition), and finished static files publish once to Cloudflare so viewers never connect to your machine.

This repository is both the live **DAP.news** codebase and a forkable template. Start with [Local quickstart](#local-quickstart) to run it on your own machine in minutes, or jump to [Create your own DAP](#create-your-own-dap) to launch your own channel.

| | |
|---|---|
| **Live channel** | https://dap.news |
| **AI cost per edition** | $0 — all writing, translation, speech, and imagery run locally |
| **Languages** | English, Spanish, French |
| **Producer hardware** | Single Apple Silicon Mac (production: M4 Pro, 48 GB RAM) |
| **Public delivery** | Cloudflare Worker + Durable Object + R2 (browser-composed HTML/WebP/AAC) |

## Contents

1. [How it works](#how-it-works)
2. [Local quickstart](#local-quickstart)
3. [Architecture & technical design](#architecture--technical-design)
4. [Create your own DAP](#create-your-own-dap)
5. [Roadmap](#roadmap)
6. [Operator reference](#operator-reference)
7. [Current boundaries](#current-boundaries)

---

## How it works

1. **Curate sources.** Trusted accounts are grouped into topic-specific **X lists** (robotics, world news, markets, cybersecurity, etc.). The lists are the editorial judgment; everything downstream is automated.
2. **Hourly topic digests.** An external agent (such as Grok Bot) reads those lists and publishes a static JSON/RSS **pulse** per topic: ranked headlines, short synopses, and links to the original posts. This repo consumes those feeds; it does not run the scraper.
3. **One local Mac produces each edition.** For every story in a complete pulse, the producer:
   - rewrites the story into 1–2 broadcast **beats** (2–4 factual sentences total) with a wordless scene description per beat;
   - translates the headline, caption, and beats into Spanish and French while preserving exact beat IDs;
   - synthesizes 24 kHz mono narration for every beat in each language and measures exact decoded sample durations;
   - generates one 768×768 illustration per beat (shared across all languages) and compresses it to WebP;
   - concatenates each language's narration into one 64 kbps AAC (`.m4a`) file whose timeline comes straight from the beat WAV lengths.
4. **Cloudflare serves everyone.** Immutable media and provenance files upload to R2, get verified by byte size, and commit via one authenticated descriptor to a single Durable Object coordinator. Viewers fetch static assets from Cloudflare; the producer stays private.
5. **Continuous playout.** Topics rotate round-robin across newsrooms (**Desk, World, Technology, Markets, Security, Planet**). While the next edition builds, the current one replays seamlessly and hands off only at an edition boundary.
6. **The entire build** is available to watch [here](https://youtu.be/SJOav3wc3TI)
---

## Local quickstart

Run the full channel locally on loopback (`127.0.0.1`) with zero Cloudflare setup and zero cloud API keys.

### Prerequisites
- **macOS on Apple Silicon** (production runs on 48 GB RAM; models load one family at a time so smaller Macs may work, though untested).
- **Python 3.11+**, **Node 22+**, **npm**, and **FFmpeg** (with `libwebp` and `aac` encoders, e.g. `brew install ffmpeg`).
- **~15 GB free disk** (~10 GB for QVAC model weights downloaded on first use into `~/.qvac`, plus local editions).

### 1. Install and verify (no model downloads)

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
npm ci

# Fast offline test suite (uses fixtures and fake workers, loads no weights)
.venv/bin/python -m ruff check .
.venv/bin/python -m pytest -q
npm test
npm run test:syntax
```

### 2. Run a local nonstop channel

From the two bundled sample editions (downloads QVAC weights on first run, publishes nothing):

```bash
.venv/bin/news-channel air \
  --edition-file tests/fixtures/edition_robotics.json \
  --edition-file tests/fixtures/edition_planet.json \
  --languages en,es,fr \
  --output-dir output/air \
  --host 127.0.0.1 \
  --port 8766
```

Open `http://127.0.0.1:8766/` in your browser. To run locally against the live feed configured in `config.yaml` (still publishing nothing):

```bash
.venv/bin/news-channel air \
  --live \
  --languages en,es,fr \
  --output-dir output/air-local \
  --host 127.0.0.1 \
  --port 8766
```

To test a single story end-to-end on loopback:

```bash
.venv/bin/news-channel preview \
  --story tests/fixtures/qvac_story.json \
  --next-story tests/fixtures/qvac_story_2.json \
  --languages en,es,fr \
  --assets-dir output/channel
```

---

## Architecture & technical design

```mermaid
flowchart LR
  subgraph Source["1 · Source (third party)"]
    L[Curated X lists] --> G[Grok Bot / Agent<br/>hourly digests]
    G --> F[News Pulse feed<br/>static JSON + RSS]
  end
  subgraph Mac["2 · Producer Mac (private)"]
    S[Python supervisor<br/>SQLite queue · scheduler · publisher]
    Q[Node QVAC workers<br/>Qwen3.5 9B · Supertonic 3 · FLUX.2 Klein]
    S <-->|stdin/stdout JSON lines| Q
  end
  subgraph CF["3 · Cloudflare (public)"]
    W[Worker<br/>API + static player]
    D[Durable Object<br/>ChannelCoordinator]
    R[(R2 bucket<br/>media + descriptors)]
    W --- D
    W --- R
  end
  F -->|polled every 5 min| S
  S -->|PUT media + HEAD verify + POST publish| W
  V[Viewer browser] -->|status every ~30 s| W
  V -->|immutable descriptor · WebP · AAC Range| W
```

### Component map

| Component | Role | Code |
|---|---|---|
| **Supervisor & scheduler** | Polls feed, deduplicates/supersedes per pulse, claims & airs round-robin, runs builds, publishes, prunes old local editions. | `src/news_channel/live/` (`air.py`, `queue.py`, `editions.py`, `producer.py`, `broadcast.py`, `publisher.py`) |
| **QVAC workers** | Two Node subprocesses communicating over stdin/stdout JSON lines (one request ID + deadline per op). | `worker/qvac.mjs` (text), `worker/qvac-media.mjs` (speech + images) |
| **Cloudflare Worker** | Serves static player assets, immutable R2 descriptors/media (with HTTP 206 byte ranges), and authenticated publish endpoints. | `cloudflare/worker.js`, `wrangler.toml` |
| **Durable Object** | Single `ChannelCoordinator` holding `current`, `pending`, and a rolling 24-hour `wheel` of finished editions (rotating across newsrooms with 3D transitions whenever no fresh edition is waiting, while fresh news preempts replays in 15 s). | `ChannelCoordinator` in `cloudflare/worker.js` |
| **Browser player** | Single HTML file (~41 KB) + vanilla JS (`player.js`). Audio clock drives text scroll, beat image cuts, and language switching. | `cloudflare/assets/` (deployed), `src/news_channel/live/player/` (identical loopback copy) |

### Local AI: QVAC SDK & worker IPC

All inference runs via [`@qvac/sdk`](https://qv.ac) pinned to **`0.26.0`**:

```js
const id = await loadModel({ modelSrc: MODEL_CONSTANT, modelConfig: { /* ... */ } });
// completion(...)    -> JSON-schema constrained writing & localization
// textToSpeech(...)  -> 24 kHz mono PCM samples
// diffusion(...)     -> 768x768 illustration
await unloadModel({ modelId: id });
```

| Stage | Model | SDK constant | Role |
|---|---|---|---|
| Broadcast adaptation & localization | **Qwen3.5 9B** (Q4_K_M) | `QWEN3_5_9B_MULTIMODAL_Q4_K_M` | Adapts resolved primary posts, cleaned linked articles, and `also` reactions into full-depth BBC-style spoken broadcast beats with wordless visual briefs (`op: "adapt"`, skipping non-news promotional pages; `--broadcast-mode verbatim|summary` also available), then translates every beat without summarizing. |
| Speech | **Supertonic 3** (Q8_0) | `TTS_MULTILINGUAL_SUPERTONIC3_Q8_0` | Synthesizes 24 kHz mono WAV per beat across Supertonic 3's 31 languages (`voice: F1`, 5 inference steps on CPU or 16 on GPU, override with `QVAC_SPEECH_STEPS`), parallelizable across languages with `--speech-workers N`. Runs on CPU by default; `QVAC_SPEECH_DEVICE=gpu` moves it to the GPU and `--speech-threads N` caps each worker's CPU threads. |
| Beat illustrations | **FLUX.2 Klein 4B** (Q4_0 + VAE) | `FLUX_2_KLEIN_4B_Q4_0`, `FLUX_2_KLEIN_4B_VAE` | Generates 768×768 editorial illustrations in 4 distilled steps (`guidance: 3.5`, `cfgScale: 1`), encoded to WebP (`quality 82`). |
| Image text encoder | **Qwen3 4B** (Q4_K_M) | `QWEN3_4B_Q4_K_M` | Conditions FLUX.2 prompts inside `sdcpp-generation`. |
| Animated beats (optional) | **ABot-World 0.5B** (`QVAC_VIDEO_ENGINE=world`) or **Wan 2.1 I2V 14B** | `ABOT_WORLD_0_5B_Q8_0`, `WAN2_1_I2V_14B_480P_Q4_K_M` | Optional post-image pass (`--animate-beats N`, or `-1` for every beat) generating silent H.264 MP4 motion loops shared across languages; still remains poster and fallback. |
| Studio transitions (one-off) | **ABot-World 0.5B** (Q8_0) | `ABOT_WORLD_0_5B_Q8_0` | One-off `news-channel studio` generator steering empty newsroom departures and reversed arrivals into silent room-pair MP4s under `keep/studio/`. |
| Live interview (off-channel) | **Whisper Tiny / TranscribePsy2 EU + Silero VAD + Llama 3.2 1B / Qwen3.5 9B + Supertonic 3** | `WHISPER_TINY`, `PARAKEET_TRANSCRIBEPSY_250M_EU_Q8_0`, `VAD_SILERO_5_1_2`, `LLAMA_3_2_1B_INST_Q4_0` | Private authenticated interview studio (`interview/`, `--asr whisper-tiny|transcribepsy-eu`) with streaming audio and barge-in cancellation; never mounted on the public channel. |

**Worker protocol & memory discipline:**
- Python never loads weights. `QvacWorker` and `QvacMediaWorker` exchange one JSON object per line over stdin/stdout (`op`: `write`, `localize`, `speak`, `plate`, `release`), with logs on stderr, per-child waiter isolation, deadlines, and clean process teardown.
- Only one large model family is resident at a time: **text** (all stories & languages) → **speech** (all stories per language, then `release`) → **images** (all beats, then `release`).
- Output is used autonomously as delivered—no LLM judging, back-translation, transcription review, or image-quality scoring. Only malformed responses (retried once) and technically unusable files are rejected.

### Production pipeline, timing & resilience

```mermaid
flowchart LR
  A[Story item] --> B[Qwen3.5 write<br/>1-2 beats]
  B --> C[Localize es · fr<br/>same beat IDs]
  C --> D[Supertonic 3<br/>24 kHz beat WAVs]
  B --> E[FLUX.2 Klein 4B<br/>768px -> WebP]
  D --> F[Concat WAV -> 64k AAC<br/>exact sample timeline]
  E --> F
  F --> G[Upload + HEAD verify<br/>+ POST /api/publish]
```

- **Structural beat chunking:** Qwen returns `beats: [{sentences, visual_brief}]`; Python flattens sentences, validates contiguous coverage, and assigns deterministic IDs (`<story_id>-b0`, `…`). Localization preserves exact beat count and IDs.
- **Audio-driven timing:** Beat boundaries accumulate from decoded 16-bit mono WAV sample counts (no silence padding). Each language keeps its natural duration; language switching maps `(beat_id, within_beat_fraction)` into the target timeline.
- **Compression:** Concatenated narration encodes to 64 kbps AAC (`.m4a`, `-movflags +faststart`, MP4 edit list trims encoder priming delay so duration matches WAV exactly; ~10× smaller, WAV fallback if FFmpeg fails). Beat PNGs encode to WebP (`quality 82`, ~20× smaller—~1 MB PNG → ~50 KB WebP; PNG fallback if FFmpeg fails). Failed images fall back to `assets/rooms/<room>.jpg` (copied into the edition directory so bundles stay self-contained).
- **Measured build time (8 Dec 2026, Apple M4 Pro 48 GB):** a 20-story edition (40 images, 3 languages, 11–14 min airtime) took **38 minutes** (`timings.json`: Text 6 min, Speech 20 min, Images 12 min).
- **Resumability & local state:** under `--output-dir`:
  - `editions.sqlite` — queue, `pulse_turns` round-robin table (used by both `claim_next` and `next_ready`), and per-edition retry counts (capped at 3 attempts before marking `failed`).
  - `checkpoint.json` — current and pending generation state (media map pruned to active/pending only).
  - `editions/<id>/` — `edition.json`, `source.json`, `source-notes.json`, `channel.json`, `timeline.json`, `timings.json`, per-story `*-text.json` checkpoints, and content-hashed media files written atomically via `.part` renames. Each translation is checkpointed as it finishes, so interrupted builds resume without repeating finished work.
  - After each handoff, local folders in `aired`/`expired`/`failed`/`superseded` states older than `KEEP_LOCAL_DAYS` (3 days in `air.py`) are deleted automatically.

### Cloudflare API, R2 layout & security model

| Endpoint | Auth | Caching | Purpose |
|---|---|---|---|
| `GET /health` | Public | `no-store` | Liveness check (`{"ok": true}`) |
| `GET /api/channel?view=status` | Public | `no-store` | Lightweight ~250 B status (`generation`, `position`, `languages`, `next: {generation, room, pulse, in}`). Polled every ~30 s with jitter. |
| `GET /api/channel?generation=<id>` | Public | `max-age=31536000, immutable` | Full multilingual descriptor served directly from R2 (`descriptors/<id>.json`). |
| `GET /HEAD /media/<key>` | Public | `max-age=31536000, immutable` | Serves `editions/*` and `keep/*` from R2 with `Accept-Ranges: bytes` and HTTP 206 support. Internal prefixes (`recovery/`, `descriptors/`) return 404. |
| `PUT /api/media/editions/<id>/<file>` | Bearer `PUBLISH_TOKEN` | `no-store` | Immutable edition upload (strictly `editions/` only; idempotent on matching `X-Content-SHA256`, `409` on conflict). |
| `PUT /api/studio/media/<ver>/<path>` | Bearer `PUBLISH_TOKEN` | `no-store` | Dedicated immutable upload for permanent `keep/studio/<ver>/` transition stills and pair MP4s. |
| `PUT /api/studio/manifest` | Bearer `PUBLISH_TOKEN` | `no-store` | Validates and commits a versioned studio transition manifest to `keep/studio/` and updates `ChannelCoordinator`. |
| `POST /api/publish` | Bearer `PUBLISH_TOKEN` | `no-store` | Commits a verified generation descriptor to `ChannelCoordinator`, persisting `descriptors/<id>.json`, `recovery/state.json`, and a permanent `keep/` emergency fallback. |

**R2 prefixes & lifecycle:**

| Prefix | Contents | Retention |
|---|---|---|
| `editions/<id>/` | `.m4a` narration, `.webp` beat images, provenance JSONs | Expires after 30 days in production, 7 days in staging (R2 lifecycle rules) |
| `descriptors/<id>.json` | Immutable edition schedule | Permanent |
| `recovery/` | Committed coordinator state (`state.json`, `emergency.json`) | Permanent |
| `keep/` | Verified emergency edition for disaster recovery | Permanent |

**Security & consistency guarantees:**
- **Fail-closed auth:** constant-time Bearer `PUBLISH_TOKEN` validation runs on both the outer Worker and inside `ChannelCoordinator` (returns `401` if unset or mismatched).
- **Origin & prefix binding:** `POST /api/publish` requires every beat `audio`/`image` and provenance URL to match the channel's exact deployment `origin` and `/media/editions/<generation>/` prefix.
- **Atomic publication:** media uploads are verified via cache-busted `HEAD` (with `Range: bytes=0-0` fallback) before descriptor submission; `ChannelCoordinator` rejects (`409`) overwriting an unpromoted `pending` edition or reusing a generation ID with different content. An occupied pending slot leaves the local edition `ready` for retry; a permanent refusal (stale, invalid, or reused ID) marks only that edition `failed`, so other pulses keep publishing.
- **Hardened inputs:** RSS fallback parsing caps XML at 2 MB and rejects `<!DOCTYPE`/`<!ENTITY` declarations. The browser player renders all copy with `textContent` (no `innerHTML`). The local producer HTTP server binds to `127.0.0.1` by default and logs a warning if bound non-loopback.
- **Flat viewer cost:** ordinary status polls are read-only (~250 B every ~30 s; storage writes happen only on handoffs and replay cycle boundaries), descriptors and media are immutable R2 objects, and Cloudflare charges $0 egress.

---

## Create your own DAP

This repo is designed to be forked and customized for any niche, language set, or brand.

### Point your coding agent at this

Open the repository in a coding agent (Claude Code, Codex, Cursor, etc.) and paste:

> Read `README.md`, `AGENTS.md` and `PRD.md`. I want to run my own DAP-style channel. My topics are: _\<list\>_. My feed is: _\<URL, or "help me build one from X lists"\>_. My site name and domain are: _\<name, domain\>_. Walk me through the five steps in "Create your own DAP", and make the changes to `config.yaml`, `cloudflare/assets/index.html`, `wrangler.toml` and `assets/rooms/`. Deploy to staging first and never publish test editions to production.

### Step 1: Build a pulse feed from X lists

1. **Curate X lists:** create one X list per topic (50–500 trusted accounts each).
2. **Summarize hourly:** have an agent with X access (Grok Bot or an X API agent) summarize each list hourly into stories with `title`, `synopsis`, optional `whyItMatters`, and `url` (link to the original post—do not copy post text verbatim).
3. **Host static files:** publish JSON (and optional RSS) to any static host (Cloudflare Pages/R2, GitHub Pages, S3).
4. **Configure `config.yaml`:** set `news_pulse.base_url` to your feed host.

Feed endpoints read by `src/news_channel/live/editions.py`:

| Path | Required | Purpose |
|---|---|---|
| `/api/v1/index.json` | Yes | Must include a non-empty `license` string (copied verbatim into `source-notes.json`); `siteUrl` recommended. |
| `/api/v1/latest.json` | Yes | Newest edition per topic as `{"items": [...]}`. |
| `/api/v1/pulses.json` | No | Per-topic `lastEditionAt` fallback when items omit `editionAt`. |
| `/feeds/<slug>.xml` | No | Per-topic RSS fallback if `latest.json` fails or omits a topic. |

Minimal `latest.json` item:

```json
{
  "id": "3f9c1a0b7d2e4c51",
  "pulse": "robotics",
  "title": "Warehouse robots learn new tasks from video",
  "synopsis": "A startup says its robots picked up 40 new tasks by watching demonstrations.",
  "whyItMatters": "Training from video could cut the cost of deploying robots.",
  "url": "https://x.com/someone/status/1234567890",
  "editionAt": "2026-12-08T14:00:00Z",
  "rank": 1
}
```

`pulse`, `title`, `url`, and `id` (or `guid`) are required. Items sharing `(pulse, editionAt)` form one complete edition ordered by `rank` (or source order if incomplete).

### Step 2: Configure newsrooms (`config.yaml`)

Only two sections of `config.yaml` are used by the live QVAC channel (`news-channel air`):
- **`news_pulse`:** `base_url`, `index_path`, `request_timeout_sec`.
- **`rooms`:** each entry defines an `id` (displayed capitalized in the header, e.g. `technology` → **Technology**) and its list of `pulses`. Pulses not listed in any room are ignored.
- Place one fallback still photo per room at `assets/rooms/<id>.jpg` (used if image generation fails).

*(Other sections in `config.yaml`—`ingest`, `script`, `tts`, `visuals`, `encode`, `stream`, `clips`, `media`, `distribute`—belong to the legacy hourly video pipeline and are ignored by `news-channel air`.)*

### Step 3: Brand the player

Edit `cloudflare/assets/index.html` and `cloudflare/assets/player.js`:
- **Title, logo & icons:** `<title>`, `img.stationmark` (inline SVG), `favicon.ico`, `apple-touch-icon.png`.
- **Styles:** inline `<style>` block in `index.html`.
- **Metrics panel & languages:** static model labels and `#langMenu` entries in `index.html` (paired with `--languages` on the producer).

Sync your edits to the loopback copy and test (see [Player changes](#player-changes)).

### Step 4: Configure Cloudflare

Update Worker names, `SITE_ORIGIN`, custom domain route, and R2 bucket names in `wrangler.toml`, then follow [Cloudflare deployment](#cloudflare-deployment) (staging first, then production).

### Step 5: Run the producer

Test locally first via [Local quickstart](#local-quickstart), then run 24/7 with `--publish-url` and `--publish-token-file` (see [Production operation](#production-operation)).

---

## Roadmap

- **Short video beats:** generated motion clips per beat in place of static illustrations.
- **Lip-synced anchors:** on-screen room anchors lip-synced to each language's narration.
- **Real interviews:** recorded or remote guests woven alongside generated reports.
- **Additional languages:** African languages once both a TranslatePsy pair and working QVAC speech profile are configured.
- **Audio-only HLS:** remains a [PRD](PRD.md) target if external players or radio partners need a stream URL.

---

## Operator reference

Read [AGENTS.md](AGENTS.md) for binding operational safety rules and [PRD.md](PRD.md) for the target contract. `docs/archive/` is historical reference only.

### Setup & verification

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
npm ci

.venv/bin/python -m ruff check .
.venv/bin/python -m pytest -q
npm test
npm run test:syntax
bash -n scripts/*.sh
```

The QVAC production path does not use `OPENAI_API_KEY` or legacy Kokoro/Piper/MMS engines. Mock speech is for CI only.

### Preview commands (never publish or touch the queue)

Text + one translation:

```bash
.venv/bin/news-channel beats \
  --story tests/fixtures/qvac_story.json \
  --language es \
  --output-dir output/beats
```

Full narration + images on loopback (add `--no-serve` to build only, or `--serve-existing` to serve an existing directory):

```bash
.venv/bin/news-channel preview \
  --story tests/fixtures/qvac_story.json \
  --next-story tests/fixtures/qvac_story_2.json \
  --languages en,es,fr \
  --assets-dir output/channel
```

### Production operation

**Exactly one producer may publish to a channel.** Always check before starting or restarting:

```bash
pgrep -af "news-channel air"
curl --fail --silent https://dap.news/health
curl --fail --silent "https://dap.news/api/channel?view=status" | python3 -m json.tool
```

#### Start or restart the production producer

Production settings: output dir `output/air-robotics-full`, loopback `127.0.0.1:8767`, 5-minute poll (`300`), 24-hour freshness (`86400`), `launchd` `ProcessType: Standard`.

Preferred (`launchd` user agent—starts at login, restarts on exit, keeps Mac awake via `caffeinate -dims`):

```bash
bash scripts/install_producer_launchd.sh                    # install and start
launchctl print "gui/$(id -u)/news.dap.producer"            # inspect
launchctl kickstart -k "gui/$(id -u)/news.dap.producer"     # restart onto new code
bash scripts/uninstall_producer_launchd.sh                  # stop and remove (keeps queue & media)
```

Equivalent manual command:

```bash
mkdir -p output/logs
nohup caffeinate -dims .venv/bin/news-channel air \
  --live \
  --languages en,es,fr \
  --freshness-sec 86400 \
  --output-dir output/air-robotics-full \
  --publish-url https://dap.news \
  --publish-token-file data/dap_news_production_token \
  --host 127.0.0.1 \
  --port 8767 \
  --poll-interval 300 \
  >> output/logs/air-24-7.log 2>&1 &
```

- Keep `--host 127.0.0.1`; the local HTTP server has no authentication.
- Never delete `output/air-robotics-full/` or start a second output directory against production.
- Stop only the intended PID (`kill <PRODUCER_PID>`); never use broad `pkill`, and never restart merely because an edition is still generating.

#### Linux GPU host rebuild (Vast / bare metal)

All live media, rolling 24-hour wheel editions (30-day R2 retention), studio transitions (`keep/studio/`), and the permanent emergency replay (`keep/` + `recovery/emergency.json`) live on Cloudflare, so switching off or losing a GPU host never takes the channel offline. If a server is lost, provision any Ubuntu GPU host (recommended: 48 GB VRAM, ≥120 GB disk) and run:

```bash
curl -fsSL https://raw.githubusercontent.com/fraserbrownirl/dap-news/main/deploy/setup_gpu_producer.sh | bash
```

Then copy your local gitignored token (mode `0600`) and start the single-instance supervisor (`deploy/run_dap_producer.sh`):

```bash
scp -P <PORT> data/dap_news_production_token root@<HOST>:/workspace/dap-news/data/dap_news_production_token
ssh -p <PORT> root@<HOST> 'chmod 600 /workspace/dap-news/data/dap_news_production_token && setsid nohup /root/run_dap_producer.sh </dev/null >/dev/null 2>&1 &'
```

To upgrade the permanent `keep/` emergency replay to the currently airing (or a specific) edition before taking a producer offline for >30 days:

```bash
curl --fail --silent -X POST https://dap.news/api/emergency/refresh \
  -H "Authorization: Bearer $(cat data/dap_news_production_token)" \
  -H "Content-Type: application/json" \
  -d '{}'
```

The supervisor runs Supertonic 3 on the GPU (`QVAC_SPEECH_DEVICE=gpu`, 3 workers, 2 CPU threads each). Do not lower the GPU's 16 inference steps to the CPU's 5: transcription tests showed clearly more errors in Arabic, German, and Japanese at 5. Keep an explicit thread cap on container hosts: by default each speech worker starts a thread per *host* core, which hits the container's CPU quota and thread limit. The log line `speech backend: gpu` confirms placement; `WARNING: GPU speech was requested but fell back to CPU` means editions will take hours. Set `QVAC_SPEECH_DEVICE=cpu SPEECH_WORKERS=1 SPEECH_THREADS=4` to go back to CPU speech.

#### Inspect queue and logs

```bash
tail -f output/logs/air-24-7.log
.venv/bin/python - <<'PY'
import sqlite3
con = sqlite3.connect("output/air-robotics-full/editions.sqlite")
print(list(con.execute("select state, count(*) from editions group by state order by state")))
print(list(con.execute("select pulse, state, edition_at, attempts from editions where state in ('airing', 'preparing', 'ready') order by arrival")))
PY
```

### Cloudflare deployment

#### One-time resources and secrets

```bash
npx wrangler r2 bucket create dap-news-media-staging
npx wrangler r2 bucket create dap-news-media
npx wrangler secret put PUBLISH_TOKEN --env staging
npx wrangler secret put PUBLISH_TOKEN --env production

npx wrangler r2 bucket lifecycle set dap-news-media-staging \
  --file deploy/r2-lifecycle.staging.json
npx wrangler r2 bucket lifecycle set dap-news-media \
  --file deploy/r2-lifecycle.production.json
```

Store matching tokens locally in gitignored `data/` files with mode `0600` (never print or commit them):

```bash
mkdir -p data && chmod 700 data
chmod 600 data/dap_news_production_token
```

#### Deploy and verify (staging first, always)

```bash
npm run deploy:staging
curl --fail --silent https://dap-news-staging.parrot-act.workers.dev/health
curl --fail --silent \
  "https://dap-news-staging.parrot-act.workers.dev/api/channel?view=status" | python3 -m json.tool
```

Verify playback, language switching, byte-range requests (`206`), generation handoff, and recovery on staging (never point test editions at production), then promote:

```bash
npm run deploy:production
curl --fail --silent https://dap.news/health
```

Durable Object code updates are deferred by default. For a one-off correctness fix that cannot wait for deferred rollout, run:

```bash
npx wrangler deploy --env production --durable-objects-code-update-mode immediate
```

This resets the active object instance while preserving Durable Object storage. Do not use it routinely.

### Player changes

Edit `cloudflare/assets/`, sync the identical loopback copy, and verify with `npm test`:

```bash
cp cloudflare/assets/index.html src/news_channel/live/player/index.html
cp cloudflare/assets/player.js src/news_channel/live/player/player.js
cp cloudflare/assets/favicon.ico cloudflare/assets/apple-touch-icon.png src/news_channel/live/player/
npm test
```

Player behavior contract:
- Polls `/api/channel?view=status` every ~30 s with jitter, plus right after `next.in` and on edition loop; hidden paused tabs do not poll.
- Loads new generation descriptors from `/api/channel?generation=<id>` (immutable R2); only media recovery asks the coordinator for a full descriptor.
- Audio time drives text and images; `requestAnimationFrame` runs only during active visible playback.
- Language switching preflights the target, maps `(beat_id, within_beat_fraction)`, preserves the shared image, wraps short-language positions cleanly, and rolls back on failure.
- Deliberate pause freezes presentation; resume rejoins the live position. Replays are recorded in descriptors and never labelled on screen.

---

## Current boundaries

- Narration is one range-capable AAC (`.m4a`) file per language per edition; beat illustrations are WebP (falling back to WAV/PNG if FFmpeg is missing or fails). Audio-only HLS, moving playlists, `hls.js`, and HLS sequence counters are unbuilt PRD targets.
- Broadcast adaptation (`--broadcast-mode adapt`, default; `--fetch-sources` on by default) strips web page chrome/FAQs/testimonials, skips pure non-news promotional items (recording them in `source-notes.json`), and adapts every real story's resolved posts, linked articles, and `also` reactions into full-depth BBC-style spoken broadcast beats with per-beat `author`/`url` provenance; pass `--broadcast-mode verbatim` for raw sentence-by-sentence reading or `--broadcast-mode summary` for legacy 1–2 beat summaries.
- Optional beat animation (`--animate-beats N`, or `-1` for every beat, with `QVAC_VIDEO_ENGINE=world|wan`), opening-beat newsroom anchor desk framing (`--anchor-desk`, on by default; subsequent beats cut to chunk visuals), parallel CPU or GPU speech (`--speech-workers N`, plus `--overlap-speech` to overlap speech with GPU visuals on dedicated-GPU hosts), one-off studio transition packs (`news-channel studio --rooms desk,technology|all`, live under `keep/studio/studio-v1/`), and the private off-channel live interview studio (`interview/server.mjs`, `interview/client.html`, `interview/benchmark.mjs`, exporting recorded interviews via `POST /api/session/export` into `--interview-inbox` for 15-language dual-voice broadcast packaging) are implemented; the player includes native labels for all 31 Supertonic 3 + 5 Chatterbox languages plus RTL support (`ar`, `he`).
- English, Spanish, and French are enabled. Any African language requires both a configured TranslatePsy pair and a working QVAC speech profile before appearing in the picker.
- Full-screen was deliberately removed in the accepted UI handoff.
- The production path never includes semantic judging, transcription review, image-quality models, routine human approval, or per-viewer inference.

### Legacy hourly pipeline

The older `run`, `stream`, `distribute`, and `ingest` commands remain for compatibility only and are separate from DAP.news live playout (`deploy/Caddyfile` and `deploy/mediamtx.example.yml` are legacy examples):

```bash
.venv/bin/pip install -e ".[llm]"
cp .env.example .env
bash scripts/run_hourly.sh
```
