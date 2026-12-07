# Alice's News — Hourly AI News Channel

24/7 multilingual news bulletins from [News Pulse](https://news-pulse-docs-4g7j.pages.grok.bot/): ingest → script → translate → CPU TTS → FFmpeg visuals → HLS air.

## Data source

The docs page is [news-pulse-docs-4g7j.pages.grok.bot](https://news-pulse-docs-4g7j.pages.grok.bot/). Its feed links go to the live API at `https://presto-ferry-g7bz.here.now` (`news_pulse.base_url`).

1. `GET /api/v1/index.json` — endpoint index  
2. `GET /api/v1/latest.json` — newest edition of every pulse  
3. RSS fallback: `/feeds/all.xml` and `/feeds/{slug}.xml`

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev,llm]"
cp .env.example .env   # OPENAI_API_KEY for script/translate
```

System tools: **ffmpeg** (required), optional **piper** / **kokoro** CLI for real TTS (defaults to mock sine TTS in dev).

Anchor idle loop (one-time, GPU-friendly generator can replace this script):

```bash
bash scripts/render_anchor_idle.sh assets/anchor/still.png assets/anchor/idle_loop.mp4
```

## Run

```bash
# One hourly bulletin (promotes to output/current/ on success)
news-channel run

# Ingest preview only
news-channel ingest

# One shared audio encode per language, fanned out to every listener
news-channel stream
```

Cron (top of hour):

```cron
5 * * * * cd /path/to/alices-news && ./scripts/run_hourly.sh >> output/logs/hourly.log 2>&1
```

Run `news-channel stream` under systemd or `tmux`. It reads only `output/current/bulletin.mp4`, encodes each language once, and serves `/stream` (primary) and `/stream/{lang}`. A failed hourly job never replaces that file, so the mount keeps playing the last good bulletin. Put a reverse proxy with response buffering off in front of it (`deploy/Caddyfile`). The picture stays the packaged HLS under `output/current/hls` — cache those files; do not play the video once per viewer from this process.

## Pipeline stages

| Stage | Module | Notes |
|-------|--------|-------|
| Ingest | `news_channel.ingest` | JSON first, RSS fallback; cross-topic ranking; seen-ID store |
| Wheel | `news_channel.rundown` | Desk throws to topic rooms. Top 20 refers to stories a room already told. |
| Script | `news_channel.script` | Cheap LLM → structured JSON bulletin |
| Translate | `news_channel.translate` | Natural rewrite per language |
| TTS | `news_channel.tts` | Kokoro → Piper → MMS → mock |
| Visuals | `news_channel.visuals` | Swappable protocol; idle anchor + waveform + cards |
| Encode | `news_channel.encode` | One MP4, multi audio + subtitle tracks |
| Clips | `news_channel.clips` | 9:16 per story per language |
| Air | `news_channel.stream` | Atomic promote + one shared audio encode per language |

## Config

All knobs live in **`config.yaml`**: languages, story counts, topics, voices, LLM model, paths.

## Tests

```bash
pytest
```

## Local QVAC story preview

The browser-composed channel is separate from the legacy hourly video pipeline. It uses Qwen3.5 9B for writing/localization, Supertonic 3 for English/Spanish/French narration, and FLUX.2 Klein for editorial images. Qwen4 and OpenCode are not required.

Install the pinned Node worker dependency:

```bash
npm install
```

Build real English and Spanish beat documents from a saved story:

```bash
.venv/bin/news-channel beats \
  --story tests/fixtures/qvac_story.json \
  --language es \
  --output-dir output/beats
```

Build real narration and one image per beat, then serve the synchronized browser preview on loopback:

```bash
.venv/bin/news-channel preview \
  --story tests/fixtures/qvac_story.json \
  --assets-dir output/preview
```

The first real run may provision model weights. Use `--no-serve` to produce the bundle without starting the preview server. Replay an existing bundle without regenerating text or media:

```bash
.venv/bin/news-channel preview \
  --story tests/fixtures/qvac_story.json \
  --assets-dir output/preview-beats \
  --serve-existing
```

Build a continuous two-story edition with pre-generated images and a rolling transcript:

```bash
.venv/bin/news-channel preview \
  --story tests/fixtures/qvac_story.json \
  --next-story tests/fixtures/qvac_story_2.json \
  --assets-dir output/channel \
  --serve-existing
```

The new commands never use the legacy mock script, translation, or speech fallbacks.

## Nonstop local channel

Run two persisted editions nonstop with three prepared languages:

```bash
.venv/bin/news-channel air \
  --edition-file tests/fixtures/edition_robotics.json \
  --edition-file tests/fixtures/edition_planet.json \
  --languages en,es,fr \
  --output-dir output/air \
  --host 127.0.0.1 \
  --port 8766
```

The supervisor prepares the next visit while the current one plays, alternates ready topics, checkpoints the current generation, and replays retained coverage if no fresh edition is ready. The browser polls the lightweight channel descriptor and changes editions or languages without a page reload.

Use the live 21-topic News Pulse source instead of saved editions:

```bash
.venv/bin/news-channel air \
  --live \
  --languages en,es,fr \
  --output-dir output/air-live \
  --port 8766
```

Latest JSON is preferred, with topic RSS fallback. Each complete accepted visit preserves source order. A newer edition supersedes only an unstarted edition for the same pulse; an airing visit always finishes.
## Cloudflare deployment

Production: **https://dap.news**

Staging: **https://dap-news-staging.parrot-act.workers.dev**

Deploy the Worker, static player, Durable Object, and R2 bindings:

```bash
wrangler deploy --env staging
wrangler deploy --env production
```

Publisher tokens are stored as Cloudflare secrets and in local, gitignored files under `data/` with mode 0600. To run the local producer and publish each prepared edition to production:

```bash
.venv/bin/news-channel air \
  --live \
  --languages en,es,fr \
  --output-dir output/air-live \
  --publish-url https://dap.news \
  --publish-token-file data/dap_news_production_token \
  --port 8766
```

The producer uploads media through authenticated Worker endpoints. The Worker writes to R2, verifies public media before posting the generation descriptor, and the Durable Object advances current and pending editions at complete-visit boundaries.
