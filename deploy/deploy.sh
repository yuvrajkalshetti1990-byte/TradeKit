#!/usr/bin/env bash
#
# deploy.sh — the official TradeKit backend deployment, with a hard readiness gate.
#
# Run ON the production server (72.60.202.180), from anywhere:
#     bash /root/TradeKit/deploy/deploy.sh
#
# Pipeline:
#   0. refuse to restart during NSE hours   --force-market-hours to override
#   1. (optional) git pull                  --no-pull to skip
#   2. restart the backend                  pm2 restart trading-backend
#   3. wait until the backend is HEALTHY (polls GET / until HTTP 200)
#   4. run scripts/pre_live_readiness.py — READ-ONLY certification
#   5. capture the full report to deployment_logs/pre_live_readiness_<ts>.log
#   6. exit non-zero if the readiness script fails
#
# The readiness script is a DEPLOYMENT CERTIFICATION tool. It is deliberately NOT
# wired into main.py, uvicorn startup, or the pm2 process itself: the trading
# engine must never depend on it, and it must not re-run on every pm2 restart or
# before every trade. It runs here, once per deployment, and nowhere else.
#
# A non-zero exit means: the backend is running, but this deployment is NOT
# certified for supervised LIVE validation. It does not roll the backend back —
# rolling back a live trading process is an operator decision, never automatic.

set -Eeuo pipefail

# ── Resolve repo root from this script's location (no hardcoded paths) ────────
_HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "${_HERE}/.." && pwd)"

# ── Tunables (env-overridable) ───────────────────────────────────────────────
PM2_BACKEND_NAME="${PM2_BACKEND_NAME:-trading-backend}"
BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
HEALTH_PATH="${HEALTH_PATH:-/}"
HEALTH_TIMEOUT_SEC="${HEALTH_TIMEOUT_SEC:-90}"
HEALTH_INTERVAL_SEC="${HEALTH_INTERVAL_SEC:-2}"
LOG_DIR="${LOG_DIR:-${REPO_ROOT}/deployment_logs}"
DO_PULL=1

FORCE_MARKET_HOURS=0

for arg in "$@"; do
  case "$arg" in
    --no-pull) DO_PULL=0 ;;
    --force-market-hours) FORCE_MARKET_HOURS=1 ;;
    -h|--help) sed -n '2,25p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *) echo "deploy.sh: unknown argument '$arg'" >&2; exit 2 ;;
  esac
done

TS="$(date +%Y%m%d_%H%M%S)"
REPORT="${LOG_DIR}/pre_live_readiness_${TS}.log"

log()  { printf '[deploy %s] %s\n' "$(date +%H:%M:%S)" "$*"; }
fail() { printf '[deploy %s] FAIL: %s\n' "$(date +%H:%M:%S)" "$*" >&2; exit 1; }

trap 'fail "aborted at line ${LINENO}"' ERR

mkdir -p "${LOG_DIR}"
cd "${REPO_ROOT}"

# ── Pick the interpreter the backend itself runs under ───────────────────────
if   [[ -x "${REPO_ROOT}/.venv/bin/python3" ]];              then PY="${REPO_ROOT}/.venv/bin/python3"
elif [[ -x "${REPO_ROOT}/pythonbackend/venv/bin/python3" ]]; then PY="${REPO_ROOT}/pythonbackend/venv/bin/python3"
else PY="$(command -v python3)"; fi
[[ -n "${PY}" ]] || fail "no python3 interpreter found"

log "repo      ${REPO_ROOT}"
log "python    ${PY}"
log "report    ${REPORT}"

# ── 0. Market-hours guard ────────────────────────────────────────────────────
# Step 2 restarts a process that may be trading. A mid-session restart drops the
# tick + candle loops and forces rehydration; this repo has already paid for that
# once (RCA 2026-07-16: stop/auto-restart churn → orphaned trades + a naked leg).
# So the pipeline refuses to restart during the NSE session by default.
IST_HHMM="$(TZ=Asia/Kolkata date +%H%M)"
IST_DOW="$(TZ=Asia/Kolkata date +%u)"     # 1=Mon .. 7=Sun
if [[ "${IST_DOW}" -le 5 && "${IST_HHMM}" > "0914" && "${IST_HHMM}" < "1531" ]]; then
  if [[ "${FORCE_MARKET_HOURS}" -ne 1 ]]; then
    log "step 0/6  MARKET HOURS ($(TZ=Asia/Kolkata date +%H:%M) IST) — restart REFUSED"
    cat >&2 <<EOF

  The NSE session is open (09:15-15:30 IST, Mon-Fri). Restarting the backend now
  would drop the tick and candle loops mid-session and force rehydration.

  Deploy after 15:30 IST, or — only with a deliberate operator decision, having
  confirmed there are no open positions and no working orders:

      bash deploy/deploy.sh --force-market-hours

  To certify the CURRENTLY RUNNING backend without restarting anything, run the
  read-only gate directly (safe at any time):

      cd ${REPO_ROOT}/pythonbackend && ${PY} scripts/pre_live_readiness.py

