#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DOMAIN="gui/$(id -u)"
LABEL="news.dap.producer"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

if pgrep -f "news-channel air.*--output-dir output/air-robotics-full" >/dev/null; then
  echo "A production producer is already running. Stop its exact PID before installing launchd." >&2
  exit 1
fi
for required in "$ROOT/.venv/bin/news-channel" "$ROOT/data/dap_news_production_token"; do
  if [[ ! -f "$required" ]]; then
    echo "Required file is missing: $required" >&2
    exit 1
  fi
done
command -v node >/dev/null
command -v caffeinate >/dev/null
mkdir -p "$HOME/Library/LaunchAgents" "$ROOT/output/logs"

python3 - "$ROOT" "$PLIST" "$(dirname "$(command -v node)")" <<'PY'
import plistlib
import sys
from pathlib import Path

root, destination, node_dir = sys.argv[1:]
plist = {
    "Label": "news.dap.producer",
    "WorkingDirectory": root,
    "ProgramArguments": [
        "/usr/bin/caffeinate",
        "-dims",
        str(Path(root) / ".venv/bin/news-channel"),
        "air",
        "--live",
        "--languages", "en,es,fr",
        "--freshness-sec", "86400",
        "--output-dir", "output/air-robotics-full",
        "--publish-url", "https://dap.news",
        "--publish-token-file", "data/dap_news_production_token",
        "--host", "127.0.0.1",
        "--port", "8767",
        "--poll-interval", "300",
    ],
    "EnvironmentVariables": {
        "PATH": f"{node_dir}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
    },
    "RunAtLoad": True,
    "KeepAlive": True,
    "ThrottleInterval": 10,
    "ProcessType": "Background",
    "StandardOutPath": str(Path(root) / "output/logs/air-24-7.log"),
    "StandardErrorPath": str(Path(root) / "output/logs/air-24-7.log"),
}
with Path(destination).open("wb") as output:
    plistlib.dump(plist, output, sort_keys=True)
PY

launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
launchctl bootstrap "$DOMAIN" "$PLIST"
launchctl kickstart "$DOMAIN/$LABEL"
echo "Installed $LABEL. Logs: $ROOT/output/logs/air-24-7.log"
