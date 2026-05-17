#!/bin/bash
# Trading Platform — start BOTH backend (port 8000) + frontend (port 3000)
# Usage:  bash start-all.sh           — normal start
#         bash start-all.sh --rebuild — rebuild UI first (run after code changes)

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV="$ROOT/.venv"
UI="$ROOT/trading-ui"
BACKEND="$ROOT/pythonbackend"
PORT_BACKEND=8000
PORT_FRONTEND=3000

# ── sanity checks ─────────────────────────────────────────────────────────────
if [ ! -f "$VENV/bin/python3" ]; then
  echo "ERROR: .venv not found. Expected at: $ROOT/.venv"
  exit 1
fi
if [ ! -d "$UI/node_modules" ]; then
  echo "ERROR: node_modules missing."
  echo "  Fix: cd trading-ui && npm install"
  exit 1
fi

# ── helper: wait for a port to accept connections ────────────────────────────
wait_for_port() {
  local PORT=$1 LABEL=$2 PID=$3 MAX=$4
  echo "  Waiting for $LABEL..."
  for i in $(seq 1 $MAX); do
    sleep 2
    if curl -s "http://127.0.0.1:$PORT/" > /dev/null 2>&1; then
      echo "  $LABEL ready ✓  (${i}x2s)"
      return 0
    fi
    if ! kill -0 $PID 2>/dev/null; then
      echo ""
      echo "ERROR: $LABEL crashed before it was ready."
      return 1
    fi
    printf "  .  (${i}/${MAX})\r"
  done
  echo ""
  echo "ERROR: $LABEL did not respond after $((MAX * 2))s."
  return 1
}

# ── kill anything already on these ports ──────────────────────────────────────
for PORT in $PORT_BACKEND $PORT_FRONTEND; do
  PID=$(lsof -ti:$PORT 2>/dev/null)
  if [ -n "$PID" ]; then
    echo "Stopping existing process on port $PORT (PID $PID)..."
    kill -9 $PID 2>/dev/null
    sleep 1
  fi
done

# ── optional rebuild ──────────────────────────────────────────────────────────
if [ "$1" = "--rebuild" ]; then
  echo ""
  echo "▶ Rebuilding frontend (this takes ~60s, run once after code changes)..."
  cd "$UI"
  npm run build
  if [ $? -ne 0 ]; then
    echo "ERROR: Frontend build failed. Check output above."
    exit 1
  fi
  echo "  Build complete ✓"
fi

# ── start backend ─────────────────────────────────────────────────────────────
echo ""
echo "▶ Starting backend  → http://127.0.0.1:$PORT_BACKEND"
cd "$BACKEND"
"$VENV/bin/python3" main.py > "$ROOT/backend.log" 2>&1 &
BACKEND_PID=$!

wait_for_port $PORT_BACKEND "Backend" $BACKEND_PID 20
if [ $? -ne 0 ]; then
  echo "--- last 30 lines of backend.log ---"
  tail -30 "$ROOT/backend.log"
  exit 1
fi

# ── start frontend ────────────────────────────────────────────────────────────
echo ""
echo "▶ Starting frontend → http://127.0.0.1:$PORT_FRONTEND"
cd "$UI"

# Use pre-built start if .next/BUILD_ID exists, otherwise dev mode
if [ -f "$UI/.next/BUILD_ID" ]; then
  npm run start > "$ROOT/frontend.log" 2>&1 &
  FRONTEND_MODE="production"
else
  npm run dev > "$ROOT/frontend.log" 2>&1 &
  FRONTEND_MODE="dev"
fi
FRONTEND_PID=$!

# Production start: ready in ~5s. Dev compile: up to 90s.
MAX_WAIT=45
if [ "$FRONTEND_MODE" = "dev" ]; then MAX_WAIT=45; fi

wait_for_port $PORT_FRONTEND "Frontend ($FRONTEND_MODE)" $FRONTEND_PID $MAX_WAIT
if [ $? -ne 0 ]; then
  echo "--- last 30 lines of frontend.log ---"
  tail -30 "$ROOT/frontend.log"
  echo ""
  echo "TIP: Run  bash start-all.sh --rebuild  to rebuild the frontend first."
  exit 1
fi

# ── all good ──────────────────────────────────────────────────────────────────
echo ""
echo "════════════════════════════════════════"
echo " Trading Platform is RUNNING"
echo " Open: http://127.0.0.1:$PORT_FRONTEND"
echo " Press Ctrl+C to stop everything"
echo "════════════════════════════════════════"
echo ""
echo "Live backend log:"
echo "─────────────────"

trap "echo ''; echo 'Stopping...'; kill $BACKEND_PID $FRONTEND_PID 2>/dev/null; exit 0" INT TERM

tail -f "$ROOT/backend.log" &
wait $BACKEND_PID $FRONTEND_PID
