#!/bin/bash
# Trading Backend — start script
# Usage: bash start.sh

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV="$SCRIPT_DIR/../.venv"
PORT=8000

if [ ! -f "$VENV/bin/python3" ]; then
  echo "ERROR: Virtual environment not found at $VENV"
  exit 1
fi

# Kill any existing process on port 8000
EXISTING=$(lsof -ti:$PORT 2>/dev/null)
if [ -n "$EXISTING" ]; then
  echo "Stopping existing backend on port $PORT (PID: $EXISTING)..."
  kill -9 $EXISTING 2>/dev/null
  sleep 1
  echo "Stopped."
fi

echo "Starting Trading Backend on port $PORT..."
cd "$SCRIPT_DIR"
"$VENV/bin/python3" main.py
