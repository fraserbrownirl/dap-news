# DAP.news — local-QVAC continuous news channel

DAP.news is a browser-composed news channel produced on one private Mac with local QVAC models. Complete News Pulse topic editions become English, Spanish, and French narration, synchronized rolling HTML text, and shared editorial images. Cloudflare serves the finished assets; viewers never contact the producer.

**Production:** https://dap.news

**Staging:** https://dap-news-staging.parrot-act.workers.dev

This is the working MVP, not a claim that every target in [PRD.md](PRD.md) is complete. In particular, the current player uses verified WAV narration, not the PRD’s target audio-only HLS. See **Current boundaries** below.

## Start here

- [AGENTS.md](AGENTS.md): binding project conventions and safety rules for coding agents.
- [PRD.md](PRD.md): target product and acceptance contract, with a current-status preface.
- `src/news_channel/live/`: ingest, scheduling, QVAC production, publication, and local preview.
- `cloudflare/worker.js`: public status/media API and Durable Object coordinator.
- `cloudflare/assets/`: deployed player.
- `src/news_channel/live/player/`: loopback copy of the same player; keep both copies identical.
- `docs/archive/`: historical assignments and design notes, not current instructions.

## Prerequisites

- macOS producer with Python 3.11+, Node 22+, npm, and the QVAC runtime/model weights.
- FFmpeg only for the legacy video pipeline; the current WAV browser path does not encode video.
- Wrangler and Cloudflare credentials for deployment. The Node dev dependencies pin Wrangler.

Set up from the repository root:

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
npm ci
```

`OPENAI_API_KEY` and the legacy Kokoro/Piper/MMS packages are not used by the QVAC production path. Mock speech is CI-only.

## Verify

```bash
.venv/bin/python -m ruff check .
.venv/bin/python -m pytest -q
npm test
npm run test:syntax
```

Python tests use fixtures and fake model workers. JavaScript tests use JSDOM and an in-memory R2/Durable Object double. Neither loads model weights. Real-model smoke tests and staging acceptance are separate operator checks, not silent CI substitutions.

## Local saved-edition preview

Build text and one localization from a saved source story:

```bash
.venv/bin/news-channel beats \
  --story tests/fixtures/qvac_story.json \
  --language es \
  --output-dir output/beats
```

Generate real QVAC narration and beat images, then serve on loopback:

```bash
.venv/bin/news-channel preview \
  --story tests/fixtures/qvac_story.json \
  --next-story tests/fixtures/qvac_story_2.json \
  --languages en,es,fr \
  --assets-dir output/channel
```

Use `--no-serve` to build without opening a server. Replay an existing bundle without model calls:

```bash
.venv/bin/news-channel preview \
  --story tests/fixtures/qvac_story.json \
  --next-story tests/fixtures/qvac_story_2.json \
  --languages en,es,fr \
  --assets-dir output/channel \
  --serve-existing
```

A preview never consumes the continuous queue or publishes to Cloudflare.

## Run the nonstop channel locally

Two saved editions:

```bash
.venv/bin/news-channel air \
  --edition-file tests/fixtures/edition_robotics.json \
  --edition-file tests/fixtures/edition_planet.json \
  --languages en,es,fr \
  --output-dir output/air \
  --host 127.0.0.1 \
  --port 8766
```

Live 21-topic ingest without Cloudflare publication:

```bash
.venv/bin/news-channel air \
  --live \
  --languages en,es,fr \
  --output-dir output/air-local \
  --host 127.0.0.1 \
  --port 8766
