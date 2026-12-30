#!/usr/bin/env bash
# Start the backend and serve the app from one place.
set -e
cd "$(dirname "$0")"

if [ -f .env ]; then
  set -a; . ./.env; set +a
fi

if [ -z "$GEMINI_API_KEY" ] && [ -z "$ANTHROPIC_API_KEY" ]; then
  echo "No AI key is set — the app will fall back to sample cases."
  echo "  export GEMINI_API_KEY=...      # free: https://aistudio.google.com/api-keys"
  echo
fi

python3 -m pip install -q -r backend/requirements.txt
echo "Patta running on http://127.0.0.1:8000"
exec python3 -m uvicorn backend.main:app --reload --port 8000
