# DAP.news

**A 24-hour news channel written, voiced and illustrated by AI running on one Mac. No cloud AI service is involved.**

Open [dap.news](https://dap.news) and you join a newsroom already on air. A headline and its story text scroll on screen and an illustration changes as each point is made. You can hear the story in English, Spanish or French. Every word, voice and image was made on a single computer by open models run through the [QVAC SDK](https://qv.ac). The finished files are then published to Cloudflare, so viewers never connect to that computer.

This repository is the whole system, and it is also a template. If you want to run your own channel like this one (your own DAP), start at [Create your own DAP](#create-your-own-dap).

| | |
|---|---|
| **Live channel** | https://dap.news |
| **Staging** | https://dap-news-staging.parrot-act.workers.dev |
| **AI cost per edition** | $0. Every model runs locally. |
| **Languages** | English, Spanish, French |

## Contents

1. [How it works, in plain English](#how-it-works-in-plain-english)
2. [Architecture](#architecture)
3. [Local AI: the QVAC SDK and the models](#local-ai-the-qvac-sdk-and-the-models)
4. [How the news is produced](#how-the-news-is-produced)
5. [Create your own DAP](#create-your-own-dap)
6. [Roadmap](#roadmap)
7. [Operator reference](#operator-reference)
8. [Current boundaries](#current-boundaries)

---

## How it works, in plain English

1. **People pick the sources.** Curated **X lists** group trusted accounts by topic: robotics, AI companies, world news, and so on.
2. **A bot writes hourly digests.** An agent on **Grok Bot** reads those lists and publishes a "pulse" for each topic: a numbered set of headlines, each with a short summary and a link to the original X post. We read these pulses; we do not run that bot.
3. **A Mac in the newsroom does the rest.** It picks up each new pulse, then for every story it:
   - rewrites the story for broadcast;
   - translates it into Spanish and French;
   - reads it aloud in all three languages;
   - draws an illustration for each point it makes.
4. **Cloudflare hands it to viewers.** The finished audio, images and text are uploaded once. Cloudflare serves them to everyone, however many people are watching.
5. **The channel never goes dark.** Each topic gets its turn in rotation. While the next edition is being made, the current one keeps replaying, and the switch happens only when an edition finishes.

Each topic is a **newsroom** on screen (Desk, World, Technology, Markets, Security, Planet). The header tells you which newsroom is on air and which one is next.

---

## Architecture

```mermaid
flowchart LR
  subgraph Source["1 · Source (third party)"]
    L[Curated X lists] --> G[Grok Bot agent<br/>hourly digests]
    G --> F[News Pulse feed<br/>static JSON + RSS]
  end
  subgraph Mac["2 · Producer Mac (private)"]
    S[Python supervisor<br/>queue · scheduler · publisher]
    Q[QVAC SDK workers<br/>Qwen3.5 9B · Supertonic 3 · FLUX.2 Klein]
    S <--> Q
  end
  subgraph CF["3 · Cloudflare (public)"]
    W[Worker<br/>API + player page]
    D[Durable Object<br/>ChannelCoordinator]
    R[(R2 bucket<br/>media + descriptors)]
    W --- D
    W --- R
  end
  F -->|polled every 5 min| S
  S -->|upload media, then descriptor| W
  V[Viewer's browser] -->|status every ~30 s| W
  V -->|audio · images · text| W
```

| Part | What it is | Where it lives |
|---|---|---|
| **Source feed** | Hourly topic digests built from X lists. Static JSON and RSS, no login. | Third-party host, set by `news_pulse.base_url` in `config.yaml` |
| **Supervisor** | Polls the feed, queues one edition per topic, rotates topics, runs production, publishes. Its state lives in SQLite, so restarts are safe. | `src/news_channel/live/` |
| **QVAC workers** | Two Node processes that load the models and do the AI work. | `worker/qvac.mjs` (text), `worker/qvac-media.mjs` (speech and images) |
| **Worker** | Serves the player page, the status API, media, and the authenticated publish endpoint. | `cloudflare/worker.js`, `wrangler.toml` |
| **Durable Object** | One `ChannelCoordinator` holds the schedule: what is on air now, what is next, and when it switches. | inside `cloudflare/worker.js` |
| **R2 bucket** | Stores the files. | prefixes below |
| **Player** | One HTML page and one script. It plays the narration, and the audio clock drives the text and images. | `cloudflare/assets/` (deployed), `src/news_channel/live/player/` (identical loopback copy) |

### R2 layout

| Prefix | Contents | Lifetime |
|---|---|---|
| `editions/<id>/` | Narration (`.m4a` per language), beat images, source notes | Expires after 30 days (7 in staging) |
| `descriptors/<id>.json` | The immutable schedule for one edition | Permanent |
| `recovery/` | Committed coordinator state | Permanent |
| `keep/` | One verified emergency edition that airs if all else fails | Permanent |

### Keeping Cloudflare costs flat as viewers grow

- **Status polls are cheap.** Each viewer asks the coordinator a small question about every 30 seconds, and that read never writes storage. The coordinator sets one alarm per handoff, not one per viewer.
- **Everything else is a cacheable file.** An edition's descriptor and media never change once published, so they are served from R2 with long-lived caching.
- **Narration is compressed.** AAC at 64 kbps is about a tenth of the size of WAV.
- **Bandwidth is free.** Cloudflare does not charge for egress from Workers or R2.

---

## Local AI: the QVAC SDK and the models

### How the SDK is used

[QVAC](https://qv.ac) is a JavaScript SDK (`@qvac/sdk`, pinned to **0.26.0**) for running AI models on your own hardware. Every model is used the same way:

```js
const id = await loadModel({ modelSrc: SOME_MODEL_CONSTANT, modelConfig: { /* … */ } });
// completion(...)    → text
// textToSpeech(...)  → audio samples
// diffusion(...)     → an image
await unloadModel({ modelId: id });
```

The SDK names each model with an exported constant (for example `QWEN3_5_9B_MULTIMODAL_Q4_K_M`). It fetches the weights on first use and caches them under `~/.qvac`, and the models run on the Mac's GPU and CPU.

The Python supervisor never loads a model itself. It starts the two Node workers and exchanges **one JSON object per line** over stdin/stdout. Each request has an ID and a deadline. A worker that stops responding is killed and replaced cleanly.

### The models

| Job | Model | SDK constant | What it does here |
|---|---|---|---|
| Writing and translation | **Qwen3.5 9B** (4-bit) | `QWEN3_5_9B_MULTIMODAL_Q4_K_M` | Rewrites each story for broadcast as one or two "beats", writes a short scene description for each beat, then translates into Spanish and French. |
| Speech | **Supertonic 3** (multilingual) | `TTS_MULTILINGUAL_SUPERTONIC3_Q8_0` | Reads every beat aloud in each language, at 24 kHz mono. |
| Images | **FLUX.2 Klein 4B** | `FLUX_2_KLEIN_4B_Q4_0` + `FLUX_2_KLEIN_4B_VAE` | Draws one 768×768 illustration per beat in 4 steps. The model is step-distilled, so 4 steps match the quality of 20. |
| Image prompt encoder | **Qwen3 4B** | `QWEN3_4B_Q4_K_M` | Turns the scene description into the conditioning FLUX.2 needs. |

Production runs on an Apple M4 Pro with 48 GB of memory. Each edition loads each model once: text first, then speech for each language, then images. Only one large model is in memory at a time.

---

## How the news is produced

### Editions, newsrooms and rotation

- **Edition:** one complete pulse, for example "Robotics, 14:00, 20 stories". Every story is kept, in the source's order, and an edition is never cut short.
- **Newsroom:** `config.yaml` maps each pulse to a room. For example, `robotics` and `ai-companies` go to **Technology**.
- **Rotation:** topics take turns (round-robin). Only the newest unstarted edition of each topic is kept, and editions older than the freshness window (24 hours in production) expire.

### From story to screen

```mermaid
flowchart LR
  A[Story:<br/>headline + summary + X link] --> B[Qwen3.5 writes<br/>1–2 beats]
  B --> C[Translate<br/>es · fr]
  C --> D[Supertonic speaks<br/>every beat × 3 languages]
  B --> E[FLUX.2 draws<br/>one image per beat]
  D --> F[Timeline from<br/>exact audio lengths]
  E --> F
  F --> G[Publish]
```

1. **Text.** Qwen3.5 writes each story as one or two **beats**, each of 1–3 complete sentences. The code splits only at sentence boundaries, gives each beat a stable ID, and keeps the same beats through translation.
2. **Images follow the beats.** Each beat carries a **visual brief**: one scene in a single image, with no written words. The image model renders lettering as gibberish, so briefs never ask for headlines, captions, labels, signs, maps, charts or split panels. A screen or document in the background is fine. Generated PNGs are encoded to WebP (`quality 82`, ~10× smaller; falling back to PNG if ffmpeg is missing). Every language shares the same image for a beat, and a failed image falls back to the newsroom's still photo.
3. **Narration.** Every beat is spoken in each language. The real length of each clip, measured from its decoded samples with no padding, sets when that beat's text and image appear. Spanish usually runs longer than English, so each language has its own timeline.
4. **Assembly.** The beat clips are joined into one file per language and encoded to AAC (`channel-<lang>-narration.m4a`, 64 kbps). The MP4 edit list removes the encoder's start delay, so the AAC is exactly as long as the WAV it came from. If ffmpeg is missing or fails, the WAV is published instead.
5. **Publish.** Every file is uploaded and checked by size and SHA-256. Only then is the descriptor submitted, so viewers never see a half-published edition.

### Resilience

- Files are named after a digest of the content that produced them, and each story's text is checkpointed. An interrupted edition therefore resumes without redoing finished work.
- Files are written atomically, so a partial file never looks finished.
- A failed edition leaves the current one on air.
- After each handoff, local edition folders that have aired, expired, failed or been superseded, and are more than 3 days old, are deleted (`KEEP_LOCAL_DAYS` in `air.py`). Published media stays in R2.

### How long it takes

Measured on 8 December 2026: a 20-story edition (40 images, 3 languages) took **38 minutes**. Each edition writes these figures to `timings.json`.

| Stage | Time |
|---|---|
| Text | 6 min |
| Speech | 20 min |
| Images | 12 min |

That edition airs for about 11–14 minutes, so it replays while the next one is made. Viewers never see a replay label.

The output is published as the models produce it: there is no human review, model judging or back-translation. The code rejects only malformed responses and technically unusable files.

---

## Create your own DAP

This repository is meant to be forked. You can run your own channel on your own topics, with your own name and look, on your own Mac.

### Point your coding agent at this

Open the repository in a coding agent (Claude Code, Codex, Cursor and similar) and paste:

> Read `README.md`, `AGENTS.md` and `PRD.md`. I want to run my own DAP-style channel. My topics are: _\<list\>_. My feed is: _\<URL, or "help me build one from X lists"\>_. My site name and domain are: _\<name, domain\>_. Walk me through the five steps in "Create your own DAP", and make the changes to `config.yaml`, `cloudflare/assets/index.html`, `wrangler.toml` and `assets/rooms/`. Deploy to staging first and never publish test editions to production.

`AGENTS.md` contains the project's safety rules, so an agent that reads it will stay within them.

### What you need

- A Mac with Apple Silicon. Production runs on 48 GB of memory. The models load one at a time, so smaller machines may work, but they are untested.
- About **15 GB of free disk** for model weights (about 10 GB) plus local editions.
- A Cloudflare account and a domain.
- A source of news in the feed format below: your own, or an existing one.

### Step 1: a news source, built from X lists

The channel reads a simple **pulse feed**. Ours comes from a third party. To run your own, you build the same pipeline:

1. **Curate X lists.** Make one X list per topic, each holding 50–500 accounts you trust on that subject. The lists are your editorial judgment; everything after this is mechanical.
2. **Summarize hourly with an agent.** Every hour, have an LLM agent that can read X (Grok Bot, or any agent with X API access) read each list's recent posts. Ask it for the top stories, each with:
   - a headline;
   - a one- to two-sentence synopsis in its own words;
   - optionally, a "why it matters" line;
   - the link to the main post.

   Copy no post text: link to the posts instead.
3. **Publish static files.** Write the result as JSON (and RSS, if you like) to any static host: Cloudflare Pages, R2, GitHub Pages, or an S3 bucket. No server is needed.
4. **Point the channel at it.** Set `news_pulse.base_url` in `config.yaml` to your host.

The files the channel reads:

| Path | Required | Purpose |
|---|---|---|
| `/api/v1/index.json` | yes | Must contain a non-empty `license` string, which is copied verbatim into every edition's source notes. `siteUrl` is recommended. |
| `/api/v1/latest.json` | yes | The newest edition of every topic, as `{"items": [...]}`. |
| `/api/v1/pulses.json` | no | Per-topic `lastEditionAt`, used when items lack `editionAt`. |
| `/feeds/<slug>.xml` | no | Per-topic RSS fallback if `latest.json` fails or omits a topic. |

A minimal `latest.json` item:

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

- `pulse`, `title` and `url` are required, plus `id` or `guid`.
- Items with the same `pulse` and `editionAt` form one edition, ordered by `rank`.
- `id` must stay the same for the same story within a topic.

### Step 2: topics and newsrooms

In `config.yaml`:
- Under `news_pulse`, set your feed's `base_url`.
- Under `rooms`, list your newsrooms. Each room has an `id` and the `pulses` (topic slugs) it airs. The header shows the `id` capitalised, so `technology` appears as **Technology**. Pulses that no room lists are ignored.
- Put a fallback still photo for each room at `assets/rooms/<id>.jpg`. It is used when an image fails.

### Step 3: make the site yours

The player is a single page. Its template is `cloudflare/assets/index.html` (markup, styles, icons) plus `player.js` (behaviour).

- **Name and logo:** the `<title>` and the header logo (`img.stationmark`, an inline SVG) in `index.html`, plus `favicon.ico` and `apple-touch-icon.png`.
- **Colours and type:** the `<style>` block in `index.html`.
- **Credits and metrics panel:** the model names in the desktop metrics panel are static text in `index.html`. Change them if you change models.
- **Languages:** the language picker in `index.html` and `--languages` on the producer command.

After editing, copy the files to the loopback player and run the tests; the command is under [Player changes](#player-changes).

### Step 4: Cloudflare

In `wrangler.toml`, change the Worker names, `SITE_ORIGIN`, the custom domain route and the R2 bucket names. Then follow [Cloudflare deployment](#cloudflare-deployment) to create the buckets, set the publish token, apply the lifecycle rules, and deploy to staging before production.

### Step 5: run the producer

Follow [Setup](#setup), then [Start or restart the production producer](#start-or-restart-the-production-producer), using your own output directory, domain and token file. For a dry run, first use [Run the nonstop channel locally](#run-the-nonstop-channel-locally), which publishes nothing.

---

## Roadmap

- **Video instead of stills:** short generated motion clips for each beat in place of a single image.
- **Avatars with lip-sync:** an on-screen anchor for each newsroom, lip-synced to the narration in every language.
- **Real interviews:** recorded or remote guests woven into editions alongside the generated reporting.
- **More languages:** African languages once a translation pair and a working QVAC speech profile exist for each.
- **Faster editions:** speech is now the slowest stage and runs on the CPU; moving it to the GPU is the next speed-up to test.

Audio-only HLS and moving live playlists remain in the [PRD](PRD.md) as targets. We will build them only if a concrete need appears, such as an external player or a radio partner that needs a stream URL.

---

## Operator reference

Everything below is for whoever runs or changes the system. Read [AGENTS.md](AGENTS.md) for the binding safety rules and [PRD.md](PRD.md) for the target contract and its status preface. `docs/archive/` is history, not instructions.

### Setup

Prerequisites:
- A macOS producer with Python 3.11+, Node 22+ and npm.
- The QVAC model weights, which download on first use.
- FFmpeg on the producer's `PATH`, used for AAC narration and the legacy video pipeline.
- Wrangler and Cloudflare credentials for deployment. Wrangler is pinned in the Node dev dependencies.

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
npm ci
```

The QVAC production path does not use `OPENAI_API_KEY` or the legacy Kokoro, Piper and MMS packages. Mock speech is for CI only.

### Verify

```bash
.venv/bin/python -m ruff check .
.venv/bin/python -m pytest -q
npm test
npm run test:syntax
```

Python tests use fixtures and fake model workers. JavaScript tests use JSDOM and an in-memory R2 and Durable Object double. Neither loads model weights. Real-model smoke tests and staging acceptance are separate operator checks.

### Preview a saved story

Text and one translation:

```bash
.venv/bin/news-channel beats \
  --story tests/fixtures/qvac_story.json \
  --language es \
  --output-dir output/beats
```

Real narration and images, served on loopback (add `--no-serve` to build only, or `--serve-existing` to replay a built bundle without model calls):

```bash
.venv/bin/news-channel preview \
  --story tests/fixtures/qvac_story.json \
  --next-story tests/fixtures/qvac_story_2.json \
  --languages en,es,fr \
  --assets-dir output/channel
```

A preview never consumes the queue or publishes.

### Run the nonstop channel locally

From two saved editions:

```bash
.venv/bin/news-channel air \
  --edition-file tests/fixtures/edition_robotics.json \
  --edition-file tests/fixtures/edition_planet.json \
  --languages en,es,fr \
  --output-dir output/air \
  --host 127.0.0.1 \
  --port 8766
```

From the live feed, without publishing:

```bash
.venv/bin/news-channel air \
  --live \
  --languages en,es,fr \
  --output-dir output/air-local \
  --host 127.0.0.1 \
  --port 8766
```

### Production operation

**Exactly one producer may publish to a channel.** Check before starting anything:

```bash
pgrep -af "news-channel air"
curl --fail --silent https://dap.news/health
curl --fail --silent "https://dap.news/api/channel?view=status" | python3 -m json.tool
```

#### Start or restart the production producer

The production settings are:
- output directory `output/air-robotics-full`;
- port `8767`;
- a five-minute poll;
- a 24-hour freshness window.

The preferred way to run it is the launchd job:

```bash
bash scripts/install_producer_launchd.sh                    # install: starts at login, restarts on exit
launchctl print "gui/$(id -u)/news.dap.producer"            # inspect
launchctl kickstart -k "gui/$(id -u)/news.dap.producer"     # restart onto new code
bash scripts/uninstall_producer_launchd.sh                  # remove the job (keeps media and queue)
```

The equivalent manual command:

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

- `caffeinate` prevents idle sleep, so keep the Mac on power. A launchd user agent needs the user to be logged in.
- On restart, SQLite keeps the edition queue and round-robin turns, and `checkpoint.json` keeps the current and pending generations. A finished `channel.json` is reused, and a half-made edition resumes from its checkpoints.
- Never delete `output/air-robotics-full/`.
- Never start a second output directory against production.

#### Inspect and stop

```bash
tail -f output/logs/air-24-7.log
.venv/bin/python - <<'PY'
import sqlite3
con = sqlite3.connect("output/air-robotics-full/editions.sqlite")
print(list(con.execute("select state, count(*) from editions group by state order by state")))
print(list(con.execute("select pulse, state, edition_at from editions where state in ('airing', 'preparing') order by arrival")))
PY
```

Stop only the intended PID (`kill <PRODUCER_PID>`):
- Never use a broad `pkill`.
- Never restart just because an edition is still generating.
- A failed build leaves the current public edition on air.

### Cloudflare deployment

#### One-time resources and credentials

Use separate staging and production buckets and Durable Object namespaces:

```bash
npx wrangler r2 bucket create dap-news-media-staging
npx wrangler r2 bucket create dap-news-media
npx wrangler secret put PUBLISH_TOKEN --env staging
npx wrangler secret put PUBLISH_TOKEN --env production
```

Keep the matching publisher token in a gitignored file with mode `0600`. Never print it or commit `data/`:

```bash
mkdir -p data
chmod 700 data
chmod 600 data/dap_news_production_token
```

Apply the R2 lifecycle rules:

```bash
npx wrangler r2 bucket lifecycle set dap-news-media-staging \
  --file deploy/r2-lifecycle.staging.json
npx wrangler r2 bucket lifecycle set dap-news-media \
  --file deploy/r2-lifecycle.production.json
```

`editions/` expires after 7 days in staging and 30 in production. `keep/`, `recovery/` and `descriptors/` have no expiry, and the application never deletes from R2.

#### Deploy and verify

Always deploy to staging first:

```bash
npm run deploy:staging
curl --fail --silent https://dap-news-staging.parrot-act.workers.dev/health
curl --fail --silent \
  "https://dap-news-staging.parrot-act.workers.dev/api/channel?view=status" | python3 -m json.tool
```

To publish a test edition to staging, run the producer command with a staging output directory, `--publish-url https://dap-news-staging.parrot-act.workers.dev` and the staging token file. Never point test editions at production. Promote only after staging passes these checks:
- playback;
- language switching;
- byte-range requests;
- generation handoff;
- recovery.

Then deploy to production:

```bash
npm run deploy:production
curl --fail --silent https://dap.news/health
```

How publication works:
- The producer uploads immutable media and provenance files and checks each one with a cache-busted HEAD request and its expected byte size. Then it submits one authenticated descriptor.
- The Worker stores the descriptor under `descriptors/`, recovery state under `recovery/`, and a verified emergency copy under `keep/`.
- If the coordinator is rebuilt, it restores from R2, or falls back to the emergency edition.

Durable Object code updates are deferred by default, so the outer Worker and the coordinator can briefly run different, compatible versions. For a one-off correctness fix that cannot wait, use `npx wrangler deploy --env production --durable-objects-code-update-mode immediate`. This resets the active object but keeps its storage. Do not use it routinely.

### Player changes

Edit `cloudflare/assets/`, then sync the loopback copy and test:

```bash
cp cloudflare/assets/index.html src/news_channel/live/player/index.html
cp cloudflare/assets/player.js src/news_channel/live/player/player.js
cp cloudflare/assets/favicon.ico cloudflare/assets/apple-touch-icon.png src/news_channel/live/player/
npm test
```

How the player behaves:

- **Polling:** it polls `/api/channel?view=status` about every 30 s with jitter. It also polls just after the announced handoff (`next.in`) and when the edition loops. A hidden, paused tab does not poll.
- **Descriptors:** a new generation's descriptor comes from `/api/channel?generation=<id>`, served from R2 with immutable caching. Only media recovery asks the coordinator for its full descriptor.
- **Timing:** audio time drives the text and images.
- **Pause:** pausing freezes the screen; resuming rejoins the live position.
- **Language switching:** the player checks the target language is available before switching, keeps the place within the current beat, and restores the previous language if the switch fails. The picker is keyboard-operable.
- **Replays:** never labelled on screen; the replay record stays in descriptors.
- **Header:** shows `Newsroom: <room>` and, when an edition is pending, `Next up <room> in N minutes`.
- **Original post:** a button over the story text links to it. It opens the X app on Android and iOS, and a new tab on desktop.
- **Desktop metrics panel:** sits below the square image and shows words voiced, words translated and images, headed by "Powered by the QVAC SDK". On phones, the QVAC credit is in the header instead.
- **Controls:** round 40px Material-style buttons. Muted entry shows a "Sound on" pill.

---

## Current boundaries

- Narration is one range-capable AAC (`.m4a`) file per language per edition. Audio-only HLS, moving playlists, hls.js and HLS sequence counters are PRD targets that have not been built.
- English, Spanish and French are enabled. An African language needs a configured TranslatePsy pair and a working QVAC speech profile before it can appear in the picker.
- Full-screen was deliberately removed in the accepted UI handoff.
- The production path never includes semantic judging, transcription review, image-quality models, routine human approval or per-viewer inference.

### Legacy hourly pipeline

The older `run`, `stream`, `distribute` and `ingest` commands remain for compatibility only and are not part of DAP.news production. Their OpenAI, CPU text-to-speech, MP4, HLS, Icecast and Upload-Post paths are kept separate from live playout. To run the legacy hourly bulletin:

```bash
.venv/bin/pip install -e ".[llm]"
cp .env.example .env
bash scripts/run_hourly.sh
```

The files `deploy/Caddyfile` and `deploy/mediamtx.example.yml` are legacy examples.
