#!/usr/bin/env bash
set -euo pipefail
DOMAIN="gui/$(id -u)"
LABEL="news.dap.producer"
launchctl bootout "$DOMAIN/$LABEL"
rm -f "$HOME/Library/LaunchAgents/$LABEL.plist"
echo "Stopped and removed $LABEL; queue and media were retained."
