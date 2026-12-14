#!/usr/bin/env bash
set -euo pipefail

# Turnkey bootstrap for a fresh Ubuntu/Vast GPU producer host (e.g. RTX 6000 Ada 48 GB).
# Usage on a brand-new server:
#   curl -fsSL https://raw.githubusercontent.com/fraserbrownirl/dap-news/main/deploy/setup_gpu_producer.sh | bash
# Then copy your local gitignored token once (from your laptop):
#   scp -P <PORT> data/dap_news_production_token root@<HOST>:/workspace/dap-news/data/dap_news_production_token
#   ssh -p <PORT> root@<HOST> 'chmod 600 /workspace/dap-news/data/dap_news_production_token && setsid nohup /root/run_dap_producer.sh </dev/null >/dev/null 2>&1 &'

REPO_URL="${REPO_URL:-https://github.com/fraserbrownirl/dap-news.git}"
DAP_DIR="${DAP_DIR:-/workspace/dap-news}"

echo "[setup] Installing system dependencies..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq git curl ffmpeg sqlite3 python3 python3-venv python3-pip ca-certificates gnupg

if ! command -v node >/dev/null 2>&1 || [ "$(node -p 'parseInt(process.versions.node, 10)')" -lt 22 ]; then
  echo "[setup] Installing Node.js 22.x..."
  curl -fsSL https://deb.nodesource.com/setup_22.x | bash -
  apt-get install -y -qq nodejs
fi

echo "[setup] Runtime versions: node $(node -v), $(python3 --version), $(ffmpeg -version | head -n 1)"

mkdir -p "$(dirname "$DAP_DIR")"
if [ -d "$DAP_DIR/.git" ]; then
  echo "[setup] Updating existing repo at $DAP_DIR..."
  git -C "$DAP_DIR" pull --ff-only origin main
else
  echo "[setup] Cloning $REPO_URL into $DAP_DIR..."
  git clone "$REPO_URL" "$DAP_DIR"
fi

cd "$DAP_DIR"

echo "[setup] Setting up Python virtualenv..."
if [ ! -d ".venv" ]; then
  python3 -m venv .venv
fi
.venv/bin/pip install --upgrade pip -q
.venv/bin/pip install -e . -q

echo "[setup] Installing pinned Node/QVAC SDK dependencies..."
npm ci --no-audit --no-fund

mkdir -p data output/logs
chmod 700 data

echo "[setup] Installing supervisor (/root/run_dap_producer.sh) and Vast boot hook (/root/onstart.sh)..."
install -m 755 "$DAP_DIR/deploy/run_dap_producer.sh" /root/run_dap_producer.sh
cat >/root/onstart.sh <<'EOF'
#!/bin/bash
# This file is run on instance start. Output in /var/log/onstart.log
setsid nohup /root/run_dap_producer.sh </dev/null >/dev/null 2>&1 &
EOF
chmod 755 /root/onstart.sh

if [ -f "$DAP_DIR/data/dap_news_production_token" ]; then
  chmod 600 "$DAP_DIR/data/dap_news_production_token"
  if pgrep -af "news-channel air" >/dev/null 2>&1; then
    echo "[setup] Producer is already running."
  else
    echo "[setup] Token found; starting producer supervisor..."
    setsid nohup /root/run_dap_producer.sh </dev/null >/dev/null 2>&1 &
    sleep 2
    pgrep -af "news-channel air|run_dap_producer" || true
  fi
else
  echo ""
  echo "[setup] Almost done! Copy your production token (mode 0600) from your local machine:"
  echo "  scp -P <PORT> data/dap_news_production_token root@<HOST>:$DAP_DIR/data/dap_news_production_token"
  echo "  ssh -p <PORT> root@<HOST> 'chmod 600 $DAP_DIR/data/dap_news_production_token && setsid nohup /root/run_dap_producer.sh </dev/null >/dev/null 2>&1 &'"
  echo ""
  echo "QVAC models (~48 GB) will download automatically to /root/.qvac on first run."
fi
