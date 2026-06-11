#!/usr/bin/env bash
# TradeKit backend HTTP watchdog (Phase 5).
#
# Motivation: 2026-06-11 incident — trading-backend stayed pm2-"online" while
# its HTTP loop was wedged on a dead Fyers websocket (all requests timed out).
# pm2 only watches the process, not its responsiveness; this watches HTTP.
#
# Behaviour: GET / on the backend with a hard timeout. Two consecutive
# failures => pm2 restart trading-backend (+ logged). One failure alone never
# restarts (avoids flapping on a slow request).
#
# Install (server): cp to /root/TradeKit/deploy/pm2-watchdog.sh, then cron:
#   */5 * * * * /usr/bin/bash /root/TradeKit/deploy/pm2-watchdog.sh >> /root/TradeKit/pythonbackend/logs/watchdog.log 2>&1
#
# NEVER touches trading state — a backend restart rehydrates PAPER state from
# the DB (Sessions 13–17 logic). No broker call. No LIVE surface.
set -u

URL="http://127.0.0.1:8000/"
TIMEOUT_S=10
STATE_FILE="/tmp/tradekit_watchdog_failcount"

code=$(curl -s -m "$TIMEOUT_S" -o /dev/null -w '%{http_code}' "$URL" || echo "000")

if [ "$code" = "200" ]; then
    rm -f "$STATE_FILE"
    exit 0
fi

fails=$(( $(cat "$STATE_FILE" 2>/dev/null || echo 0) + 1 ))
echo "$fails" > "$STATE_FILE"
echo "$(date -u +%FT%TZ) WATCHDOG_FAIL code=$code consecutive=$fails"

if [ "$fails" -ge 2 ]; then
    echo "$(date -u +%FT%TZ) WATCHDOG_RESTART trading-backend (unresponsive x$fails)"
    pm2 restart trading-backend --update-env
    rm -f "$STATE_FILE"
fi
