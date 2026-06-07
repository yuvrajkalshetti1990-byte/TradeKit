# AGENTS.md

This file provides guidance to Codex (Codex.ai/code) when working with code in this repository.

> Owner: Yuvi (Yuvraj Kalshetti) — yuvrajkalshetti1990@gmail.com
> Style: Direct, no-fluff. Call out weak assumptions. Numbers only.
> Last updated: 2026-05-19 (Session 15)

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

1. **Frontend is VIEW ONLY.** It consumes `GET /api/v1/strategy/table-snapshot` — nothing else.
2. **No dual pipelines.** One data path. Hard-remove the old path when replacing anything.
3. **Pine parity is authoritative.** Python must match Pine Script exactly. Pine never changes to fit Python. Baseline: `pythonbackend/docs/pinescript_row.pine` (1207 lines, read-only).
4. **No fallback logic.** No silent retries, no stale cache replay, no mock defaults.
5. **Engine must be deterministic.** Replay-safe, restart-safe, order-consistent.
6. **ATM is always S3.** `is_atm = (label.value == "S3")` — never infer ATM from spot price rounding.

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

**Tick loop** (`_tick_loop` / `_tick_update`) — 1-second interval, started by `_startup_routine()` after `is_ready_for_market=True`. Fetches CE+PE live quotes via `fetch_quotes(symbols, use_cache=False)` (cache bypassed so each 1s tick gets a real price). **Sole authority for**: Fixed SL, Fixed TGT, Trailing SL activation/distance, Smart SL Disable threshold, Time Exit, forced entry (`ignore_logic=True` exact-time path). Updates `strike.close / ce_close / pe_close` immediately. Does NOT call `update_indicators_incremental()` or `seed_recursive_state()`.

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
    ├── app/page.tsx                        ← dashboard tabs (dashboard|charts|history|validation)
    └── components/
        ├── StrikePricesTable.tsx           ← PURE RENDERER — single consumer of table-snapshot
        ├── StartupOrchestrator.tsx         ← engine Start/Stop + Fyers auth panel
        └── layout/Navbar.tsx               ← NIFTY price + connection status
