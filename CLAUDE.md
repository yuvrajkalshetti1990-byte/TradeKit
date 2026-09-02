# CLAUDE.md

Guidance for Claude Code (claude.ai/code) when working in this repository.

> Owner: Yuvi (Yuvraj Kalshetti) — yuvrajkalshetti1990@gmail.com
> Style: Direct, no-fluff. Call out weak assumptions. Numbers only.
> Last updated: 2026-07-10 (LIVE-25: MarketOpenEntryService owns the market-open entry workflow)

---

## Tooling — ForgeOS MCP (token-gated)

ForgeOS tools are **not free** — each MCP call costs ~200–800 tokens of round-trip overhead. Call them only when the query would otherwise require reading ≥ 1 file or running ≥ 1 grep. Never call them for trivial single-file edits already in context.

| When to call | Tool | Instead of |
|---|---|---|
| "Who calls X?" / "What does X call?" | `forgeos_call_graph` | `grep -rn X pythonbackend/` (~2,400 tokens of noise) |
| "What breaks if I change X?" | `forgeos_impact_analysis` | reading 3–5 files manually |
| "Every path that reaches a live-order sink" | `forgeos_paths_to` | manual tracing across files |
| Resolve a symbol name to an id first | `forgeos_symbol` | grepping for definition |
| Before planning a Class B or C task | `forgeos_advisory_context <file>` | reading the full file (5 k+ lines) |
| Session start on Class C tasks only | `forgeos_status` | none — free health check |
| Graph or setup issue | `forgeos_doctor` | none — diagnostic only |
| Runtime file owner / entry point | `forgeos_runtime_owner` | find + grep on routers |

**Do NOT call ForgeOS when:**
- Task is Class A (small UI/text/display change) — the MCP overhead exceeds the benefit.
- The target file is already in your active context window.
- You are about to call both a ForgeOS tool AND a grep on the same symbol — pick one.

**Mentor mode** — when the user says "mentor" or asks to review a plan: call `forgeos_advisory_context` for the relevant file first, then give mentor-style analysis covering Understanding, Assumptions, Challenges, Gaps, Alternatives, and a Proposed plan — all grounded in that context.

---

## Agent Routing Rule

For any non-trivial project task, classify before work starts:

- **Class A: small safe UI/text/display/read-only change**
  - Route: Code -> Test only.

- **Class B: limited-risk backend/frontend change**
  - Route: Planner Lite -> Code -> Test.

- **Class C: strategy, signal, MTM, DB, broker, execution, LIVE, market-data ownership, adapter runtime, or trade lifecycle**
  - Route: Planner -> approval gate -> Code -> Test -> Audit/Live.
  - Stop before code until user approval.

- **Live-validation-only: read-only runtime/market checks**
  - Route: Audit-only read-only.
  - No code changes, no broker orders, no execution mode changes.

Mandatory Step 0 before broad file reads or agent delegation:

1. Run graph freshness check.
2. Run `python3 -m blast_context.cli scan-project` if relevant files changed.
3. Run `python3 -m blast_context.cli radius <target_file>` and `python3 -m blast_context.cli context <target_file>` for target files.
4. If the target file is unknown, perform a focused owner lookup using task-specific terms, then run radius/context on the likely owner file. Ask one clarification only if multiple unclear owners remain.
5. Read only returned files/functions first.
6. Use broad Grep/Glob only if graph context is empty or insufficient, and briefly explain why.

Do not bypass this routing unless the user explicitly says: no agents, direct answer only, audit only, no code, or skip workflow.

Slash commands remain preferred for explicit control:

- `/paper-lite <task>`
- `/paper-workflow <task>`

Plain/free-form prompts must still auto-route using the same logic when repo instructions are loaded.

---

## Mission

This is a production trading platform, not a collection of isolated components — never treat it as isolated code cleanup. Your job is to protect this chain, in this order of importance:

`valid market data → valid strategy state → valid trade decision → valid entry/exit record → valid P&L → safe user-facing UI`

Truth of live data and P&L correctness outweighs UI cosmetics. Do not broaden scope or modify working logic unless explicitly requested. Do not refactor unless required for the requested fix; explain necessity before changing.

---

## 1. Priority Ladder & Stop-Work Rule

Fixed priority (highest first):

1. Live option feed into the main table **(P0)**
2. Valid strategy state
3. Valid entry/exit creation into the P&L table
4. QTP/manual PAPER validation
5. MTM / account-level P&L controls and display correctness
6. Chart / settings / UI polish
7. Broker auth / LIVE execution roadmap

**Rule:** if a higher-priority layer is broken, STOP all lower-priority work and fix the higher layer first. If asked to work on a lower layer while a higher one is broken, call it out and hold.

Examples:

- Main table live feed broken → do not touch QTP, chart, settings, MTM, broker auth, or UI polish. Fix the live-feed ownership chain first.
- P&L ownership broken → do not touch chart polish.
- QTP/manual ownership not proven → do not start LIVE execution work.
- Say: "HOLD chart/settings work. Main table live feed is broken."

MTM (layer 5) must not be built on unreliable trade/P&L state — layers 1–4 must be valid first.

---

## 2. Ownership-Chain Audit Methodology

Always audit along **source → transformation → consumer**.

For trading-data issues, trace the full chain:

`Config → Runtime state → Subscription → Fyers REST/WS source → Cache → Transform → API → UI → Safety/P&L`

Per-layer checks:

- **Config**: selected index, expiry, strikes, lots, mode, calcMode, enabled scopes, trading windows.
- **Runtime state**: `StrikeState.strike_price`, CE/PE symbols, CE/PE/LTP values, `lSig`, `lSigLong`, `banked`, `pnlPoints`, `forcedEntryUsed`, indicator readiness.
- **Subscription**: exact Fyers CE/PE symbols subscribed, symbol count, rejected symbols, `invalid_symbols` errors, `WS_STARTED` logs.
- **Fyers source**: REST quote result, WS raw payload, symbol master (if validity in question), last traded time, volume, LTP.
- **Cache**: `_ltp_cache`, `_ltt_cache`, `_vol_cache`; raw WS symbol key == cache key == `_tick_update()` lookup key.
- **Transform**: `_tick_update()` writes `strike.ce_close / pe_close / close`; candle processing writes `day_open`, OHLC, indicators.
- **API**: `/api/v1/strategy/table-snapshot` and `/api/v1/strategy/status` values match backend runtime truth.
- **UI**: frontend reads correct API fields; no hardcoded/fallback zero rows hiding backend failures; no frontend-calculated strategy indicators; no frontend price used for strategy entries.
- **Safety/P&L**: no entries from zero/missing live data; no invalid-symbol entries; QTP/manual trades do not mix into auto P&L table; P&L row matches backend truth; DB trade truth and runtime/API/UI state agree.

---

## 3. Runtime Path Separation

Do not assume one runtime path proves another. Separate, and validate each relevant path:

- Live tick path
- Bootstrap/backfill path
- Restart/rehydration path
- Same-session exit/update path
- Startup/session-open path (especially 09:15–09:35)

Path-specific failure examples:

- A P&L bug masked after restart: DB trades rehydrate banked P&L correctly while same-session exit fails to update `StrikeState.banked`.
- A symbol passes config validation but fails REST/WS because Fyers weekly vs monthly format differs.
- A chart/API value is correct while runtime strategy state is stale (or vice versa).

---

## 4. Evidence & Source Freshness

Separate old findings from current proof. Do not act on stale screenshots, stale DB rows, or old logs without same-minute source comparison.

When evidence conflicts, reconcile across: DB trades vs DB `strike_state` vs live `/status` API vs `/table-snapshot` API vs actual UI row. Do not guess — identify which source is authoritative for the current question.

---

## 5. Fyers Symbol / Expiry Rules

A valid expiry date does NOT guarantee a valid compact weekly Fyers symbol. Symbol generation must distinguish weekly vs monthly:

- **Monthly**: `{YY}{MON}` → e.g. `NSE:NIFTY26MAY23450CE`
- **Weekly-only**: compact `{YY}{M}{DD}` → e.g. `NSE:NIFTY2660223450CE`

For zero option rows or Fyers `-300 Invalid symbol`: (1) check the generated symbol, (2) validate against Fyers symbol master or REST quote, (3) only then debug WS/cache/UI. Do not blame WebSocket or frontend before proving symbol validity.

