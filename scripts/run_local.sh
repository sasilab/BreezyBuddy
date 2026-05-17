#!/bin/bash
# Start BreezeBuddy locally on port 8000 using uv for dependency management.
set -e
echo "🌤️  Starting BreezyBuddy..."
cd "$(dirname "$0")/.."

# Install uv if not present
if ! command -v uv &> /dev/null; then
  echo "Installing uv..."
  curl -LsSf https://astral.sh/uv/install.sh | sh
  # Pick up the freshly-installed binary in this shell session.
  export PATH="$HOME/.local/bin:$PATH"
fi

# Create venv and install deps
uv venv
source .venv/bin/activate
uv pip install -e .

cd backend
echo ""
echo "👉 Open http://localhost:8000 in your browser"
echo ""
uvicorn main:app --reload --host 0.0.0.0 --port 8000
