# C6 — supervised single-leg LIVE validation branch (TEMPORARY)

**Branch:** `c6-single-leg-live-validation`
**Base:** `origin/main` @ `a453ba3` (`a453ba308e827e30cedcf3f9bedeed49915d6e11`)
**Purpose:** collect the ONE remaining piece of evidence in
`docs/BLOCKER_SINGLE_LEG_LIVE_RECONCILIATION.md`:

> [ ] A supervised LIVE session with `openingTradeMode = CE_ONLY` on one side.

**This branch is not a fix and not a certification.** `SINGLE_LEG_LIVE_BLOCKED`
still exists, still fails closed, and still returns the same error code, blockers
and message. It is NEVER merged to `main`. The permanent blocker-removal decision
is a separate future PR.

---

## Two states

| State | `C6_SINGLE_LEG_LIVE` | LIVE CE_ONLY / PE_ONLY |
|---|---|---|
| `main`, or this branch with no authorization | `BLOCKED` | rejected — `SINGLE_LEG_LIVE_BLOCKED` |
| this branch **with** a live authorization | `SUPERVISED_VALIDATION` | permitted **only** inside the supervised window |

Deploying the branch is **not** authorization. A plain deploy lands in `BLOCKED`,
byte-for-byte the `main` behavior.

## The supervised window

An authorized CE_ONLY / PE_ONLY LIVE entry is permitted **only** when ALL hold:

```
shape   = CE_ONLY or PE_ONLY      (side LONG or SHORT — both permitted)
lots    = 1                        (from resolve_lots — the SAME value that sizes the order)
strikes = 1                        (no other strategy position open, any strike, any shape)
open    = 0                        (one live position at a time)
```

Anything else — 2 lots, 2 strikes, a second simultaneous position, an unknown shape,
unreadable lots, unreadable runner state, any exception — is a rejection. Fail closed.

**STRADDLE / `BOTH` never enters this gate at all.** No lot, strike, concurrency or
authorization constraint applies to it; it takes the unchanged production path.

## Authorization

Process memory only. Not the DB, not a config file, not an env var, not a UI switch,
not reachable from any trading configuration. `pm2 restart` / redeploy / crash →
back to `BLOCKED`. **Self-expires after 60 minutes** (re-POST the same phrase to extend).

```bash
# state (read-only)
curl -s localhost:8000/api/v1/live/c6-single-leg-validation | jq

# authorize
curl -s -X POST localhost:8000/api/v1/live/c6-single-leg-validation/authorize \
  -H 'Content-Type: application/json' \
  -d '{"phrase":"AUTHORIZE C6 SUPERVISED SINGLE LEG LIVE VALIDATION",
       "operator":"yuvi","reason":"C6 CE_ONLY supervised validation 1 lot"}' | jq

# revoke (immediate)
curl -s -X POST localhost:8000/api/v1/live/c6-single-leg-validation/revoke \
  -H 'Content-Type: application/json' -d '{"operator":"yuvi"}' | jq
```

## Visibility

`GET /api/v1/live/readiness` (existing read-only surface) now carries:

```json
"c6SingleLegLive": "BLOCKED",
"c6SingleLegValidation": { "status": "...", "operator": ..., "expiresAt": ...,
                           "constraints": {...}, "gitSha": "..." }
```

Nobody has to read source to know the state.

## Logs

```
C6_SINGLE_LEG_VALIDATION_AUTHORIZED | status=SUPERVISED_VALIDATION | operator=… | ttlSec=3600 | gitSha=…
C6_SINGLE_LEG_VALIDATION      | mode=LIVE | shape=CE_ONLY | side=SHORT | strike=S3 | lots=1 | gitSha=…
C6_SINGLE_LEG_VALIDATION_EXIT | shape=CE_ONLY | side=SHORT | strike=S3 | tradeId=… | reason=… | gitSha=…
SR_ENTRY_BLOCKED | reason=SINGLE_LEG_LIVE_NOT_CERTIFIED | … | c6Status=BLOCKED | validationBlockers=[…]
```

## What is NOT weakened

The gate decides only whether `_live_entry` is CALLED. Everything under it is
untouched and byte-identical to `origin/main` (AST-verified): `_live_entry`,
`_live_two_leg`, `_build_live_legs`, `_live_exit`, `_readiness_ok`,
`_exit_readiness_ok`. So readiness, kill switch, execution arm, broker capability,
broker session, static IP, risk limits, per-side reconciliation verdict, per-strike
mutex, duplicate/shape/correlation guards and Emergency Stop all still apply in full.
The gate module imports exactly one app symbol — `resolve_lots`.

**Exits are never gated.** `execute_exit` gains a log line and nothing else.

## Evidence surfaces (existing — nothing new was built)

```
GET /api/v1/live/readiness              application + readiness state
GET /api/v1/live/reconciliation…        reconciliation verdict (Chain B, shape-aware)
GET /api/v1/strategy/status             engine truth
Zerodha order/position book             broker state
```

Detect only. No automatic corrective action anywhere.

---

## Deployment (operator, after review)

```bash
cd ~/TradeKit
git fetch origin
git checkout c6-single-leg-live-validation
git pull origin c6-single-leg-live-validation
cd trading-ui && npm run build
pm2 restart all
curl -s localhost:8000/api/v1/live/readiness | jq .data.c6SingleLegLive   # -> "BLOCKED"
```

Then authorize (above) and confirm `"SUPERVISED_VALIDATION"` before the first entry.

## Pre-test checklist

```
No existing live positions
Kill switch      = DISENGAGED
Broker session   = healthy
Readiness        = PASS
Reconciliation   = CLEAN
Validation mode  = SUPERVISED_VALIDATION
```

**Test 1** — CE_ONLY, 1 lot, 1 strike. Observe: entry → broker CE only →
reconciliation CLEAN → monitoring → exit → broker flat → final reconciliation CLEAN.

**Test 2** — repeat separately for PE_ONLY, 1 lot, 1 strike.
Do NOT run both in the first validation session.

## Hard stop — abort immediately, do not "see what happens"

```
unexpected opposite leg          reconciliation != CLEAN        UNKNOWN reconciliation
wrong quantity                   EXIT_SHAPE_UNKNOWN             EXIT_QTY_FALLBACK_RECOMPUTE
LIVE_EXIT_BOOK_LEG_UNMATCHED     wrong option_type              wrong-side attribution
application flat while broker still open        unexpected extra position
```

Abort = `POST …/revoke` (instant BLOCKED), then flatten via Square Off All, then roll back.

## Rollback

```bash
cd ~/TradeKit
git checkout main
git pull origin main
cd trading-ui && npm run build
pm2 restart all
curl -s localhost:8000/api/v1/live/readiness | jq .data.c6SingleLegLive   # -> "BLOCKED"
```

The branch must not be left deployed after testing, and must not be merged.