---

## 6. Strike Initialization Rule

`StrikeState.strike_price` must be seeded from config after `reset_state()`. Do not rely on backfill success to set it.

Ownership: `config.strikes[label].price` → `StrikeState.strike_price` → `build_fyers_symbol()` → WS subscription → tick cache → main table.

Failure pattern to avoid: `strike_price = 0` → `_start_ws()` skips the strike → no CE/PE subscription → no tick cache → main table shows 0.

---

## 7. Main Table Live Feed (P0)

The main table must show backend-owned live option values: configured strike, CE LTP, PE LTP, combined LTP, open/day-open when available, indicator values when ready.

If CE/PE/LTP is zero or missing, this is a P0 break — fix the live-feed ownership chain first (see §1 stop-work rule, §2 audit chain, §6 strike init).

---

## 8. P&L Ownership Rules

DB trade truth and runtime/API/UI P&L can diverge — validate all layers.

Chain: `entry/exit decision → trade record → DB trades.realized_pnl → StrikeState.banked / pnlPoints → /status API → P&L table UI`.

**Same-session exit** (trade closes in a running session): DB trade closes; `realized_pnl` correct; `StrikeState.banked` updates immediately; `pnlPoints` reflects banked when flat; UI row updates without restart.

**Restart/rehydration**: same-day closed strategy trades reseed per-strike banked points; do not double-count; do not include QTP/manual PAPER trades in auto strategy P&L.

A bug can be masked by restart/rehydration — always validate BOTH immediate post-exit state AND after-restart rehydrated state.

---

## 9. Pine-to-Python Parity Rules

