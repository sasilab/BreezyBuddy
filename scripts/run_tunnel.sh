#!/bin/bash
# Start BreezeBuddy AND expose it through a Cloudflare Tunnel.
# Requires `cloudflared` to be installed:
# https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/install-and-setup/installation/
set -e
echo "🌍 Starting BreezyBuddy with public tunnel..."
cd "$(dirname "$0")/.."

# Install uv if not present
if ! command -v uv &> /dev/null; then
  echo "Installing uv..."
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$PATH"
fi

# Create venv and install deps
uv venv
source .venv/bin/activate
uv pip install -e .

cd backend
uvicorn main:app --host 0.0.0.0 --port 8000 &
UVICORN_PID=$!
trap "kill $UVICORN_PID 2>/dev/null" EXIT
sleep 2
cloudflared tunnel --url http://localhost:8000
