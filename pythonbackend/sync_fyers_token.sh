#!/bin/bash
# Sync Fyers access token from data/fyers-token.json → .env FIA_TOKEN
# Run this after each daily Fyers login to keep MCP token current.
# Usage: bash pythonbackend/sync_fyers_token.sh

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TOKEN_FILE="$SCRIPT_DIR/data/fyers-token.json"
ENV_FILE="$SCRIPT_DIR/.env"

# ── validate inputs ───────────────────────────────────────────────────────────
if [ ! -f "$TOKEN_FILE" ]; then
  echo "ERROR: Token file not found: $TOKEN_FILE"
  echo "  Hint: Log in via the dashboard 'Login with Fyers' button first."
  exit 1
fi

if [ ! -f "$ENV_FILE" ]; then
  echo "ERROR: .env not found: $ENV_FILE"
  exit 1
fi

# ── extract token ─────────────────────────────────────────────────────────────
TOKEN=$(python3 -c "
import json, sys
try:
    d = json.load(open('$TOKEN_FILE'))
    t = d.get('access_token', '')
    if not t:
        print('ERROR: access_token key is empty in fyers-token.json', file=sys.stderr)
        sys.exit(1)
    print(t)
except Exception as e:
    print(f'ERROR: {e}', file=sys.stderr)
    sys.exit(1)
")

if [ $? -ne 0 ]; then
  echo "$TOKEN"   # error message is already printed to stderr by python
  exit 1
fi

# ── update .env ───────────────────────────────────────────────────────────────
# Replace the FIA_TOKEN line in-place. Works on both Linux (sed -i) and macOS (sed -i '').
if grep -q "^FIA_TOKEN=" "$ENV_FILE"; then
  # Portable sed: try GNU first, fall back to macOS
  if sed --version 2>/dev/null | grep -q GNU; then
    sed -i "s|^FIA_TOKEN=.*|FIA_TOKEN=$TOKEN|" "$ENV_FILE"
  else
    sed -i '' "s|^FIA_TOKEN=.*|FIA_TOKEN=$TOKEN|" "$ENV_FILE"
  fi
  echo "✓ FIA_TOKEN updated in .env"
else
  # Key doesn't exist yet — append it
  echo "FIA_TOKEN=$TOKEN" >> "$ENV_FILE"
  echo "✓ FIA_TOKEN appended to .env"
fi

echo "  Token (first 40 chars): ${TOKEN:0:40}..."
echo ""
echo "Done. Restart the MCP server (or Claude Code) to pick up the new token."
