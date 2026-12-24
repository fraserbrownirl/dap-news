#!/usr/bin/env bash
set -uo pipefail

# Single-instance lock: exactly one producer may publish to a channel.
exec 9>/var/lock/dap-news-producer.lock
flock -n 9 || exit 0

DAP_DIR="${DAP_DIR:-/workspace/dap-news}"
OUTPUT_DIR="${OUTPUT_DIR:-output/air-robotics-full}"
PUBLISH_URL="${PUBLISH_URL:-https://dap.news}"
TOKEN_FILE="${TOKEN_FILE:-data/dap_news_production_token}"
LANGUAGES="${LANGUAGES:-en,es,fr,de,pt,it,nl,pl,ru,uk,tr,ar,hi,ja,ko}"
SPEECH_WORKERS="${SPEECH_WORKERS:-3}"
SPEECH_THREADS="${SPEECH_THREADS:-2}"
TEXT_WORKERS="${TEXT_WORKERS:-2}"
ANIMATE_BEATS="${ANIMATE_BEATS:--1}"
ANIMATE_EVERY="${ANIMATE_EVERY:-2}"
FRESHNESS_SEC="${FRESHNESS_SEC:-86400}"
POLL_INTERVAL="${POLL_INTERVAL:-300}"
PORT="${PORT:-8767}"

cd "$DAP_DIR"
mkdir -p output/logs
export PYTHONUNBUFFERED=1
export PATH="/usr/local/bin:/usr/bin:/bin:${PATH:-}"
export QVAC_IMAGE_ENGINE="${QVAC_IMAGE_ENGINE:-flux3}"
export QVAC_SPEECH_DEVICE="${QVAC_SPEECH_DEVICE:-gpu}"
export QVAC_SPEECH_THREADS="${QVAC_SPEECH_THREADS:-$SPEECH_THREADS}"
export QVAC_VIDEO_ENGINE="${QVAC_VIDEO_ENGINE:-world}"

if [ ! -f "$TOKEN_FILE" ]; then
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) [supervisor] ERROR: missing token file $DAP_DIR/$TOKEN_FILE" >> output/logs/air-24-7.log
  exit 1
fi

while true; do
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) [supervisor] starting dap-news BBC adapt producer (21 pulses, ${LANGUAGES}, text-workers=${TEXT_WORKERS}, speech-workers=${SPEECH_WORKERS}x${SPEECH_THREADS}t ${QVAC_SPEECH_DEVICE} overlap-speech, image=${QVAC_IMAGE_ENGINE}, video=${QVAC_VIDEO_ENGINE} every=${ANIMATE_EVERY} limit=${ANIMATE_BEATS})" >> output/logs/air-24-7.log
  .venv/bin/news-channel air \
    --live \
    --broadcast-mode adapt \
    --languages "$LANGUAGES" \
    --text-workers "$TEXT_WORKERS" \
    --speech-workers "$SPEECH_WORKERS" \
    --speech-threads "$SPEECH_THREADS" \
    --overlap-speech \
    --freshness-sec "$FRESHNESS_SEC" \
    --animate-beats "$ANIMATE_BEATS" \
    --animate-every "$ANIMATE_EVERY" \
    --output-dir "$OUTPUT_DIR" \
    --publish-url "$PUBLISH_URL" \
    --publish-token-file "$TOKEN_FILE" \
    --host 127.0.0.1 \
    --port "$PORT" \
    --poll-interval "$POLL_INTERVAL" \
    >> output/logs/air-24-7.log 2>&1
  code=$?
  echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) [supervisor] producer exited with code $code; restarting in 10s" >> output/logs/air-24-7.log
  sleep 10
done