```

---

## Non-negotiable Rules

- Never compute indicators in the frontend.
- Never create fallback/recovery paths.
- Never keep deprecated endpoints alive.
- Any engine change requires: replay cert + restart parity + warmup verification.
- `get_table_snapshot` is the ONLY data source for the strike table.
- `connected` / `broker` must come from `/auth/status` — never from a broker-specific endpoint.
- Loose audit scripts at `pythonbackend/` root (`audit_*.py`, `test_*.py`, `verify_*.py`) are not runtime — never import them from app code.
- **FROZEN (Session 8 — do not modify without explicit user instruction):** execution guard logic (`entry_engine.py`), DB persistence logic (`db/models.py`, `db/database.py`). **`strategy_runner.py` rehydration block** — position rehydration (lSig, banked, active_trades) is frozen; P&L seeding block was intentionally restructured in Sessions 13–14 and is NOT frozen.
- **No frontend market-hours gate.** `StartupOrchestrator` Start Engine button is enabled whenever `!isProcessing && !isStarting && !isLoading`. Do not re-add `!marketOpen` — early startup at 07:00 IST for warmup is intentional. Backend `POST /api/v1/strategy/start` has no market-hours check either.
- **One timestamp source.** `lastDataReceivedAt` (from `/strategy/status`) is the sole data-activity timestamp displayed in the UI ("Last Data: HH:MM:SS"). Never substitute a wall-clock `new Date()` call as a proxy for real data arrival.
- **HALTED vs STOPPED badge.** `invariant_breach: true` → `● HALTED` (red badge). `engineRunning: false && invariant_breach: false` → `■ STOPPED` (gray badge). Never show `● HALTED` for an intentional user-initiated stop.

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
- **Tick layer — candle/tick authority split** (Session 12): `_tick_loop` starts after warmup (`is_ready_for_market=True`) via `asyncio.create_task`. It is cancelled in `stop()` before the main task. `_tick_update()` fetches CE+PE LTP via `fetch_quotes(symbols, use_cache=False)` — the `use_cache=False` is mandatory; the default 5s cache would reduce a 1Hz loop to effectively 0.2Hz. `tick_high / tick_low` on `StrikeState` are `float | None` (not `float`): `None` means "no valid quote received yet this bar". They are reset to `None` in both `daily_reset()` and `_update_strike_data()` (on each new candle). The exit engine receives `strike.tick_high or tick_price` / `strike.tick_low or tick_price` — the `or tick_price` fallback is unreachable in practice (options always have positive prices) but keeps the type checker clean. Forced entry (ignore_logic exact-time path) is also tick-authority: `can_enter_short()` / `can_enter_long()` are called from `_tick_update()` with `sell_cond=False` and `ignore_logic=True`; when `reason == "short_entry_ignore_logic"` / `"long_entry_ignore_logic"`, `forced_entry_used=True` is set before `_execute_entry()`. Log events: `TICK_WAITING_FOR_FIRST_QUOTE | strike=S?` (fires each second while no quote yet this bar), `TICK_FIRST_QUOTE_RECEIVED | strike=S? | ltp=...` (fires exactly once per bar per strike on first valid LTP), `TICK_EXIT_SHORT/LONG`, `TICK_FORCED_SHORT/LONG`.
- **save_operational_event() pre-existing bug** (unresolved): `strategy_runner.py` calls `save_operational_event()` with invalid kwargs `severity` and `metadata`. Non-blocking at runtime. Do not attempt to fix without explicit user instruction — the function signature is in a frozen file.
- **`/api/v1/strategy/status` fields** (Session 13): `lastDataReceivedAt` (ISO string or `null`) — set exclusively in `_process_bar()`, once per 3-min candle; exposed via `get_state_summary()` in `trade_state.py`. `invariant_breach` (bool) — distinguishes unexpected halt from intentional stop; sourced via `getattr(runner, "invariant_breach", False)` in `runner.get_status()`. Both fields are present as `null`/`false` in the hardcoded "no runner" early-return in `strategy_routes.py`.
- **`_sync_strike_state_from_db()` startup behavior** (Session 14 fix): P&L seeding (`state.daily.realized_pnl`, `state.account.realized_pnl`) now runs on **both** `CLEAN_START` and `CRASH_RECOVERY` — it is at the top of the `try` block before the CLEAN_START guard. The CLEAN_START guard only skips position rehydration (lSig, banked, active_trades restore). Prior behavior: P&L seeding was inside the CRASH_RECOVERY-only path, causing `DAY P&L = ₹0` after every clean stop+restart. Log: `REHYDRATION PNL SEEDED: realized=N | shorts=N | longs=N` fires on every startup; `CLEAN_START: position rehydration skipped.` fires on non-crash restarts.
- **Broker snapshot corruption guard** (Session 13): Fyers WS initial subscription snapshot stamps `last_traded_time=09:15` (current session) but serves previous-session LTP. Fixed in `_tick_update()` via `vol_traded_today > 0` condition (`_vol_cache` dict keyed by symbol). `vol_traded_today` is index 1 in full-data WS message `data_val`; stays 0 on subscription snapshot, >0 on first real market trade. Repair script: `pythonbackend/repair_entry_prices.py`. Archive table: `trades_entry_repair_archive`.
- **Synthetic straddle OHLC formula** (Session 15 fix): `align_and_build_straddle()` in `data_engine.py` uses 4-candidate Pine-equivalent formula: `str_high = max(str_open, str_close, ce_high+pe_low, ce_low+pe_high)`. The two cross-leg sums capture the intra-bar extremes: when underlying rises, CE hits high while PE hits low, and vice versa. Do NOT simplify to `max(open, close)` — that collapses intra-bar range and breaks TR, DMI/ADX, ATR, SuperTrend, and CHOP. Indicators that use only `close` (RSI, EMA, ROC, VWMA) are unaffected by H/L.
- **EMA seed window + ownership chain** (Session 15 fix): `seed_recursive_state()` in `indicators.py` seeds EMA SMA from `closes[-ema_length:]` (most recent `ema_length=20` bars). RSI/DMI/ADX/CHOP seed from the oldest `INDICATOR_LENGTH=14` bars — do NOT merge these windows. The `ema_length` parameter must flow end-to-end: `config.visuals.ema_period` → `bootstrap_from_series(ema_length=...)` → `seed_recursive_state(ema_length=...)`. All three call sites in `strategy_runner.py` are now wired: line 1441 (backfill), line 1906 (live warmup), line 2186 (crash recovery) — all pass `config.visuals.ema_period`. If any link breaks, EMA seed silently falls back to `EMA_LENGTH=20` — invisible when default EMA is 20, only surfaces with non-default config.
- **Off-grid candle sanitization** (Session 10): Fyers returns sub-3-min bars during live session for recently-formed candles; post-session it consolidates to proper 3-min bars. These sub-3-min bars were entering DB and distorting indicators (observed: 175 bars/session vs expected 125). Two-point fix: **Fix A** (`data_engine.fetch_strike_candles()` lines 144–152) rejects off-grid CE/PE before `save_candle_snapshot` — prevents future contamination. **Fix B** (`strategy_runner._backfill_strikes()` lines 859–869) filters `buf` and mutates `candle_set.straddle_candles` before `bootstrap_from_series` and the replay loop — repairs existing contaminated DB rows at bootstrap time without migration. Grid rule: `_is_on_grid(ts_str, tf)` anchors at 09:15 IST, checks `(ist_min_from_open) % tf == 0`. Log events: `OFFGRID_CANDLE_REJECTED` (Fix A, live-session only), `OFFGRID_REPLAY_FILTER strike=S? before_count=175 after_count=125 removed_count=50` (Fix B, fires on every engine restart until DB rows are replaced by clean live data). Impact of contamination: RSI ±3.6, ADX ±5.3, CHOP ±17.8 relative to correct 125-bar state.

---

## BlastContext Rules (Session 9)

BlastContext is mandatory before any code modification.

Commands:

```bash
python3 -m blast_context.cli radius <target_file>
python3 -m blast_context.cli context <target_file>
```

> **Note (Session 10):** `blast_context` depends on `tree_sitter`, which is not installed in the venv (`ModuleNotFoundError: No module named 'tree_sitter'`). If BlastContext fails, perform manual blast radius analysis: read both target files, grep all callers, enumerate signature/return-type changes, confirm no frozen files are touched.

Required output before implementation:

* Change classification
* Affected files
* Impact scores
* Shared symbols/functions
* Regression risk

Change classification values:

A = Config wiring only
B = Bug fix
C = Strategy behavior change
D = Pine parity change
E = Infrastructure only

High-risk files:

* strategy_runner.py
* entry_engine.py
* indicator_model.py
* incremental_engine.py
* regime_engine.py
* trade_state.py

For high-risk files:

1. Run BlastContext first
2. Explain blast radius before modifying
3. Do not edit unrelated files

Config wiring rule:

Allowed:

hardcoded value
→ config value

Not allowed:

no behavior
→ new behavior

Example:

Allowed:

if adx < 20
→
if adx < config.long.adx_threshold

Not allowed:

(no ADX check exists)
→
add ADX gate

Never claim:

* fully resolved
* production ready
* operationally certified

without evidence.
BlastContext Refresh Rule

Dependency graphs are not automatically updated.

Before impact analysis:

python3 -m blast_context.cli scan pythonbackend

Then run:

python3 -m blast_context.cli radius <target_file>

python3 -m blast_context.cli context <target_file>

## Imported Claude Cowork project instructions

# tradingUi-main 2 — Operational Rules

This is a production-grade trading system with Pine-parity requirements.

The objective is deterministic, auditable behavior.
Correctness is more important than speed or elegance.

────────────────────────────────────
1. CORE ARCHITECTURE RULES
────────────────────────────────────

Frontend is a VIEW ONLY layer.

Frontend must NEVER:
- calculate indicators
- estimate synthetic prices
- project strike values
- simulate strategy state
- reconstruct engine state
- create fallback indicator logic

Frontend consumes backend snapshot ONLY.

Single source of truth:
GET /api/v1/strategy/table-snapshot

If engine unavailable:
- show explicit OFFLINE state
- do NOT fallback
- do NOT cache stale indicator state
- do NOT estimate values

Forbidden:
- dual pipelines
- temporary fallback logic
- silent retries
- hidden recovery behavior

────────────────────────────────────
2. PINE PARITY RULES
────────────────────────────────────

Authoritative source:
Locked Pine Script baseline.

Python implementation MUST follow Pine behavior exactly.

If mismatch exists:
- Python changes
- Pine logic does NOT change

Never alter:
- smoothing methods
- warmup behavior
- rolling-window logic
- crossover semantics
- state-reset timing
- indicator periods
- session-reset behavior

without explicit approval.

────────────────────────────────────
3. FILE MODIFICATION RULES
────────────────────────────────────

Only modify files directly related to task scope.

Do NOT:
- refactor unrelated modules
- rename files
- move architecture
- introduce abstractions
- create utility layers
- add wrappers
- add compatibility adapters

unless explicitly requested.

Every change must list:
- files touched
- reason touched
- risk introduced

────────────────────────────────────
4. STATE ENGINE RULES
────────────────────────────────────

Engine must remain:
- deterministic
- replay-safe
- restart-safe
- order-consistent
- timestamp-consistent

All recursive state must survive serialization exactly.

Never introduce:
- implicit resets
- hidden mutable state
- runtime-derived defaults
- partial restoration logic

────────────────────────────────────
5. FRONTEND RULES
────────────────────────────────────

StrikePricesTable.tsx is a pure renderer.

Do NOT:
- compute indicators
- derive regime
- derive tmode
- derive ttype
- estimate missing fields
- silently recover from backend failure

Allowed:
- render snapshot
- render loading state
- render engine offline state
- render transport error state

Nothing else.

────────────────────────────────────
6. API RULES
────────────────────────────────────

Deprecated endpoints must hard fail.

Example:
HTTP 410 GONE

Never keep old endpoints alive via:
- fallback routing
- compatibility bridges
- hidden branching

No dual data paths allowed.

────────────────────────────────────
7. IMPLEMENTATION WORKFLOW
────────────────────────────────────

Before coding:
1. Analyze architecture impact
2. Identify parity risks
3. Identify state risks
4. Identify restart risks
5. Identify frontend/backend coupling
6. Identify hidden fallback paths

Then provide:
- root cause
- implementation plan
- verification plan
- rollback plan

Only then modify code.

────────────────────────────────────
8. VERIFICATION REQUIREMENTS
────────────────────────────────────

Trading logic changes REQUIRE:
- replay verification
- restart verification
- parity verification
- warmup verification
- state persistence verification

UI changes REQUIRE:
- engine-down verification
- no-fallback verification
- snapshot-only verification

────────────────────────────────────
9. FORBIDDEN PATTERNS
────────────────────────────────────

Never introduce:
- try/catch fallback fetches
- mock indicator values
- stale cache replay
- hidden polling paths
- duplicated calculations
- "temporary" compatibility logic
- magic constants
- silent exceptions
- auto-healing behavior

────────────────────────────────────
10. TASK COMPLETION RULE
────────────────────────────────────

A task is NOT complete until:
- parity verified
- restart verified
- no dual path exists
- dead code removed
- explicit failure states exist
- logs reviewed
- scope confirmed contained

────────────────────────────────────
11. RESPONSE FORMAT
────────────────────────────────────

For all non-trivial tasks provide:

1. Problem
2. Root cause
3. Files impacted
4. Risks
5. Implementation plan
6. Verification plan
7. Rollback plan

Be explicit.
Call out weak assumptions immediately.
Optimize for auditability over speed.