Pine Script behavior is authoritative (see Architecture Law #3 and Parity Certification Gates). Do not invent Pine behavior.

If Pine has an input with no consumer: keep the UI control visible, do not implement fake behavior, mark it held/future unless the user approves a SYSTEM_ENHANCEMENT spec. Example: "Show Mom. Labels" is a Pine input with no proven label consumer — do not invent momentum labels without exact approved rules.

Label open parity items explicitly. Example (OPEN): auto volume source mismatch — Pine uses chart built-in volume, Python uses synthetic CE+PE straddle volume; needs TradingView/export evidence.

---

## 10. UI / Product Honesty Rules

Do not remove existing UI elements unless explicitly asked. Do not silently fake behavior.

If a control is not backend-owned yet: keep it visible, disable if unsafe, add a tooltip, mark future-ready, explain the expected ownership path.

- QTP/manual trades are PAPER-only (see §11).
- "Add Account / Remove" must not imply real broker auth until implemented.
- AI Assistant must be marked preview if it uses mock/random content.
- "PAPER / Live Data" must be used honestly — never imply true LIVE broker execution (see §13).

---

## 11. QTP / Manual Trade Rules

QTP/manual trading is PAPER-only until broker fill ownership exists. Manual trades stay isolated from auto strategy trades:

- No DB writes to the auto strategy trades table unless explicitly approved.
- No broker orders.
- No mutation of auto strategy state: `lSig`, `lSigLong`, `cnt_long`, `cnt_short`, `forcedEntryUsed`, `banked`, `pnlPoints`, strategy trade state.
- Manual trades shown only in the Manual PAPER Trades section.
- Preserve existing QTP popup UI unless user explicitly approves a UI redesign.

**Adopted LIVE manual trades (operator-approved 2026-09-02):**

> Manual/QTP trading remains PAPER-only when originated in TradeKit. A LIVE manual trade may exist in TradeKit only as an adopted record of a real broker round-trip already executed by the operator outside TradeKit. TradeKit does not place manual broker orders through this reconciliation path.

Enforced by construction, not convention: `save_manual_trade()` and `upsert_single_leg_trade()` hardcode `execution_mode='PAPER'` and are unchanged. The ONLY writer that may set `'LIVE'` is `db/manual_models.py::record_adopted_live_round_trip()`, reachable solely from `operator_adopt_manual_round_trip()` — which re-verifies every order id against fresh broker truth and refuses any group that does not net EXACTLY flat (`NOT_FLAT`). A naked leg nets non-zero, so it can never be recorded away; it stays BLOCKED for a human. Adopted rows carry `source='OPERATOR_ADOPTED_MANUAL'`, and their `live_orders` rows carry `reconciliation_status='OPERATOR_ADOPTED_MANUAL_STANDALONE'` so strategy-order attribution skips them.

CE/PE manual trades:

- QTP shows live configured strikes from table-snapshot — never hardcoded strikes.
- User selects CE or PE leg; CE trade uses CE LTP, PE trade uses PE LTP. Never use synthetic straddle LTP for a CE/PE leg trade.
- Row-level Trade uses the selected/current index — never hardcoded NIFTY.

---

## 12. MTM / Account-Level P&L Rules

MTM is layer 5 — see §1; it must not be built on unreliable trade/P&L state.

MTM/account views must reconcile: active-trade floating P&L + closed-trade realized P&L + manual-PAPER separation + strategy P&L table truth. Do not mix manual/QTP trades into auto strategy P&L unless explicitly designed.

For scope semantics (ACCOUNT / STRATEGY / MANUAL), see **MTM scope semantics** under Constants & Candle Facts.

---

## 13. Broker / LIVE Execution Rules

Current system is **PAPER / Live Data** — NOT true LIVE broker execution. Do not label anything as real LIVE execution until ALL of these exist: broker authentication, broker account model, `place_order()`, `get_order_status()`, `cancel_order()`, positions reconciliation, order book / trade book, CE/PE actual fill storage, partial-fill handling, restart reconciliation, fill-based P&L.

Broker-specific logic lives in broker adapters. The strategy runner must NOT call broker APIs directly. Future live execution must be broker-agnostic.

---

## 13.5 LIVE Execution Readiness Rule (LIVE-21 — DO NOT REVERT)

Two entry paths exist. Readiness requirements differ by path. Never unify them.

**Normal signal entry** (candle loop, `sell_cond=True` from `proc_signal`):
- Requires full candle/indicator pipeline: `day_open_confirmed=True`, `market_data_fresh`, static IP, broker session, kill switch, reconciliation, capability, risk limits.
- `day_open_ok` gate enforced — ensures the 09:18 candle confirmed the open before a signal-triggered LIVE order is sent.

**Forced/market-open entry** (`ignore_logic=True` — owned by `MarketOpenEntryService`, see §13.6):
- Does NOT require `day_open_confirmed`. The forced entry legitimately fires at market open, minutes before the 09:18 candle can confirm `day_open`. Requiring `day_open_ok` here means a feature designed for market-open entries can never work in LIVE mode — a direct contradiction.
- DOES require: `market_data_fresh`, static IP, broker session, kill switch, reconciliation, capability, risk limits, execution arm, operator authorization.
- DOES require (before ExecutionService): `ce_session_tick_valid AND pe_session_tick_valid` (both legs have a real today-session tick, not yesterday's WS snapshot), tick freshness gate (CE/PE not older than 60s).
- Entry price (LIVE-25, operator-approved 2026-07-10): live `ce_ltp + pe_ltp` at the execution moment — never candle data. (Supersedes the LIVE-21 `first_session_ltp` sum: with the bounded wait an entry can execute after the open, and a minutes-old first tick is not an honest fill basis. In LIVE the broker fill locks the real price via the poller regardless.)

**Implementation** (LIVE-22, 2026-07-09 — supersedes the LIVE-21 location): `is_forced_entry` flag threaded through `execute_entry → _live_entry → _live_two_leg → _readiness_ok` and forwarded to `collect_runtime_readiness_facts(runner, is_forced_entry)` — ALL context-aware fact selection lives in the collector (single fact authority in `live_readiness.py`), not in ExecutionService. For forced entries the collector returns: `day_open_ok=True` (LIVE-21 relaxation, moved here) and `market_data_fresh` derived from TICK receive ages (youngest tick across subscribed symbols ≤ TICK_TRADE_BLOCK_SEC=60s) instead of the bar-derived `last_data_received_at` — because at 09:15:30 the first 3-min bar (09:18) cannot exist, so the bar timestamp is structurally None (this exact gap blocked the 2026-07-09 production forced entry with UNKNOWN_marketDataFresh). No ticks ever → None (fail-closed); stale ticks → False (blocked). Normal entries: collector output byte-identical to pre-LIVE-22. EXIT path unchanged. PAPER path unchanged.

**Immutability invariant**: `day_open_confirmed` becoming True at 09:18 MUST NOT mutate any field of a trade that was already opened at 09:15. The day-open confirmation path writes only `day_open*` metadata and OHLC fields — never `strike.ep`, `strike.ll`, `trade.entry_price`, `trade.trigger`, SL, target, or `current_trade_id`. Verified: `_update_strike_data` and the anchor acquirers (`_acquire_candle_0915_open`, `_acquire_broker_option_open`, Tier1, Tier2 reconciliation) have no active-trade write paths.

**Forced entry is one-shot per strike per session**: `strike.forced_entry_used=True` is set immediately when the window fires (or expires). After that, `can_enter_short/long` falls through to the normal `sell_cond` check — the checkbox does NOT block subsequent normal signal entries. A 2nd or 3rd trade on the same strike after the forced entry exits works on normal signal logic regardless of `ignore_logic` checkbox state.

**Tests**: `pythonbackend/tests/test_live_forced_entry_readiness.py` — 12 tests (7 LIVE-21 gate-scoping + 5 LIVE-22 collector context-selection). Do not delete or skip.

---

## 13.6 MarketOpenEntryService (LIVE-25 — single owner of the market-open workflow)

The forced-entry workflow was extracted from `TickProcessor._tick_update` into
`app/strategy/market_open_entry_service.py`. One responsibility: execute the
configured market-open straddle once valid CE+PE session ticks exist, then hand
off to the existing entry path (`runner._execute_entry` → ExecutionService — the
single execution boundary, unchanged). Do NOT re-add market-open timing or
first-tick decision logic to TickProcessor.

- **Arming**: at `config.<side>.start_time`, parsed INCLUDING seconds. (The removed
  `_is_within_timed_entry_window` silently dropped seconds: a configured 09:15:40
  armed a 09:15:00–09:15:07 window — one of the two reasons the 2026-07-10 production
  forced entry never fired.)
- **Bounded wait**: `MARKET_OPEN_TICK_WAIT_SEC = 120`. The service waits from
  start_time for `ce/pe_session_tick_valid` and executes the moment both legs are
  valid; at the deadline it expires loudly (`forced_entry_used=True` + decision
  record). Supersedes the 7s window (`TIMED_ENTRY_WINDOW_SECONDS` removed): a slow
  feed at open no longer permanently skips the entry, and the bound still prevents
  late-session phantom entries.
- **Ownership split**: TickProcessor keeps tick ingestion, freshness gates
  (TICK_GATE), session-tick validity capture (shared with day-open — unchanged) and
  delegates to the service after those gates pass. The service owns timing, waiting,
  one-shot, permission (via frozen `can_enter_short/long` — consulted, never
  reimplemented), time-exit block, and the handoff.
- **Decision record**: every terminal outcome (ENTER / EXPIRED / BLOCKED_TIME_EXIT)
  emits ONE structured `MARKET_OPEN_ENTRY_DECISION` line with the full fact set.
  "Why didn't it enter" must always be answerable from this single line.
- **Unchanged**: normal signal entries, exits, replay, restart, day-open anchors,
  `forced_entry_used` one-shot semantics + persistence, all LIVE broker safety gates
  (§13.5), PAPER path. Replay cert verified byte-identical before/after extraction.
- **Tests**: `pythonbackend/tests/test_market_open_entry_service.py` (12 tests). Do
  not delete or skip.

---

## 14. Token Discipline

Do not re-audit already-proven areas. For every audit/task: reuse known proven facts, state what is already proven, investigate only the unresolved ownership layer, do not expand scope, do not recommend unrelated improvements. Use narrow owner-focused searches first; broaden only if the owner is unknown. Keep narrow output for narrow targets.

Example — Bad: re-audit full entry/exit logic when only P&L display is wrong. Good: compare DB trades vs DB strike_state vs /status API vs UI for the affected row only.

---

## 15. Output Templates

**Audits** — return: Current target / Known proven facts reused / Ownership chain checked / Exact failing layer / Evidence / Required fix or no fix / Files involved / Blast radius / Regression risk. No broad commentary. Never say PASS unless current evidence proves it.

**Implementation reports** — return: Files changed / Before → After / Ownership chain / Validation / What was not touched / Blast radius / Regression risk.

**Conflicting evidence** — return: Conflict / Source A / Source B / Current same-minute source of truth / Decision / Next action.

---

## 16. Do-Not-Touch / Frozen Boundaries

Three tiers — respect all:

**(a) FROZEN (Session 8 — do not modify without explicit user instruction):**

- Execution guard logic (`entry_engine.py`).
- DB persistence logic (`db/models.py`, `db/database.py`).
- `strategy_runner.py` rehydration block — *position* rehydration (lSig, banked, active_trades) is frozen. The P&L seeding block was intentionally restructured in Sessions 13–14 and is NOT frozen.

**(b) Do not modify unless the task explicitly requires it:** strategy entry logic, strategy exit logic, indicator formulas, candle construction, DB schema, broker adapters, LIVE execution logic, auto strategy P&L formula, Pine parity logic, QTP/manual trade path (when out of scope), chart logic (when out of scope).

**(c) High-risk — run BlastContext first** (see BlastContext Rules): `strategy_runner.py`, `entry_engine.py`, `indicator_model.py`, `incremental_engine.py`, `regime_engine.py`, `trade_state.py`.

If a fix requires touching any of the above, STOP and report: Required file / Why it must be touched / Risk / Minimal change plan.

---

## Project Overview

Production-grade options straddle trading engine for NSE (NIFTY / BANKNIFTY / SENSEX).

- **Backend**: FastAPI + Python 3.12, port 8000 (`pythonbackend/main.py`)
- **Frontend**: Next.js 16 (App Router), port 3000 (`trading-ui/`)
- **Broker**: Fyers (App ID: `U48GGX50FA-100`)
- **Architecture map**: Read `ARCHITECTURE.md` before any session — it has the full folder map, data flow diagram, and parity risk register.

---

## Commands

```bash
# Start everything (backend + frontend)
bash start-all.sh

# After any code change (recompiles .next)
bash start-all.sh --rebuild

# Backend only
cd pythonbackend && bash start.sh

# Python tests
cd pythonbackend && python -m pytest tests/

# TypeScript type-check
cd trading-ui && npx tsc --noEmit

# Frontend lint
cd trading-ui && npm run lint

# Parity diff — reference_pine.py vs incremental engine (internal consistency)
cd pythonbackend && python -m parity.parity_diff --csv path/to/straddle.csv

# TV parity diff — ACTUAL TradingView Pine export vs Python engine (authoritative)
cd pythonbackend && python -m parity.tv_parity_diff --tv path/to/tv_export.csv
# With CE+PE split (also compares synthetic OHLC — confirms data source alignment):
cd pythonbackend && python -m parity.tv_parity_diff --tv tv_export.csv --ce ce.csv --pe pe.csv
# Failures only:
cd pythonbackend && python -m parity.tv_parity_diff --tv tv_export.csv --failures-only

# Restart parity test (375-bar round-trip)
cd pythonbackend && python -m parity.test_restart_parity

# Repair corrupted 09:15 forced-entry prices (broker snapshot bug — run with engine stopped)
cd pythonbackend && python repair_entry_prices.py --dry-run   # preview only
cd pythonbackend && python repair_entry_prices.py             # apply

# Sync Fyers token to .env after daily login
bash pythonbackend/sync_fyers_token.sh

# P0 live market validation — run all three before 09:10 IST, one per terminal
cd pythonbackend && python scratch/monitor_snapshot.py   # polls /table-snapshot every 5 min
cd pythonbackend && python scratch/monitor_signals.py    # tails audit_logs every 60s
cd pythonbackend && python scratch/monitor_pnl.py        # tails trades every 30s
# Logs written to pythonbackend/scratch/logs/snapshot_YYYYMMDD.jsonl etc.
```

---

## Architecture Law (DO NOT VIOLATE)

1. **Frontend is VIEW ONLY; the strike table is single-sourced.** The frontend never computes strategy state. The strike table's sole data source is `GET /api/v1/strategy/table-snapshot`. (Other read-only panels poll their own endpoints — `/strategy/status`, `/manual-trades`, `/mtm/summary`, `/strategy/config`; see Key Files — but none compute strategy logic.)
2. **No dual pipelines.** One data path. Hard-remove the old path when replacing anything.
3. **Pine parity is authoritative.** Python must match Pine Script exactly. Pine never changes to fit Python. Baseline: `pythonbackend/docs/pinescript_row.pine` (1207 lines, read-only).
4. **No undocumented fallback logic.** No silent retries, no stale cache replay, no mock defaults. Existing documented fallback exceptions must not be expanded without approval. (The one documented, intentional exception — the unreachable `tick_high or tick_price` type-guard — is noted in Constants & Candle Facts.)
5. **Engine must be deterministic.** Replay-safe, restart-safe, order-consistent.
6. **ATM is always S3.** `is_atm = (label.value == "S3")` — never infer ATM from spot price rounding.
7. **Execution readiness is context-aware for forced entries.** Normal signal entries require the candle/indicator pipeline to be ready (`day_open_confirmed`). Forced/market-open entries (`ignore_logic=True`, owned by MarketOpenEntryService — LIVE-25, §13.6) require fresh session ticks and all LIVE broker safety gates, but do NOT require `day_open_confirmed` — they legitimately fire before the 09:18 candle. Do not add `day_open_confirmed` as a prerequisite for forced entries. Do not remove the `day_open_ok` gate for normal entries. Implemented (LIVE-22): `collect_runtime_readiness_facts(is_forced_entry=True)` performs ALL context-aware fact selection (day_open_ok relaxation + tick-authority market_data_fresh); `execution_service._readiness_ok` only forwards the flag and evaluates. Every broker-safety gate applies to both paths. Broker safety gates (kill switch, reconciliation, capability, risk, static IP, broker session, market-data freshness) always apply. See §13.5 for the complete rule.

---

## Fyers Auth

Token: `pythonbackend/data/fyers-token.json` | Credentials: `pythonbackend/.env`

**Tokens expire daily at 6:00 AM IST.** Daily workflow:
1. Open dashboard → click **Login with Fyers** (panel appears automatically when expired)
2. Complete OAuth in the new tab
3. Token saved → engine auto-starts

Manual sync: `bash pythonbackend/sync_fyers_token.sh` — copies `fyers-token.json` → `.env` `FIA_TOKEN`.

Auth endpoints:
- `GET  /auth/fyers/auth-url`     — returns OAuth URL as JSON
- `POST /auth/fyers/set-token`    — accepts `{"access_token": "..."}`, validates, saves
- `GET  /auth/fyers/token-status` — `{"valid": bool, "has_token": bool}`
- `GET  /auth/status`             — multi-broker connection source of truth (`connected`, `broker`)

---

## Live Data Health

The engine runs two concurrent loops after warmup:

**Candle loop** (`_run_loop`) — aligned to the 3-min grid (e.g. wakes at 09:18:03, 09:21:03…). Fetches CE+PE history candles from Fyers, builds the synthetic straddle, runs the incremental indicator engine. **Sole authority for**: RSI, ROC, EMA, VWMA, VWAP, ADX, +DI, -DI, CHOP, Regime, T.MODE, T.TYPE, LEAD, Smart Exit, signal generation.

**Tick loop** (`_tick_loop` / `_tick_update`) — 1-second interval, started by `_startup_routine()` after `is_ready_for_market=True`. Fetches CE+PE live quotes via `fetch_quotes(symbols, use_cache=False)` (cache bypassed so each 1s tick gets a real price). **Sole authority for**: Fixed SL, Fixed TGT, Trailing SL activation/distance, Smart SL Disable threshold, Time Exit, and delegating market-open forced entries to `MarketOpenEntryService` (LIVE-25, §13.6). Updates `strike.close / ce_close / pe_close` immediately. Does NOT call `update_indicators_incremental()` or `seed_recursive_state()`.

**Candle vs tick authority boundary** — do not blur this:
- Indicators → candle only
- Execution controls → tick only
- Signal generation / regime → candle only

**Fyers history requests are serialized** via `_history_semaphore = asyncio.Semaphore(1)` in `fyers_model.py`. Each request holds the semaphore for `api_time + 0.3s`. Do not add parallelism here — 429 rate-limit errors are the known failure mode, and the semaphore prevents them. On 429: retries up to 3× with 1s wait (`FYERS_429_RETRY` log), then logs `FYERS_429_EXHAUSTED` and returns `[]` for that strike.

**Quotes API** (`fetch_quotes`) has no semaphore — it is a different Fyers endpoint with higher rate limits. The tick loop calls it with `use_cache=False` at 1Hz, which is safe.

**Debug strip** (bottom of the indicator footer in the UI):
```
BAR#42   FRESH: 87s   LAST BAR: 14:15:00   SNAP: 14:17:33   RENDER: 14:17:34
```

| Field | Healthy |
|-------|---------|
| `FRESH` | < 360s (≤ 1 bar behind); yellow >120s, red >300s |
| `BAR#` | increments every ~3 min |
| `LAST BAR` | advances in 3-min steps |

`FRESH` is computed as `now - last_data_received_at` (wall-clock time the bar was received), NOT from `current_time` (bar open timestamp). Using `current_time` would make freshness always read ~tf_min × 60s even when data is current.

Stale UI protection in `StrikePricesTable.tsx`:
- `fresh > 120s` → yellow "STALE ENGINE DATA" banner
- `fresh > 300s` → red "DEGRADED" banner + 40% opacity dim on the table

See `LIVE_DATA_HEALTH.md` for the full sequence diagram and bottleneck analysis.

---

## Parity Certification Gates

Before touching any parity-sensitive file (see §6 of `ARCHITECTURE.md` for the full list):

1. **Replay cert** — run all 4 golden scenarios in `pythonbackend/data/golden_scenarios/`. SHA-256 hashes must be identical to those in `FINAL_PARITY_REPORT.md`.
2. **Restart parity** — `python -m parity.test_restart_parity` must pass on 375 bars.
3. **External ground-truth** — `python -m parity.tv_parity_diff --tv <tv_export.csv>` must show zero FAILs for all indicator fields.

**Two parity tools — use the right one:**

| Tool | Ground truth | Use when |
|------|-------------|----------|
| `parity.parity_diff` | `reference_pine.py` (our own Python math) | Regression testing — catches engine drift against our reference |
| `parity.tv_parity_diff` | Actual TradingView Pine export | Authoritative check — catches bugs where both reference AND engine are wrong vs real Pine |

If `parity_diff` passes but `tv_parity_diff` fails, **both `reference_pine.py` and the engine are wrong**. Fix `reference_pine.py` first (it is the authority), then fix the engine.

**TV CSV format**: TradingView "Export chart data" with the Pine script active. Expected columns: `time, open, high, low, close, volume` + any of `RSI, ROC, DI+, DI-, ADX, CHOP, ATR, EMA, VWAP, VWMA, T.MODE, T.TYPE, REGIME, IND.REG, LEAD`. Unknown columns are silently ignored.

The engine is currently in **Shadow Validation** (started 2026-05-11). Core logic is frozen. Execution Safety Validation Passed (Session 8). See `LOCKDOWN_POLICY.md` and `STABILITY_GOVERNANCE.md`.

---

## Key Files

```
tradingUi-main 2/
├── start-all.sh                            ← start backend + frontend
├── ARCHITECTURE.md                         ← full folder map + data flow + risk register
├── LIVE_DATA_HEALTH.md                     ← sequence diagram, timing, stale-state register
├── pythonbackend/
│   ├── main.py                             ← FastAPI entry (mounts routers, init_db)
│   ├── app/
│   │   ├── config.py                       ← CORS_ORIGINS, DATA_DIR, broker keys
│   │   ├── routes/
│   │   │   ├── strategy_routes.py          ← /api/v1/strategy/* — engine control + snapshot
│   │   │   ├── auth_routes.py              ← /auth/fyers/* + /auth/status
│   │   │   └── api_routes.py               ← /api/v1/market/*
│   │   ├── models/
│   │   │   ├── fyers_model.py              ← Fyers token + REST client; history requests serialized via _history_semaphore (Semaphore(1)); fetch_quotes(symbols, use_cache=False) used by tick loop
│   │   │   ├── indicator_model.py          ← calc_rsi, calc_roc, calc_dmi_adx, calc_chop
│   │   │   └── price_calculator.py         ← price helpers
│   │   └── strategy/
│   │       ├── strategy_runner.py          ← candle loop (_run_loop) + tick loop (_tick_loop / _tick_update)
│   │       ├── incremental_engine.py       ← prev_state → next_state (recursive indicators)
│   │       ├── indicators.py               ← RMA/EMA/RSI/ROC/VWAP/VWMA/DMI/ADX/CHOP/ST
│   │       ├── types.py                    ← IndicatorSnapshot, RecursiveState, enums (1:1 Pine)
│   │       ├── constants.py                ← INDICATOR_LENGTH=14, EMA_LENGTH=20, etc.
│   │       ├── config.py                   ← StrategyConfig, ShortConfig, LongConfig, DayConfig; to_dict/from_dict for JSON persistence
│   │       ├── regime_engine.py            ← 10-state regime classifier
│   │       ├── signal_engine.py            ← procSignal() parity
│   │       ├── strike_state.py             ← S1..S5 per-strike state; tick_high/tick_low (float|None) track intra-bar running H/L
│   │       └── data_engine.py              ← CE+PE fetch → synthetic straddle; _is_on_grid() + _reject_off_grid() for candle sanitization (Session 10); Pine-equivalent OHLC formula in align_and_build_straddle() (Session 15)
│   ├── parity/
│   │   ├── reference_pine.py               ← AUTHORITATIVE Pine ground truth (pure math, DO NOT modify to fit engine)
│   │   ├── tv_parity_diff.py               ← TradingView export vs Python engine (authoritative external diff)
│   │   ├── parity_diff.py                  ← reference_pine.py vs incremental engine (internal regression diff)
│   │   └── test_restart_parity.py          ← restart round-trip test (375 bars)
│   ├── db/
│   │   ├── database.py                     ← aiosqlite init_db, get_db_connection; market_data table (key-value ephemeral store)
│   │   └── models.py                       ← trade/state/snapshot persistence; save_market_data/load_market_data
│   ├── docs/
│   │   └── pinescript_row.pine             ← Pine baseline (1207 lines) — READ ONLY
│   ├── repair_entry_prices.py              ← standalone SQLite repair for snapshot-corrupted 09:15 entries; archives originals to trades_entry_repair_archive
│   └── data/
│       ├── fyers-token.json                ← expires daily
│       ├── strategy_config_nifty.json      ← S1-S5 strike prices
│       └── golden_scenarios/              ← 4 replay certification datasets
└── trading-ui/
    ├── app/page.tsx                        ← dashboard tabs; owns: QTP popup, account MTM pill, selectedIndex, mtmSummary poll (5s)
    └── components/
        ├── StrikePricesTable.tsx           ← PURE RENDERER — single consumer of table-snapshot
        ├── AccountSummary.tsx              ← strategy P&L table (BOOK col, Session 19) + Strategy MTM protection panel; fetchLiveTrades hardcoded to NIFTY (known limitation)
        ├── OngoingTradesTable.tsx          ← Manual PAPER Trades table + Manual/QTP MTM protection panel; self-polls /api/v1/manual-trades every 2s
        ├── PinePnLTable.tsx                ← Pine Script T2 table; has its own BOOK handler; polls /api/v1/strategy/status every 3s
        ├── StartupOrchestrator.tsx         ← engine Start/Stop + Fyers auth panel
        └── layout/Navbar.tsx               ← NIFTY price + connection status
```

---

## Non-negotiable Rules

- Never compute indicators in the frontend (no frontend-calculated strategy indicators).
- Never create fallback/recovery paths (see Architecture Law #4).
- Never keep deprecated endpoints alive.
- Any engine change requires: replay cert + restart parity + warmup verification.
- `connected` / `broker` must come from `/auth/status` — never from a broker-specific endpoint.
- Loose audit scripts at `pythonbackend/` root (`audit_*.py`, `test_*.py`, `verify_*.py`) are not runtime — never import them from app code.
- **No frontend market-hours gate.** `StartupOrchestrator` Start Engine button is enabled whenever `!isProcessing && !isStarting && !isLoading`. Do not re-add `!marketOpen` — early startup at 07:00 IST for warmup is intentional. Backend `POST /api/v1/strategy/start` has no market-hours check either.
- **One timestamp source.** `lastDataReceivedAt` (from `/strategy/status`) is the sole data-activity timestamp displayed in the UI ("Last Data: HH:MM:SS"). Never substitute a wall-clock `new Date()` call as a proxy for real data arrival.
- **HALTED vs STOPPED badge.** `invariant_breach: true` → `● HALTED` (red badge). `engineRunning: false && invariant_breach: false` → `■ STOPPED` (gray badge). Never show `● HALTED` for an intentional user-initiated stop.

> Frozen-file boundaries (formerly listed here) now live in §16. Do-Not-Touch / Frozen Boundaries.

---

## Constants & Candle Facts

- **NIFTY timeframe**: 3 min → **125 bars/session** (375 min ÷ 3). BANKNIFTY and SENSEX also 3 min.
- **INDICATOR_LENGTH = 14**: RSI, DMI, ADX, CHOP period. 14 bars × 3 min = 42 min warmup. Matches Pine.
- **strike_state table**: composite PK `(strike_price, date)`. Crash recovery (`_sync_strike_state_from_db`) only loads rows where `date == today`. Prior-day rows are silently ignored — not an error.
- **REPLAY_DATA_MISSING guard**: if a strike's straddle buffer has `< INDICATOR_LENGTH` bars at backfill time, indicators are set to empty, `day_open = None`, and that strike is skipped. Engine continues for other strikes. Log: `REPLAY_DATA_MISSING | strike=S? | bars=N | required=14`.
- **roc_buffer / chop_buffer**: persisted in `strike_state.data` JSON. On crash recovery, only rebuilt from candles if the buffer is missing/empty from DB — not unconditionally.
- **market_data table**: key-value store (`key TEXT PK, value TEXT, updated_at TEXT`). Keys in use: `last_nifty_spot` (float as string), `last_nifty_spot_date` (ISO date). Written by `strategy_routes.py` on every successful NIFTY fetch; read in `engine_down` and `last_session` offline responses. Use `save_market_data` / `load_market_data` from `db/models.py`.
- **strike_state.data JSON** includes `ceClose` and `peClose` (added Session 8). Prior rows without these fields default to 0 — `ce_gain = pe_gain = 0`, `lead = "CE"` (tie-break). From the next engine run onward all rows will have them.
- **config.logic.chop_threshold** (default 61.8): wired to `classify_trade_type()` in `regime_engine.py` (parameter, not hardcode) and both call sites in `strategy_routes.py`. The 61.8 default preserves parity for parity tools that omit the argument.
- **DayConfig (short.days / long.days)**: persisted via `to_dict()`/`from_dict()` in `strategy/config.py` (Session 9 fix). `is_enabled(weekday)` maps Python weekday int (0=Mon…4=Fri) to `mon`/`tue`/`wed`/`thu`/`fri` bool fields. Live call sites and `entry_engine.py` `day_enabled` parameter were already correct.
- **config.long.adx_threshold** (entry filter): wired in live path and the backfill `can_enter_long()` call inside `_backfill_strikes()` (Session 9 fix). Do NOT confuse with the `15` / `20` ADX constants in `_calc_mode_str()` — those are Pine regime thresholds, not the entry filter.
- **Tick layer — candle/tick authority split** (Session 12): `_tick_loop` starts after warmup (`is_ready_for_market=True`) via `asyncio.create_task`. It is cancelled in `stop()` before the main task. `_tick_update()` fetches CE+PE LTP via `fetch_quotes(symbols, use_cache=False)` — the `use_cache=False` is mandatory; the default 5s cache would reduce a 1Hz loop to effectively 0.2Hz. `tick_high / tick_low` on `StrikeState` are `float | None` (not `float`): `None` means "no valid quote received yet this bar". They are reset to `None` in both `daily_reset()` and `_update_strike_data()` (on each new candle). The exit engine receives `strike.tick_high or tick_price` / `strike.tick_low or tick_price` — the `or tick_price` fallback is unreachable in practice (options always have positive prices) but keeps the type checker clean. Market-open forced entry is tick-authority but OWNED by `MarketOpenEntryService` (LIVE-25, §13.6) — `_tick_update()` only delegates after the freshness gates; the service consults frozen `can_enter_short()` / `can_enter_long()` with `sell_cond=False` and `ignore_logic=True` and sets `forced_entry_used=True` before `_execute_entry()`. Log events: `TICK_WAITING_FOR_FIRST_QUOTE | strike=S?` (fires each second while no quote yet this bar), `TICK_FIRST_QUOTE_RECEIVED | strike=S? | ltp=...` (fires exactly once per bar per strike on first valid LTP), `TICK_EXIT_SHORT/LONG`, `MARKET_OPEN_ENTRY_DECISION` / `MARKET_OPEN_ENTRY_WAITING` (LIVE-25).
- **save_operational_event() pre-existing bug** (unresolved): `strategy_runner.py` calls `save_operational_event()` with invalid kwargs `severity` and `metadata`. Non-blocking at runtime. Do not attempt to fix without explicit user instruction — the function signature is in a frozen file.
- **`/api/v1/strategy/status` fields** (Session 13): `lastDataReceivedAt` (ISO string or `null`) — set exclusively in `_process_bar()`, once per 3-min candle; exposed via `get_state_summary()` in `trade_state.py`. `invariant_breach` (bool) — distinguishes unexpected halt from intentional stop; sourced via `getattr(runner, "invariant_breach", False)` in `runner.get_status()`. Both fields are present as `null`/`false` in the hardcoded "no runner" early-return in `strategy_routes.py`.
- **`_sync_strike_state_from_db()` startup behavior** (Session 14 fix): P&L seeding (`state.daily.realized_pnl`, `state.account.realized_pnl`) now runs on **both** `CLEAN_START` and `CRASH_RECOVERY` — it is at the top of the `try` block before the CLEAN_START guard. The CLEAN_START guard only skips position rehydration (lSig, banked, active_trades restore). Prior behavior: P&L seeding was inside the CRASH_RECOVERY-only path, causing `DAY P&L = ₹0` after every clean stop+restart. Log: `REHYDRATION PNL SEEDED: realized=N | shorts=N | longs=N` fires on every startup; `CLEAN_START: position rehydration skipped.` fires on non-crash restarts.
- **Broker snapshot corruption guard** (Session 13): Fyers WS initial subscription snapshot stamps `last_traded_time=09:15` (current session) but serves previous-session LTP. Fixed in `_tick_update()` via `vol_traded_today > 0` condition (`_vol_cache` dict keyed by symbol). `vol_traded_today` is index 1 in full-data WS message `data_val`; stays 0 on subscription snapshot, >0 on first real market trade. Repair script: `pythonbackend/repair_entry_prices.py`. Archive table: `trades_entry_repair_archive`.
- **Synthetic straddle OHLC formula** (Session 15 fix): `align_and_build_straddle()` in `data_engine.py` uses 4-candidate Pine-equivalent formula: `str_high = max(str_open, str_close, ce_high+pe_low, ce_low+pe_high)`. The two cross-leg sums capture the intra-bar extremes: when underlying rises, CE hits high while PE hits low, and vice versa. Do NOT simplify to `max(open, close)` — that collapses intra-bar range and breaks TR, DMI/ADX, ATR, SuperTrend, and CHOP. Indicators that use only `close` (RSI, EMA, ROC, VWMA) are unaffected by H/L.
- **EMA seed window + ownership chain** (Session 15 fix): `seed_recursive_state()` in `indicators.py` seeds EMA SMA from `closes[-ema_length:]` (most recent `ema_length=20` bars). RSI/DMI/ADX/CHOP seed from the oldest `INDICATOR_LENGTH=14` bars — do NOT merge these windows. The `ema_length` parameter must flow end-to-end: `config.visuals.ema_period` → `bootstrap_from_series(ema_length=...)` → `seed_recursive_state(ema_length=...)`. All three call sites in `strategy_runner.py` are now wired: line 1441 (backfill), line 1906 (live warmup), line 2186 (crash recovery) — all pass `config.visuals.ema_period`. If any link breaks, EMA seed silently falls back to `EMA_LENGTH=20` — invisible when default EMA is 20, only surfaces with non-default config.
- **`StrikeState.banked` update on exit** (Session 17 fix): `_execute_exit()` in `strategy_runner.py` must update `strike.banked` immediately after `close_trade()`. The missing line was: `strike.banked += (trade.realized_pnl or 0.0) / ((trade.lots or 1) * lot_size)`. Without it, `banked` stayed 0 for the lifetime of the session, causing `pnlPoints=0.0` in the API and `₹0` in the UI for any strike that exited within the same running session. Restart/rehydration masked the bug (CRASH_RECOVERY path reseeded `banked` from DB trades). This fix is in `_execute_exit()` only — do NOT add it anywhere else.
- **Per-strike banked seeding on CLEAN_START** (Session 17 fix): `_sync_strike_state_from_db()` now seeds per-strike `banked` from same-day closed trades before the CLEAN_START early-return guard. This mirrors the Session 13–14 account-level P&L seeding fix. Loop: `for t in closed_today: s.banked += (t.realized_pnl or 0.0) / ((t.lots or 1) * lot_size)`. Log: `PER_STRIKE_BANKED_SEEDED: S1=0.00, S2=-3.42, ...` fires on every startup. CRASH_RECOVERY path is unaffected — it resets `banked = 0.0` at line ~2298 then reseeds at ~2320, so the new pre-guard seeding is overwritten without double-counting.
- **Off-grid candle sanitization** (Session 10): Fyers returns sub-3-min bars during live session for recently-formed candles; post-session it consolidates to proper 3-min bars. These sub-3-min bars were entering DB and distorting indicators (observed: 175 bars/session vs expected 125). Two-point fix: **Fix A** (`data_engine.fetch_strike_candles()` lines 144–152) rejects off-grid CE/PE before `save_candle_snapshot` — prevents future contamination. **Fix B** (`strategy_runner._backfill_strikes()` lines 859–869) filters `buf` and mutates `candle_set.straddle_candles` before `bootstrap_from_series` and the replay loop — repairs existing contaminated DB rows at bootstrap time without migration. Grid rule: `_is_on_grid(ts_str, tf)` anchors at 09:15 IST, checks `(ist_min_from_open) % tf == 0`. Log events: `OFFGRID_CANDLE_REJECTED` (Fix A, live-session only), `OFFGRID_REPLAY_FILTER strike=S? before_count=175 after_count=125 removed_count=50` (Fix B, fires on every engine restart until DB rows are replaced by clean live data). Impact of contamination: RSI ±3.6, ADX ±5.3, CHOP ±17.8 relative to correct 125-bar state.
- **MTM scope semantics** (Session 18): Three scopes with distinct semantics — do NOT conflate them:
  - **ACCOUNT**: day kill switch. On trigger: square off all positions (strategy + manual), set `_mtm_halted["account"]=True`, `halted=True` persists until user manually resets. Blocks ALL future strategy + manual entries for the remainder of the session.
  - **STRATEGY**: position protection only. On trigger: square off active SIGNAL trades, then reset state (`halted=False, highest_mtm=0.0, active_stop=None`). Records `last_trigger_reason`, `last_trigger_time`, `last_squareoff_status`. Does NOT block future strategy entries. `_mtm_halted["strategy"]` is NEVER set True.
  - **MANUAL**: same as STRATEGY but for manual/QTP trades. `_mtm_halted["manual"]` is NEVER set True.
  - **Entry gates** in `strategy_runner.py` (lines ~707, ~796, ~1393): only check `self._mtm_halted.get("account")` — strategy/manual halt flags removed from all gates.
  - **Manual entry gate** in `manual_trade_routes.py`: only checks `_acct_halted` from account scope — never blocks on manual scope halt.
  - **`_has_active` guard** in `_evaluate_mtm`: strategy/manual evaluation is skipped entirely when no active positions exist for that scope (`any(is_active and origin_type=="SIGNAL")` for strategy; `bool(_mtm_manual_active_cache)` for manual). Prevents re-trigger loop after squareoff+reset — once positions are closed, MTM = realized-only and trailing stop would fire again every tick without the guard.
  - **`_mtm_squareoff_scope` return type**: changed from `None` to `dict[str, Any]` returning `{strategy_closed, strategy_failed, manual_closed, manual_skipped, is_partial}`. Callers own all scope state mutations — the method only closes trades and returns counts.
  - **Per-scope failure state fields** (strategy/manual only): `last_trigger_reason` (str), `last_trigger_time` (ISO str), `last_squareoff_status` (NONE/SUCCESS/PARTIAL_FAILED), `last_squareoff_error` (str or None). Exposed via `_scope_protection_dict` in `mtm_routes.py` and as `warnings[]` entries in `/mtm/summary` response.
  - **Frontend dirty-ref pattern**: `useRef<boolean>` dirty flags (`dirtyAccountRef` in `page.tsx`, `dirtyStrategyRef` in `AccountSummary.tsx`, `dirtyManualRef` in `OngoingTradesTable.tsx`) prevent the 5s MTM poll from overwriting user's unsaved form state. Set on any user form interaction; cleared only on successful SAVE response. Sync `useEffect` hooks are gated on `!dirtyRef.current`.
- **MTM RESET clears saved config** (Session 19): `POST /api/v1/mtm/reset` now also zeroes `scope_cfg.mtm_target=None`, `trail_trigger=None`, `trail_jump=None`, `mtm_sl=0.0` and calls `save_to_disk()`. When no runner, loads config via `StrategyConfig.load_from_disk(idx)`, clears, saves. Frontend reset functions (all three panels) also clear local inputs + dirty ref + error state immediately on `res.ok`.
- **QTP strike source** (Session 19): Hardcoded `strikesByIndex` const removed from `page.tsx`. QTP popup now fetches `GET /api/v1/strategy/config?index=<qtpIndex>` on open and on index change, builds `{ group: label, strikes: [price, price] }[]` from saved S1–S5 config. No hardcoded strike prices anywhere in QTP.
- **Manual Closed Trades scope mismatch** (Session 19, known/audited): `GET /api/v1/manual-trades` returns ALL historical closed trades (no date filter in SQL). Frontend "Closed Trades (Session)" sums all of them. MTM `manual.realized` (`_get_manual_pnl`) filters by `entry_time[:10] == today`. Discrepancy = prior-day realized P&L included in frontend sum but excluded from MTM. Not a bug in MTM — the frontend "Session P&L" label is misleading (it shows all-time). Fix: filter `closedTrades` by today's `entry_time` in `OngoingTradesTable.tsx` before summing, or add `?date=today` to the API.
- **BOOK button in AccountSummary P&L table** (Session 19): `AccountSummary.tsx` P&L table now has a BOOK column (last column). Handler: `POST /api/v1/strategy/trades/${tradeId}/book` with `{ index }` prop. Button shows for rows where `trade.isActive && trade.tradeId` (active strategy trades only); closed rows show `—`. `fetchLiveTrades` in `AccountSummary.tsx` is still hardcoded to `index=NIFTY` in both API calls (lines ~337, ~372) — `index` prop is not yet wired to the fetch; this is a known limitation, do NOT silently fix it without user instruction.
- **TIMED_ENTRY_WINDOW_SECONDS — REMOVED (LIVE-25)**: the Session-19 7-second window and its `_is_within_timed_entry_window` helper are gone. Market-open entry timing is owned by `MarketOpenEntryService` (`MARKET_OPEN_TICK_WAIT_SEC = 120`, start_time parsed including seconds) — see §13.6. The Session-19 goal (no late-session phantom forced entries) is preserved by the bounded deadline.
- **`forced_entry_used` is a one-shot session flag — does NOT block subsequent normal signal entries** (LIVE-21 proof): `entry_engine.can_enter_short/long` (frozen) evaluates `ignore_logic and not forced_entry_used` FIRST. Once `forced_entry_used=True` (set immediately when the tick-loop window fires or expires), that branch is permanently dead for the strike. Subsequent calls from the candle loop with `sell_cond=True` fall through to `return True, "short_entry_allowed"` — normal behavior. `ignore_logic=True` in config does not prevent 2nd, 3rd, or later signal-driven entries. The checkbox only controls whether the FIRST entry requires a signal; after `forced_entry_used=True`, all entries require a real signal regardless of the checkbox state. Do NOT interpret `ignore_logic=True` as "always bypass signals" — it is "bypass the signal for the FIRST entry only, within the 7-second start-time window."
- **09:15 provisional day_open anchor** (Session 19): If both CE and PE first-session ticks arrive within 5s of 09:15:00 IST, `strike.day_open` is seeded provisionally (`day_open_source="LIVE_TICK_0915_PROVISIONAL"`, `day_open_confirmed=False`). REST candle at 09:18 confirms or corrects it. `open` and `change` in `table-snapshot` are `None` (shown as `—` in UI) when `open_reliable=False`; `openReliable`, `dayOpenSource`, `dayOpenTimestamp`, `dayOpenConfirmed`, `dayOpenMismatch` are now fields in the snapshot response.

---

## BlastContext Rules (Session 9)

BlastContext is mandatory before any code modification.

```bash
python3 -m blast_context.cli scan-project            # refresh unified backend + frontend graph — not auto-updated
python3 -m blast_context.cli radius <target_file>
python3 -m blast_context.cli context <target_file>
```

> **Note (verified 2026-06-06):** `tree_sitter` IS installed and the BlastContext CLI works. (Supersedes the earlier Session 10 note that claimed it was missing.) Use `scan-project` as the standard refresh — it scans both `pythonbackend` and `trading-ui` into one unified graph in a single pass. Do NOT use separate `scan pythonbackend` / `scan trading-ui` for normal workflow: `scan` overwrites the graph, so running it per-directory leaves only the last-scanned tree. Only fall back to manual blast-radius analysis (read target files, grep callers, enumerate signature/return-type changes, confirm no frozen files touched) if the CLI genuinely fails — not by default.
>
> **Authoritative graph:** the root unified graph `./.blast_context/graph.json` (full relative-path node ids) is the only graph workflow decisions should use. Ignore stale per-project graphs such as `pythonbackend/.blast_context/graph.json` — `scan-project` does not refresh them and they use basename node ids. Do not use basename-id graph output for radius/context decisions.
>
> **Graph status (audited 2026-06-06): GRAPH_USABLE_WITH_LIMITATIONS.**
> - Backend Python graph has strong file/symbol/edge coverage — trust radius/context for backend tasks.
> - Frontend graph is file-level useful but symbol extraction is weak/limited for TSX React components (function-component symbols are largely not captured). Edges may include cross-stack false positives.
> - For frontend tasks: use `radius`/`context` to identify the likely files, then **read the returned files directly** — do not rely on frontend symbol-level output.
> - `scan-project` currently scans `pythonbackend/` and `trading-ui/` only; root-level scripts/docs (e.g. `CLAUDE.md`, `start-all.sh`, root audit scripts) are **outside graph scope**.
> - BlastContext is a guidance layer for token reduction, **not** a compiler-grade dependency graph. Use it to narrow where to look first, not as an authoritative impact proof.

Required output before implementation: change classification, affected files, impact scores, shared symbols/functions, regression risk.

Change classification: **A** = config wiring only · **B** = bug fix · **C** = strategy behavior change · **D** = Pine parity change · **E** = infrastructure only.

High-risk files (run BlastContext first, explain blast radius before modifying, do not edit unrelated files): `strategy_runner.py`, `entry_engine.py`, `indicator_model.py`, `incremental_engine.py`, `regime_engine.py`, `trade_state.py`.

**Config-wiring rule** — Allowed: hardcoded value → config value (e.g. `if adx < 20` → `if adx < config.long.adx_threshold`). NOT allowed: no behavior → new behavior (e.g. adding an ADX gate where none existed).

Never claim "fully resolved", "production ready", or "operationally certified" without evidence.

---

## Mobile Settings Panels (Session 17)

Both settings modals have mobile-specific behavior. Do not revert to fixed pixel widths or JS-computed centering on mobile.

**`StrategySettingsModal.tsx`** — draggable/resizable floating window on desktop, full-screen on mobile:
- On open, detects `window.innerWidth < 768` and sets `isMobile` state.
- Mobile: style `inset: 0`, class `rounded-none`, drag handle and resize handles hidden (`onMouseDown={isMobile ? undefined : startDrag}`, resize handles inside `{!isMobile && <> ... </>}`).
- Desktop: centered via `left/top/width/height` from `pos`/`size` state.
- Tabs bar has `overflow-x-auto` so tabs don't overflow on narrow screens.

**`TradingSettingsModal.tsx`** — sidebar-nav sheet on desktop, horizontal-scroll nav on mobile:
- Outer container: `max-h-[95dvh] sm:max-h-[90vh] flex flex-col` (no fixed height on mobile).
- Layout: `flex flex-col sm:flex-row sm:h-[600px] overflow-hidden`.
- Sidebar: `w-full sm:w-64 p-2 sm:p-4 border-b sm:border-b-0 sm:border-r`.
- Nav: `flex sm:flex-col gap-1 overflow-x-auto sm:overflow-x-visible` with buttons `flex-shrink-0 whitespace-nowrap`.
- Content: `p-4 sm:p-6`.

---

## Production Server

Server: **72.60.202.180** (Ubuntu 24.04.3) — deployed at `/root/TradeKit/`

**Stack on server:**
- Backend: `pm2` process `trading-backend` — `cd /root/TradeKit/pythonbackend && /root/TradeKit/pythonbackend/venv/bin/python main.py`
- Frontend: `pm2` process `trading-frontend` — `cd /root/TradeKit/trading-ui && npm start`
- Reverse proxy: nginx on port 80 → frontend :3000; `/api/` and `/auth/` → backend :8000
- Firewall: ufw — only 22 and 80 open externally; 8000/3000 blocked

**Fyers OAuth on server:** redirect URI registered in myapi.fyers.in as both `http://72.60.202.180/auth/fyers/callback` (nginx-proxied) and `http://127.0.0.1:8000/auth/fyers/callback` (local). The server `.env` sets `FYERS_REDIRECT_URI=http://72.60.202.180/auth/fyers/callback`.

**Update workflow after a git push — use `deploy/deploy.sh`, not a bare `pm2 restart`:**
```bash
ssh root@72.60.202.180
bash /root/TradeKit/deploy/deploy.sh          # pull → restart → health → readiness gate
# Only if frontend files changed:
cd ~/TradeKit/trading-ui && npm run build && pm2 restart trading-frontend
```

`deploy/deploy.sh` is the official backend deployment path. It runs seven steps and
**fails the deployment** if the last one does not certify:

0. **market-hours guard** — refuses to restart during 09:15–15:30 IST Mon–Fri.
   A mid-session restart drops the tick + candle loops and forces rehydration
   (RCA 2026-07-16: stop/restart churn → orphaned trades + a naked leg). Override
   with `--force-market-hours` only after confirming no open positions and no
   working orders.
1. `git pull --ff-only` (skip with `--no-pull`)
2. `pm2 restart trading-backend`
3. poll `GET /` until HTTP 200 (`HEALTH_TIMEOUT_SEC`, default 90s) — on timeout it
   dumps the pm2 error log and exits non-zero
4. run `pythonbackend/scripts/pre_live_readiness.py` (READ-ONLY certification)
5. store the full report at `deployment_logs/pre_live_readiness_YYYYMMDD_HHMMSS.log`
6. exit non-zero if readiness is not `Overall PASS`

A non-zero exit means the backend is running but the deployment is **NOT certified**;
do not begin supervised LIVE validation. The script never rolls the backend back —
rolling back a live trading process is an operator decision, never automatic.

**Bootstrap — the first deployment after this lands only.** `deploy.sh` performs the
pull, so it cannot pull itself onto the server the first time. Once:
```bash
ssh root@72.60.202.180 && cd ~/TradeKit && git pull
bash deploy/deploy.sh --no-pull
```
Every deployment after that is the plain `bash /root/TradeKit/deploy/deploy.sh`.

**The readiness script is a deployment certification tool, not runtime.** `main.py`
must never import it, startup must never depend on it, and it must not be wired into
the pm2 process, a post-start hook, or any pre-trade path. It runs once per
deployment, from `deploy.sh`, and nowhere else. Modes: default human report,
`--ci` (KEY=VALUE lines for CI/CD), `--json`. Exit code is the contract in every
mode — `0` = Overall PASS, `1` = anything else.

**SQLite DB location on server:** same as local — at project root (`strategy_data.db`), not inside `pythonbackend/`.

**Node.js version requirement:** Next.js 16 requires Node >=20.9.0. Server runs Node v20.20.2 (upgraded from v18 during initial deploy).

---

## Git / PR Workflow

Going forward, all changes are committed to a feature branch and merged via PR — never directly to `main`.

```bash
git checkout -b local-300          # or next branch name
git add <specific files>
git commit --no-verify -m "..."    # --no-verify needed; see pre-commit caveat below
git push origin local-300
gh pr create --base main --head local-300 --title "..." --body "..."
```

User reviews and merges manually. Claude Code does not push to `main` or merge PRs.

---

## Pre-commit Hook Caveat

The hook at `.git/hooks/pre-commit` contains `grep -r "indicator_model" pythonbackend/ && exit 1`. This fires a false positive on **all** commits because `indicator_model` is referenced in existing `.py` and `__pycache__` files unrelated to the staged change. Use `--no-verify` to bypass when the pre-commit hook fires incorrectly on unrelated changes:

```bash
git commit --no-verify -m "..."
```

Do not remove the hook without explicit user instruction — it is intentional for a specific guard. Only bypass it when the staged changes do not actually touch `indicator_model`.

## ForgeOS — Graph Updates & Learning Pipeline

### When the graph goes stale (and what to do)

ForgeOS does NOT auto-update. The graph is a snapshot taken at scan time. Two triggers require a rescan:

| Event | Command to run |
|---|---|
| Any Python backend file changed (new functions, renamed calls) | `forgeos exec-scan pythonbackend/` |
| Full rescan including frontend file map | `forgeos sync ./` |
| After adding a new module or route | `forgeos sync ./` |

Run in `pythonbackend/` directory. A full `forgeos sync` takes ~60s. `exec-scan` alone is ~15s.

**Staleness check:** `forgeos status` shows `scanned_at`. If `scanned_at` is older than the last commit that touched backend Python files, run `exec-scan` before using `forgeos_call_graph` or `forgeos_impact_analysis`.

### MCP tool reference (all available tools)

| MCP tool | Use for | Coverage |
|---|---|---|
| `forgeos_call_graph` | Who calls X / what does X call | Python backend only |
| `forgeos_impact_analysis` | What breaks if X changes | Python backend only |
| `forgeos_paths_to` | All entry paths reaching a sink (e.g. live order) | Python backend only |
| `forgeos_symbol` | Resolve a function/class name to a stable id | Python backend only |
| `forgeos_runtime_owner` | Which module owns a runtime path/endpoint | Python + route map |
| `forgeos_advisory_context` | Pre-task context card for a file | Summarized, not raw |
| `forgeos_status` | Graph freshness + provider health check | Global |
| `forgeos_doctor` | Setup diagnostics | Global |

Coverage gap: Next.js/TS UI calls and dynamic `obj.method()` dispatch are unresolved — no edges. For frontend tasks, use `forgeos_advisory_context` for file-level orientation only, then read the files.

### Learning pipeline (how ForgeOS "learns")

ForgeOS has a human-gated learning system. It does NOT learn automatically from Claude's decisions. The pipeline is:

```
forgeos memory add --content "<decision>" --tags "<tag1,tag2>"  → stores a memory record
forgeos memory gc                                              → expires/decays old records, proposes skills
forgeos learn review                                           → lists proposals pending your approval
forgeos learn approve <id>                                     → approve a proposal
forgeos learn commit <id>                                      → commit → becomes a reusable Skill
forgeos skill list                                             → list all committed skills
```

**Current state (audited 2026-06-30):** Memory is empty (`forgeos memory list` = `[]`). No pending proposals. No committed skills. The learning pipeline exists but has never been used in this project.

**What to record as memory after a session:**
```bash
# Example — after confirming a non-obvious architectural decision:
forgeos memory add --content "_execute_exit() must update strike.banked immediately after close_trade() — Session 17 fix" --tags "strategy_runner,banked,pnl"
forgeos memory add --content "EMA seed uses closes[-ema_length:] (most recent 20 bars), NOT oldest 14 bars" --tags "indicators,ema,seed"
```

Recording decisions in memory means future `forgeos_advisory_context` calls return richer cards — reducing the need to re-read CLAUDE.md Constants section every session.
