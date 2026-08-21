#!/bin/bash
# C6 supervised single-leg LIVE validation — ONE-COMMAND run. BRANCH-ONLY.
#
#   SHAPE=CE_ONLY STRIKE=S3 bash /root/TradeKit/deploy/c6_validation_run.sh
#
# Defaults: SHAPE=CE_ONLY STRIKE=S3 TARGET=150 SL=20 START=09:15:00
# Overridable: SHAPE (CE_ONLY|PE_ONLY), STRIKE (S1..S5), TARGET, SL, START.
#
# Does, in order: config (LONG only, chosen shape+strike, 1 lot, maxTrades 1,
# ignore-logic, trailing off, SHORT disabled) -> precondition readout -> authorize
# the supervised-validation gate -> wait for the entry -> fire a FRESH reconciliation
# the moment the trade appears and again 90s later -> REVOKE the gate.
#
# Refuses to run outside 08:20-09:14 IST: the authorization lives 60 minutes, so an
# early run expires before the entry.
#
# LONG only, by design. SHORT + CE_ONLY is a naked short call.
# This file exists ONLY on c6-single-leg-live-validation and goes away on rollback.
set -u
# The production server runs in UTC. Every time comparison here is about IST (market
# hours, the 09:15 arm time, the run window), so pin the timezone for this script and
# every child it spawns (date, sqlite3 date('now','localtime')). Without this the
# 08:20-09:14 guard reads UTC and refuses at 09:02 IST, and — silently worse — the
# entry-wait deadline resolves 09:15 UTC = 14:45 IST and waits five hours.
export TZ=Asia/Kolkata
SHAPE="${SHAPE:-CE_ONLY}"; STRIKE="${STRIKE:-S3}"
TARGET="${TARGET:-150}"; SL="${SL:-20}"; START="${START:-09:15:00}"
B=localhost:8000; R=/root/TradeKit

case "$SHAPE" in CE_ONLY|PE_ONLY) ;; *) echo "SHAPE must be CE_ONLY or PE_ONLY"; exit 1;; esac
case "$STRIKE" in S1|S2|S3|S4|S5) ;; *) echo "STRIKE must be S1..S5"; exit 1;; esac

NOW=$(date +%H%M); if [ "$NOW" -lt 0820 ] || [ "$NOW" -gt 0914 ]; then
  echo "REFUSING: run this between 08:20 and 09:14 IST (now $(date +%H:%M))."
  echo "Authorization lives 60 minutes; too early and it expires before $START."; exit 1; fi

K=$(grep '^TRADEKIT_API_KEY=' $R/pythonbackend/.env | cut -d= -f2- | tr -d '"'"'"'" ')
[ -n "$K" ] || { echo "no API key"; exit 1; }
lc=$(echo "$STRIKE" | tr 'A-Z' 'a-z')
SCOPE=$(python3 -c "print(__import__('json').dumps({('s%d'%i):(('s%d'%i)=='$lc') for i in range(1,6)}))")

echo "== C6 validation setup =================================="
echo "shape=$SHAPE strike=$STRIKE lots=1 target=$TARGET sl=$SL start=$START"
echo "branch: $(git -C $R rev-parse --abbrev-ref HEAD) @ $(git -C $R rev-parse --short HEAD)"

echo "-- 1/4 config --"
curl -s -X PUT $B/api/v1/strategy/config -H 'Content-Type: application/json' -H "X-API-Key: $K" \
 -d "{\"config\":{\"index\":\"NIFTY\",\"short\":{\"enabled\":false},\"long\":{\"enabled\":true,\"lots\":1,\"maxTrades\":1,\"ignoreLogic\":true,\"startTime\":\"$START\",\"openingTradeMode\":\"$SHAPE\",\"restrictScope\":true,\"scope\":$SCOPE,\"fixedSL\":$SL,\"fixedTarget\":$TARGET,\"trailingSL\":{\"enabled\":false,\"activation\":15,\"distance\":10}}}}" | jq -r .status
curl -s "$B/api/v1/strategy/config?index=NIFTY" | jq -c '.data.long|{openingTradeMode,startTime,lots,maxTrades,fixedSL,fixedTarget,scope:(.scope|with_entries(select(.value))|keys)}'

echo "-- 2/4 preconditions --"
curl -s $B/api/v1/strategy/status | jq -c '{engine:.data.engineRunning}'
curl -s $B/api/v1/live/execution-mode | jq -c '{mode:.data.selectedMode,estop:.data.emergencyStop}'
curl -s $B/api/v1/live/reconciliation | jq -c '{recon:.data.statusValue,blocked:.data.entriesBlocked}'