```

The supervisor polls `/api/v1/index.json`, `/api/v1/latest.json`, and catalog metadata, falling back to topic RSS when latest JSON fails or omits a topic. It preserves complete editions and source order, supersedes only unstarted work for the same pulse, and selects ready pulses round-robin. The current production run intentionally accepts source editions up to 24 hours old; this does not make older reporting newly reported.

## Production operation

### Do not start a duplicate

Check first:

```bash
pgrep -af "news-channel air"
curl --fail --silent https://dap.news/health
curl --fail --silent "https://dap.news/api/channel?view=status" | python3 -m json.tool
```

The production publisher uses one persistent output directory and one loopback port. Do not start another command with a different output directory against the same production channel.

### Start or restart the production producer

The established production settings are `output/air-robotics-full`, port `8767`, a five-minute poll, and a 24-hour source-age window:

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

`caffeinate` prevents idle sleep while that process runs. Keep the Mac connected to power. Closing a terminal or coding-agent session does not replace this producer. For restart resilience after login, install the launchd job described below instead of relying only on `nohup`.

On restart, SQLite retains edition visits and round-robin turns; `checkpoint.json` retains current and pending local generations. An existing `channel.json` is reused rather than regenerated. Do not delete `output/air-robotics-full/` during routine recovery.

### Inspect and stop

```bash
tail -f output/logs/air-24-7.log
.venv/bin/python - <<'PY'
import sqlite3
con = sqlite3.connect("output/air-robotics-full/editions.sqlite")
print(list(con.execute("select state, count(*) from editions group by state order by state")))
print(list(con.execute("select pulse, state, edition_at from editions where state in ('airing', 'preparing') order by arrival")))
PY
```

Stop only the intended PID:

```bash
kill <PRODUCER_PID>
```

Do not use a broad `pkill` and do not restart merely because the next packet is still generating. Cloudflare keeps the current edition available and marks replays with their original edition time. A failed build leaves the current public generation intact.

### launchd supervision

On the producer Mac, install the user launchd job with:

```bash
bash scripts/install_producer_launchd.sh
```

This generates a job for the current checkout, uses the established production command, starts at login, and restarts on unexpected exit. Inspect or stop it with:

```bash
launchctl print "gui/$(id -u)/news.dap.producer"
launchctl kickstart "gui/$(id -u)/news.dap.producer"
bash scripts/uninstall_producer_launchd.sh
```

The uninstall script stops and removes only this user job; it does not delete media or queue state. A launchd user agent requires the user session to be logged in.

## Cloudflare deployment

### One-time resources and publisher credentials

Use separate staging and production buckets and Durable Object namespaces:

```bash
npx wrangler r2 bucket create dap-news-media-staging
npx wrangler r2 bucket create dap-news-media
npx wrangler secret put PUBLISH_TOKEN --env staging
npx wrangler secret put PUBLISH_TOKEN --env production
```

Store the corresponding publisher token in a local gitignored file with mode `0600`:

```bash
mkdir -p data
chmod 700 data
chmod 600 data/dap_news_production_token
```

Never print the token or commit `data/`. A normal code deployment does not require token rotation.

Apply the declared R2 lifecycle policies:

```bash
npx wrangler r2 bucket lifecycle set dap-news-media-staging \
  --file deploy/r2-lifecycle.staging.json
npx wrangler r2 bucket lifecycle set dap-news-media \
  --file deploy/r2-lifecycle.production.json
```

`editions/` expires after 7 days in staging and 30 days in production. `keep/` holds the permanent emergency edition; `recovery/` and `descriptors/` hold committed recovery records. Those three prefixes intentionally have no expiration rule. Ordinary application paths do not delete R2 objects.

### Deploy and verify

Always check staging first:

```bash
npm run deploy:staging
curl --fail --silent https://dap-news-staging.parrot-act.workers.dev/health
curl --fail --silent \
  "https://dap-news-staging.parrot-act.workers.dev/api/channel?view=status" | python3 -m json.tool
```

Publish a saved fixture to staging by replacing the output directory and token file in the production command with staging-specific values. Do not point test fixtures at production. After staging playback, language switching, media ranges, generation handoff, and recovery pass:

```bash
npm run deploy:production
curl --fail --silent https://dap.news/health
```

The producer uploads immutable media and provenance documents, verifies cache-busted public HEAD responses and byte sizes, then submits one authenticated descriptor. The Worker stores descriptors under `descriptors/`, recovery state under `recovery/`, and a verified emergency copy under `keep/`. On coordinator reconstruction, R2 restores current/pending state or falls back to the emergency replay.

Durable Object code updates are deferred by default, so a new outer Worker and an active coordinator can briefly run different compatible versions. For a one-off correctness deployment that cannot wait, the verified rollout used `npx wrangler deploy --env production --durable-objects-code-update-mode immediate`; this resets the active object but preserves its storage. Do not use immediate mode as a routine substitute for backward-compatible deployments.

## Player changes

Edit `cloudflare/assets/index.html` and `player.js`, then synchronize the loopback copies:

```bash
cp cloudflare/assets/index.html src/news_channel/live/player/index.html
cp cloudflare/assets/player.js src/news_channel/live/player/player.js
npm test
```

The player polls `/api/channel?view=status` and downloads the full multilingual descriptor only at generation changes or media recovery. Language changes preflight the target and restore the previous language on failure. Pause is deliberate; resume rejoins the current channel position. Replay state includes the original edition timestamp.

## Current boundaries

- Current production narration is a range-capable WAV per language per edition. Audio-only HLS, moving live playlists, and hls.js remain target work in the PRD; do not claim they are shipped.
- English, Spanish, and French are enabled. African languages require both a configured TranslatePsy pair and a real QVAC speech profile before appearing in the picker.
- The coordinator preserves generations and emergency recovery; it does not yet maintain HLS media/discontinuity sequence counters.
- Full-screen was deliberately removed in the accepted UI handoff.
- No semantic judging, transcription review, image-quality model, routine human approval, or per-viewer inference belongs in this production path.

## Legacy hourly pipeline

The original `run`, `stream`, `distribute`, and legacy `ingest` commands remain compatibility entry points. They are not the DAP.news production architecture. Their OpenAI, CPU-TTS, MP4, HLS, Icecast, and Upload-Post settings remain isolated from live QVAC playout.

For the legacy hourly bulletin only:

```bash
.venv/bin/pip install -e ".[llm]"
cp .env.example .env
bash scripts/run_hourly.sh
```

See `deploy/Caddyfile` and `deploy/mediamtx.example.yml` for legacy examples, not current Cloudflare production. Historical planning documents are under `docs/archive/`.
