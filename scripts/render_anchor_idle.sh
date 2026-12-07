#!/usr/bin/env bash
# One-time GPU step: turn anchor still into a short idle loop (swap in your generator).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
STILL="${1:-$ROOT/assets/anchor/still.png}"
OUT="${2:-$ROOT/assets/anchor/idle_loop.mp4}"
mkdir -p "$(dirname "$OUT")"
# Placeholder: subtle Ken Burns loop until a generative video model is wired in.
ffmpeg -y -loop 1 -i "$STILL" -vf "scale=1920:1080,zoompan=z='min(zoom+0.0003,1.05)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=125:s=1920x1080:fps=25" -t 5 -c:v libx264 -pix_fmt yuv420p "$OUT"
echo "Wrote $OUT"