EOF
    fail "refusing to restart during market hours (override: --force-market-hours)"
  fi
  log "step 0/6  MARKET HOURS — restart FORCED by operator (--force-market-hours)"
else
  log "step 0/6  outside market hours ($(TZ=Asia/Kolkata date +%H:%M) IST) — safe to restart"
fi

# ── 1. Pull ──────────────────────────────────────────────────────────────────
if [[ "${DO_PULL}" -eq 1 ]]; then
  log "step 1/6  git pull"
  git pull --ff-only
else
  log "step 1/6  git pull SKIPPED (--no-pull)"
fi
log "commit    $(git rev-parse --short HEAD)"

# ── 2. Restart backend ───────────────────────────────────────────────────────
log "step 2/6  pm2 restart ${PM2_BACKEND_NAME}"
pm2 restart "${PM2_BACKEND_NAME}" --update-env >/dev/null
log "          restarted"

# ── 3. Wait for health ───────────────────────────────────────────────────────
log "step 3/6  waiting for health at ${BASE_URL}${HEALTH_PATH} (timeout ${HEALTH_TIMEOUT_SEC}s)"
deadline=$(( SECONDS + HEALTH_TIMEOUT_SEC ))
healthy=0
while (( SECONDS < deadline )); do
  code="$(curl -s -o /dev/null -m 5 -w '%{http_code}' "${BASE_URL}${HEALTH_PATH}" || true)"
  if [[ "${code}" == "200" ]]; then healthy=1; break; fi
  sleep "${HEALTH_INTERVAL_SEC}"
done
if [[ "${healthy}" -ne 1 ]]; then
  log "          backend did NOT become healthy — recent logs:"
  pm2 logs "${PM2_BACKEND_NAME}" --lines 40 --nostream --err 2>&1 | tail -40 >&2 || true
  fail "backend unhealthy after ${HEALTH_TIMEOUT_SEC}s (last HTTP code: ${code:-none})"
fi
log "          healthy (HTTP 200)"

# ── 4+5. Readiness certification, captured to the timestamped report ─────────
# Never let a readiness failure trip the ERR trap before the report is written.
log "step 4/6  running scripts/pre_live_readiness.py"
set +e
(
  echo "==============================================================="
  echo " TradeKit deployment readiness report"
  echo " timestamp : $(date -Is)"
  echo " host      : $(hostname)"
  echo " commit    : $(git -C "${REPO_ROOT}" rev-parse --short HEAD)"
  echo " python    : ${PY}"
  echo "==============================================================="
  echo
  cd "${REPO_ROOT}/pythonbackend" && "${PY}" scripts/pre_live_readiness.py --base-url "${BASE_URL}"
  echo
  echo "--- CI summary ---"
  cd "${REPO_ROOT}/pythonbackend" && "${PY}" scripts/pre_live_readiness.py --base-url "${BASE_URL}" --ci
) > "${REPORT}" 2>&1
readiness_rc=$?
set -e

log "step 5/6  report stored -> ${REPORT}"
grep -E '^(PRE_LIVE_READINESS|RUNTIME|SCHEMA|MIGRATION|RECONCILIATION|BROKER|OVERALL|REASON)=' \
  "${REPORT}" | sed 's/^/          /' || true

# ── 6. Gate ──────────────────────────────────────────────────────────────────
if [[ "${readiness_rc}" -ne 0 ]]; then
  log "step 6/6  readiness FAILED (exit ${readiness_rc}) — full report follows"
  sed 's/^/          /' "${REPORT}" >&2
  fail "DEPLOYMENT NOT CERTIFIED. Backend is running but NOT cleared for supervised LIVE validation. See ${REPORT}"
fi

log "step 6/6  readiness PASS"
log "DEPLOYMENT CERTIFIED — Overall PASS. Report: ${REPORT}"