echo "-- 3/4 authorize --"
curl -s -X POST $B/api/v1/live/c6-single-leg-validation/authorize -H 'Content-Type: application/json' -H "X-API-Key: $K" \
 -d "{\"phrase\":\"AUTHORIZE C6 SUPERVISED SINGLE LEG LIVE VALIDATION\",\"operator\":\"yuvi\",\"reason\":\"C6 $SHAPE held-position validation, $STRIKE, 1 lot\"}" \
 | jq -c '{status:.data.status,expiresAt:.data.expiresAt}'
curl -s $B/api/v1/live/readiness | jq -c '{c6:.data.c6SingleLegLive,blockers:.data.blockers}'

echo "-- 4/4 waiting for entry at $START (resolve fires automatically) --"
# 0.3s poll: the position can be closed by an exit within ~1s (observed 2026-08-20
# S2 STRUCTURE_BREAK at T+1s), and a reconciliation that lands after the close proves
# nothing. Detection latency is the whole game here.
TID=""; DEADLINE=$(( $(date -d "$START" +%s) + 165 ))
while [ "$(date +%s)" -lt "$DEADLINE" ]; do
  TID=$(sqlite3 $R/strategy_data.db "SELECT trade_id FROM trades WHERE date=date('now','localtime') AND strike_label='$STRIKE' ORDER BY entry_time DESC LIMIT 1;")
  [ -n "$TID" ] && break; sleep 0.3
done
if [ -z "$TID" ]; then
  echo "NO ENTRY by deadline — check MARKET_OPEN_ENTRY_DECISION in pm2 logs"
else
  echo "ENTERED: $TID"
  # RESOLVE FIRST, ask questions after. Everything else can be read post-close; a
  # reconciliation against an OPEN single-leg position cannot. Capture the trade
  # status at the same instant so the evidence is self-certifying: a verdict taken
  # while status=ACTIVE is the proof, one taken after close is not.
  for LABEL in "T+0s" "T+90s"; do
    [ "$LABEL" = "T+90s" ] && sleep 90
    ST=$(sqlite3 $R/strategy_data.db "SELECT status FROM trades WHERE trade_id='$TID';")
    BEFORE=$(curl -s "$B/api/v1/live/reconciliation" | jq -r '.data.checkedAt')
    echo "--- RECONCILIATION $LABEL (trade status at call time: $ST) ---"
    # force=true: skip the already-clean short-circuit so this is a REAL broker-vs-DB
    # comparison, not the cached pre-open verdict. Still read-only; places nothing.
    curl -s -X POST "$B/api/v1/live/reconciliation/resolve?force=true" -H "X-API-Key: $K" >/dev/null
    AFTER=$(curl -s "$B/api/v1/live/reconciliation" | jq -r '.data.checkedAt')
    curl -s "$B/api/v1/live/reconciliation" \
      | jq -c --arg st "$ST" '{tradeStatusAtCall:$st,status:.data.statusValue,shapeMismatches:.data.shapeMismatches,checkedAt:.data.checkedAt}'
    # BOTH conditions are required. Position ACTIVE alone is NOT evidence: on 2026-08-21
    # the trade was ACTIVE at call time while the endpoint replayed a verdict computed
    # 34 minutes earlier, and an earlier version of this script reported that as
    # captured. The verdict must have been computed DURING the open position.
    if [ "$ST" = "ACTIVE" ] && [ "$AFTER" != "$BEFORE" ] && [ "$AFTER" != "null" ]; then
      echo ">>> EVIDENCE CAPTURED: FRESH reconciliation ran against an OPEN single-leg position"
      echo ">>>   checkedAt advanced: $BEFORE -> $AFTER"
    else
      echo ">>> NOT evidence — status=$ST checkedAt: $BEFORE -> $AFTER"
      [ "$ST" != "ACTIVE" ] && echo ">>>   reason: position was already closed"
      [ "$AFTER" = "$BEFORE" ] && echo ">>>   reason: verdict did not re-run (cached)"
    fi
    sqlite3 -header $R/strategy_data.db "SELECT option_type,lots,entry_price,exit_price,exit_reason,status FROM trades WHERE trade_id='$TID';"
    sqlite3 -header $R/strategy_data.db "SELECT broker_symbol,order_side,filled_qty,avg_fill_price,status FROM live_orders WHERE trade_id='$TID';"
  done
fi

echo "-- revoking authorization --"
curl -s -X POST $B/api/v1/live/c6-single-leg-validation/revoke -H 'Content-Type: application/json' -H "X-API-Key: $K" \
 -d '{"operator":"yuvi"}' | jq -r .data.status
echo "== done =================================================="
