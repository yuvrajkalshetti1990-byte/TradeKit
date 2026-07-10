# tradingUi-main 2 — Architecture Map (Folder-Level)

> **Purpose.** Single, persistent navigation map for this repo. Future sessions read this **first** before re-scanning the tree. Update this file when folders move, not on every code change.
>
> **Part I (§1–§9)** is the navigation map. **Part II (§10–§17, added 2026-07-07, Phase 0)** is the **architectural contract** — ownership map, invariants, dependency rules, and the baseline audit that all modernization phases are measured against. Part II is binding; Part I is descriptive.
>
> **Authoritative sources:** `pythonbackend/docs/pinescript_row.pine` (Pine baseline) and `pythonbackend/parity/reference_pine.py` (Pine-parity ground truth in Python). If Python diverges, Python changes.
>
> **Snapshot contract:** Frontend consumes one engine snapshot endpoint — `GET /api/v1/strategy/table-snapshot`. No fallback, no frontend derivation. Deprecated market strike routes must hard-fail instead of serving alternate data paths.

---

## 1. Top-Level Layout

```
tradingUi-main 2/
├── pythonbackend/          # FastAPI engine, Pine-parity strategy core, parity tooling
├── trading-ui/             # Next.js 16 frontend (view-only renderer)
├── data/                   # Repo-root data dir (empty placeholder)
├── strategy_data.db        # SQLite — engine state + trades (8 MB at scan time)
├── .claude/agents/         # Repo-local agent prompts/workflow agents
├── testbfile.py            # Loose scratch — not part of runtime
├── replace_market_strikes.py / rewrite_strike_table.py  # Loose scripts — flag for cleanup
└── ARCHITECTURE.md         # This file
```

---

## 2. Backend — `pythonbackend/`

```
pythonbackend/
├── main.py                       # FastAPI entry. Mounts routers, init_db lifespan.
├── app/
│   ├── config.py                 # CORS_ORIGINS, PORT, DATA_DIR, broker keys
│   ├── adapters/                 # Broker/runtime adapters and resolvers
│   │   ├── contracts.py / interfaces.py / models.py
│   │   ├── paper_adapter.py      # PAPER execution adapter
│   │   ├── fyers_adapter.py      # Fyers adapter
│   │   ├── zerodha_resolver.py   # Read-only Zerodha instrument master resolver
│   │   ├── zerodha_auth.py       # Zerodha OAuth/token helper layer
│   │   ├── zerodha_dry_run.py    # Readiness/dry-run helpers; no order placement
│   │   ├── zerodha_live_adapter.py # LIVE adapter scaffold; execution still blocked by policy
│   │   ├── live_order_ownership.py / live_reconciliation.py / live_squareoff.py
│   │   └── resolver.py / symbol_resolver.py / instruments.py
│   ├── models/                   # Broker + market + indicator wrappers
│   │   ├── fyers_model.py        # Fyers token + REST client
│   │   ├── zerodha_model.py      # Zerodha (Kite) token plumbing
│   │   ├── market_model.py       # is_market_open, fetch_nifty_* helpers
│   │   ├── indicator_model.py    # calc_rsi, calc_roc, calc_dmi_adx, calc_chop
│   │   ├── price_calculator.py   # Price helper utilities
│   │   ├── symbol_master.py      # Symbol master data helpers
│   │   └── market_session.py     # Market session calendar/session helpers
│   ├── routes/
│   │   ├── api_routes.py         # /api/v1/market/* + deprecated hard-fail routes
│   │   ├── auth_routes.py        # /auth/* — Fyers, Zerodha, HDFC OAuth
│   │   ├── strategy_routes.py    # /api/v1/strategy/* — engine control + snapshot
│   │   ├── manual_trade_routes.py # /api/v1/manual-trades/* — manual/QTP trade lifecycle
│   │   ├── mtm_routes.py         # /api/v1/mtm/* — MTM summary/config/reset
│   │   ├── broker_account_routes.py # /api/v1/broker/* — account registry + role routing
│   │   ├── broker_readiness_routes.py # /api/v1/broker/* — read-only broker readiness
│   │   ├── market_data_health_routes.py # /api/v1/market-data/* — data health
│   │   ├── market_quotes_routes.py # Market quote helpers
│   │   ├── market_session_routes.py # Market session/status helpers
│   │   ├── symbol_validate_routes.py # /api/v1/broker/symbols/* — symbol validation
│   │   ├── auto_strike_routes.py # Auto-strike helpers
│   │   ├── symbol_master_health_routes.py
│   │   ├── backtest_routes.py    # /api/v1/backtest/* — backtest lab
│   │   └── ai_analysis_routes.py # /api/v1/ai-analysis/*
│   ├── services/
│   │   └── broker_registry.py    # Broker accounts, routing, readiness state storage
│   └── strategy/                 # ─── Pine-parity strategy core ───
│       ├── strategy_runner.py    # StrategyRunner — bar-by-bar, per-strike loop
│       ├── data_engine.py        # CE+PE candle fetch, synthetic straddle build
│       ├── incremental_engine.py # prev_state → next_state recursive indicators
│       ├── indicators.py         # Wraps RMA/EMA/RSI/ROC/VWAP/VWMA/DMI/ADX/CHOP/ST
│       ├── signal_engine.py      # procSignal() parity → (buy/sell/trig/panic)
│       ├── regime_engine.py      # 10-state regime + ind_reg + tmode + ttype
│       ├── entry_engine.py       # Long/short entry conditions (Pine parity)
│       ├── exit_engine.py        # Exit priority ladder (time/target/SL/TSL/struct)
│       ├── directional_state.py  # Bull/bear building → active state machine
│       ├── strike_state.py       # Per-strike state (S1..S5) — 1:1 with Pine vars
│       ├── trade_state.py        # TradeState lifecycle + DB persistence
│       ├── alert_engine.py       # Stoxxo webhook formatter
│       ├── broker_adapters.py    # BaseBrokerAdapter + HDFCSky/Zerodha/Fyers
│       ├── validation_engine.py  # Read-only telemetry aggregator
│       ├── stats_engine.py       # Performance/risk metrics
│       ├── parity_diff.py        # Engine ↔ reference Pine comparator
│       ├── hashing.py            # Execution-hash determinism check
│       ├── config.py             # StrategyConfig load/save
│       ├── constants.py          # INDICATOR_LENGTH, EMA_LENGTH, ST_*, etc.
│       ├── schemas.py            # Pydantic response models (telemetry)
│       ├── types.py              # Enums + dataclasses (1:1 Pine concepts)
│       └── utils.py              # MARKET_TZ + session helpers
├── parity/                       # ─── Authoritative Pine ground truth ───
│   ├── reference_pine.py         # Pure-Python Pine ta.* — DO NOT MODIFY to fit engine
│   ├── parity_diff.py            # Cross-check util
│   └── test_restart_parity.py    # Restart-safety test
├── db/
│   ├── database.py               # aiosqlite init_db, get_db_connection
│   └── models.py                 # Trade/state/audit/snapshot persistence
├── docs/
│   ├── pinescript_row.pine       # Pine baseline (1207 lines) — AUTHORITATIVE
│   └── pinescript_master_v6.md   # Pine narrative reference
├── data/                         # Runtime data: tokens, security-master, strategy_config_nifty.json
├── scripts/                      # ~20 audit/parity/migration scripts (NOT in request path)
├── tests/                        # Pytest suite (currently sparse — telemetry only)
├── parity/, scratch/, reports/   # Audits, scratch debug, generated reports (gitignored?)
└── *.md                          # IMPLEMENTATION_SUMMARY, LOCKDOWN_POLICY, STABILITY_GOVERNANCE,
                                  # FINAL_PARITY_REPORT — read these before any parity-touching change.
```

### 2.1 Loose backend files at `pythonbackend/` root (technical debt — not runtime)
`append_models.py`, `audit_*.py`, `validate_engine.py`, `verify_lifecycle.py`, `config_persistence_audit.py`, `duplicate_integrity_audit.py`, `export_parity_logs.py`, `test_*.py`. These are one-off tools — keep them out of import paths.

---

## 3. Frontend — `trading-ui/` (Next.js 16 App Router)

```
trading-ui/
├── app/
│   ├── page.tsx                  # Home — dashboard tabs (dashboard|charts|history|validation)
│   ├── layout.tsx                # Root layout
│   ├── settings.tsx              # Settings implementation
│   ├── settings/page.tsx         # Settings UI
│   ├── trades/page.tsx           # Trade history view
│   ├── ai-analysis/page.tsx      # AI analysis view
│   ├── backtest/page.tsx         # Backtest lab view
│   ├── auth/{exchange,status}/route.ts   # OAuth bounce + status proxy
│   └── api/market/
│       ├── nifty-price/route.ts          # Proxy → backend /api/v1/market/nifty-price
│       └── strikes/{,detail,self-test}/route.ts  # Proxy → backend strikes endpoints
├── components/
│   ├── StrikePricesTable.tsx     # ⚠ PURE RENDERER — calls /api/v1/strategy/table-snapshot
│   ├── OngoingTradesTable.tsx    # Open trades table
│   ├── PinePnLTable.tsx          # Pine parity P&L view
│   ├── TradingChart.tsx          # Chart panel
│   ├── TradingPanel.tsx          # Order panel
│   ├── AccountSummary.tsx        # Account cards
│   ├── ValidationDashboard.tsx   # Telemetry view
│   ├── StartupOrchestrator.tsx   # Engine boot coordinator
│   ├── BrokerRoutingSettings.tsx # Broker account/routing/readiness UI
│   ├── SystemHealthPanel.tsx     # System/broker/data health UI
│   ├── TradingHistory.tsx        # History view component
│   ├── MobileTradingDashboard.tsx
│   ├── StrategySettingsModal.tsx / TradingSettingsModal.tsx / LoginModal.tsx
│   ├── AITradingChat.tsx
│   └── layout/                   # MainLayout, Navbar, Sidebar
├── public/                       # Static assets (logos, svgs)
├── next.config.ts                # output: 'standalone' (Docker)
├── Dockerfile / docker-compose.yml / nginx.conf
├── .github/workflows/deploy.yml  # CI/CD to VPS
└── DEPLOYMENT.md / README.md
```

Frontend is **view-only**. Calls a thin Next.js proxy at `/api/market/*` for market data and hits the Python backend directly at `/api/v1/strategy/*` for the engine snapshot.

---

## 4. Data Flow — Folder-Level Mermaid

```mermaid
flowchart LR
    subgraph BROKER["Brokers (live market data)"]
        FY[Fyers]
        ZE[Zerodha]
    end

    subgraph BACKEND["pythonbackend/"]
        AUTH["app/models/*_model.py<br/>(auth tokens)"]
        BA["app/strategy/broker_adapters.py<br/>BaseBrokerAdapter +<br/>Zerodha/Fyers"]
        DE["app/strategy/data_engine.py<br/>CE+PE → synthetic straddle"]
        IND["app/strategy/indicators.py<br/>+ incremental_engine.py"]
        REG["regime_engine.py<br/>+ directional_state.py"]
        SIG["signal_engine.py<br/>(procSignal parity)"]
        ENT["entry_engine.py /<br/>exit_engine.py"]
        STK["strike_state.py<br/>(S1..S5)"]
        TRD["trade_state.py<br/>(lifecycle + DB)"]
        ALR["alert_engine.py<br/>→ Stoxxo webhook"]
        RUN["strategy_runner.py<br/>bar-by-bar loop"]
        SNAP["routes/strategy_routes.py<br/>GET /api/v1/strategy/<br/>table-snapshot"]
        VAL["validation_engine.py<br/>+ stats_engine.py"]
        PAR["parity/reference_pine.py<br/>AUTHORITATIVE"]
        BREG["services/broker_registry.py<br/>+ routes/broker_account_routes.py<br/>account routing/readiness"]
        MTM["routes/mtm_routes.py<br/>MTM summary/config/reset"]
        MAN["routes/manual_trade_routes.py<br/>Manual/QTP trades"]
        DB[("strategy_data.db<br/>(SQLite via db/models.py)")]
    end

    subgraph FRONTEND["trading-ui/"]
        FX["app/page.tsx + tabs"]
        SPT["components/<br/>StrikePricesTable.tsx<br/>(view-only)"]
        OT["OngoingTradesTable<br/>PinePnLTable<br/>ValidationDashboard"]
        BRS["BrokerRoutingSettings<br/>SystemHealthPanel"]
        SO["StartupOrchestrator"]
        FP["app/api/market/* proxy"]
    end

    PINE[/"docs/pinescript_row.pine<br/>BASELINE"/]

    FY --> AUTH
    ZE --> AUTH
    AUTH --> BA
    BA --> DE --> IND --> REG --> SIG --> ENT --> STK --> TRD --> ALR
    RUN -.orchestrates.-> DE
    RUN -.orchestrates.-> SIG
    RUN -.orchestrates.-> ENT
    STK --> SNAP
    TRD --> DB
    MAN --> DB
    MTM --> DB
    DB --> SNAP
    VAL --> SNAP
    BREG -. readiness/config only .-> BRS
    PINE -. parity ref .-> PAR
    PAR -. validates .-> IND
    PAR -. validates .-> SIG

    SNAP -- "JSON snapshot" --> SPT
    SNAP --> OT
    MTM --> OT
    MAN --> OT
    FX --> SO
    SO -. start/stop .-> RUN
    FP -- "proxy" --> SNAP
```

---

## 5. Critical Risks (read before touching anything)

### R1 — Source files referenced but missing on disk (FIXED/OBSOLETE)
Historical note retained because older docs referenced this risk. As of 2026-06-07, `app/models/indicator_model.py` and `app/models/price_calculator.py` both exist as source files. Do not treat these sources as missing.

### R2 — Table-snapshot route path is double-prefixed (FIXED/OBSOLETE)
Historical note retained. As of 2026-06-07, `strategy_routes.py` owns `router = APIRouter(prefix="/api/v1/strategy")` and `@router.get("/table-snapshot")`; `main.py` mounts it without an extra prefix. Canonical final URL: `GET /api/v1/strategy/table-snapshot`.

### R3 — Deprecated market route points at wrong table-snapshot path (FIXED/OBSOLETE)
Historical note retained. As of 2026-06-07, `api_routes.py` hard-fails `GET /api/v1/market/strikes` with HTTP 410 and references `Use /api/v1/strategy/table-snapshot`.

### R4 — Parity baseline files coexist
`pythonbackend/app/strategy/parity_diff.py` and `pythonbackend/parity/parity_diff.py` both exist. Confirm which is authoritative and delete the other (per global rule: no dual pipelines).

### R5 — Loose top-level scripts pollute repo root
`testbfile.py`, `replace_market_strikes.py`, `rewrite_strike_table.py` at repo root, plus ~10 `audit_*.py` and `test_*.py` at `pythonbackend/` root. None are wired into runtime. Move to `pythonbackend/scripts/` or `tools/`, or delete.

### R6 — SQLite as engine state store
`strategy_data.db` is 8 MB and lives in repo root. For multi-broker scaling this is a hard ceiling. Acceptable for now; flagged for the migration roadmap (see §7).

### R7 — Frontend has no engine-down rendering review yet
`StrikePricesTable.tsx` was not exhaustively audited in this pass. Project rule says it must render explicit OFFLINE state with no fallback. Needs a dedicated audit before broker work continues.

### R8 — Broker account/routing readiness is config/readiness only
`broker_account_routes.py`, `broker_registry.py`, and `zerodha_resolver.py` are architecture-relevant current files. They must stay broker-auth/readiness/routing documentation and storage paths until an approved execution workflow exists. Current architecture still treats true LIVE broker execution as blocked.

### R9 — LIVE-6B Preflight Blast-Radius and Ownership Boundary
Derived from a graphify call-graph trace (graph `built_at_commit=c0a67cc`, current repo code). Ownership boundaries below are graph-confirmed. This documents structure only — it does **not** authorize real submit, which remains blocked behind the env gate + confirmation phrase.

1. **Preflight-only isolation (read-only).** `live6b_manual_submit.run_preflight_only` → `zerodha_live_adapter.run_ltp_preflight` → `option_ltp.run_ltp_preflight_orchestrated` → `fetch_option_ltp` / `fetch_option_ltp_zerodha`. The transitive closure from `run_preflight_only` has **no edge** to `place_order`, `cancel_order`, `submit_manual_test_limit_order`, `cancel_manual_test_order`, or `init_db` / live DB-write helpers. The preflight path performs no live DB mutation (`init_db` appears only under `run_submit` / `run_cancel`).

2. **FYERS symbol blast radius — FYERS-only.** `build_fyers_symbol()` (`app/strategy/data_engine.py`) has high fan-in (42 callers): strategy runtime (`strategy_runner` start/start_ws/tick_update/acquire_broker_option_open + `data_engine.fetch_strike_candles`), routes (strategy/manual-trade/auto-strike/market-data-health/symbol-validate), replay (5 modules), `resolver.FyersInstrumentResolver`, readiness, and the FYERS LTP provider `fetch_option_ltp`. It does **not** feed Zerodha order-candidate creation — `fetch_option_ltp_zerodha` does not call it.

3. **Zerodha resolver boundary (shared node).** `resolve_zerodha_instrument()` (`app/adapters/zerodha_resolver.py`) is the single node shared across the read-only and order-capable boundary. Read-only callers: `fetch_option_ltp_zerodha`, `resolver_readiness`, `check_broker_readiness.resolve_one`, `routes.resolve_zerodha_option`, `resolver.resolve_for_broker`. Order-capable callers (locked): `zerodha_live_adapter.place_order`, `submit_manual_test_limit_order`, `zerodha_dry_run.build_dry_run_order`. It is read-only itself (instrument-master lookup → `BrokerInstrumentRef`: tradingsymbol / instrument_token / lot_size / tick_size). Any change requires resolver + preflight + submit test coverage.

4. **Far-safe shared logic (single-sourced).** `_far_safe_limit_block()` (`app/services/option_ltp.py`, which internally uses `_fill_risk_pct()`, `_far_safe_explanation()`, `_tick_align_down()`) is called by **both** `fetch_option_ltp` (FYERS) and `fetch_option_ltp_zerodha`. The far-safe BUY-LIMIT proposal, fill-risk classification, and tick alignment are single-sourced across both providers. Any change requires both FYERS and Zerodha LTP test coverage.

5. **Testing implications.** `build_fyers_symbol` → `test_build_fyers_symbol.py`, `test_option_ltp_provider.py` (symbol-gen) + restart/replay parity (feeds strategy data). Far-safe helpers → `test_far_safe_limit.py`, `test_option_ltp_fallback.py`, `test_option_ltp_provider.py` (tick), `test_option_ltp_phase2.py`, `test_live6b_ltp_preflight.py`. Zerodha resolver → `test_zerodha_resolver.py`, `test_broker_adapter_contracts.py`, `test_option_ltp_fallback.py`, `test_broker_readiness_check.py`, `test_zerodha_dry_run.py`, `test_live6b_manual_submit.py`. Preflight isolation → `test_live6b_ltp_preflight.py::TestSafety` (no order API, no StrategyRunner import, no DB write on NO-GO).

---

## 6. Pine Parity Risk Register

Parity-sensitive modules (any edit requires `parity/reference_pine.py` revalidation + replay + restart tests):

```
indicators.py             VWAP reset / VWMA rolling / RSI/RMA / ROC / DMI / ADX / CHOP / SuperTrend
incremental_engine.py     prev→next state, warmup semantics, bars_since_cross
regime_engine.py          10-state classifier (price + indicator + tmode + ttype)
directional_state.py      Bull/bear building, ADX confirmation, neutral reset
signal_engine.py          procSignal() crossover semantics + panic_long
entry_engine.py           Long/short trigger composition
exit_engine.py            Exit priority ladder (order MUST match Pine)
strike_state.py           Per-strike var lifetimes (1:1 with Pine `var` decls)
data_engine.py            Synthetic candle construction (CE+PE → straddle)
```

Pine baseline is `pythonbackend/docs/pinescript_row.pine` (1207 lines). Treat it as read-only.

---

## 7. Scalability / Folder-Structure Assessment

### What's good
- `app/strategy/` is well-decomposed by responsibility. Each engine is a separate file.
- `parity/reference_pine.py` exists and is treated as authoritative (good discipline).
- `broker_adapters.py` already uses an ABC pattern with HDFCSky/Zerodha/Fyers concrete classes — multi-broker scaffold is **already in place**.

### What's weak
- **Models layer mixes concerns.** `app/models/` holds broker auth (`fyers_model.py`, `zerodha_model.py`), market wrappers (`market_model.py`), and indicator math (`indicator_model.py`). Should be split: brokers under `brokers/`, indicators under `strategy/indicators/`.
- **Broker adapter is in `strategy/`.** `app/strategy/broker_adapters.py` should be `app/brokers/adapters.py` or `app/brokers/__init__.py` exporting a registry. It's a cross-cutting concern, not a strategy concern.
- **No `execution/` layer.** Today, alerts go straight from `alert_engine.py` to a Stoxxo webhook. For real multi-broker order routing you need an `execution/` module owning broker-specific order placement, replay-safe order state, and idempotency keys.
- **Scripts vs runtime mixed.** `pythonbackend/` root has audit scripts next to `main.py`. Move all non-runtime under `pythonbackend/tools/`.
- **No top-level `Makefile` / `pyproject.toml`** for reproducible dev setup. `.venv` is committed implicitly (visible in `ls`). Verify `.gitignore`.

### Target structure (proposed, **do not migrate now**)
```
pythonbackend/
├── app/
│   ├── api/                  # was app/routes/
│   ├── brokers/
│   │   ├── base.py           # BaseBrokerAdapter
│   │   ├── fyers/            # auth + adapter + REST client
│   │   ├── zerodha/
│   │   ├── hdfc_sky/
│   │   └── registry.py
│   ├── market_data/          # market_model + price calcs
│   ├── strategy/             # unchanged — engines stay together
│   ├── execution/            # NEW — order routing, idempotency, broker failover
│   ├── persistence/          # was db/
│   └── parity/               # was parity/
└── tools/                    # was scripts/ + loose audit_*.py
```
Migration must be **incremental and additive**. No big-bang rename.

---

## 8. Safe Implementation Roadmap (priority order)

1. **R4 — resolve duplicate `parity_diff.py` ownership** (pick one authoritative comparator; remove or clearly demote the other only with approval).
2. **Audit `StrikePricesTable.tsx` for engine-down / transport-error rendering paths** (no fallback values).
3. **Keep broker account/routing work read-only until LIVE execution is explicitly approved** — broker readiness is not order placement.
4. **Fyers/Zerodha adapter work must stay behind broker-specific adapter boundaries** — do not import broker auth into `StrategyRunner`.
5. **Introduce `app/brokers/` package additively** — re-export existing models so old import paths still work. Then migrate imports in a second pass.
6. **Stand up `app/execution/`** before true LIVE broker order routing goes live.
7. **Move loose audit/scratch scripts** into `tools/`.

Every step above ships independently. None of them touch Pine logic.

---

## 9. How to use this map

- **Future sessions:** read this file first. Do **not** re-walk the tree unless a folder listed here has changed.
- **When you edit a file:** if you add a new top-level folder or move a major module, update §2/§3 and the Mermaid in §4.
- **When you change Pine-touching code:** update §6 (parity risk register) and re-run `pythonbackend/parity/test_restart_parity.py`.
- **When you discover a new risk:** add it to §5 with severity (CRITICAL / HIGH / MED) and a fix owner.

Part I last verified against repo state: 2026-06-16; stale entries reconciled 2026-07-07 (Phase 11 — see §15.6 for residuals). Part II statuses current as of Phase 3 delivery (2026-07-07).

---
---

# PART II — ARCHITECTURAL CONTRACT (Phase 0 baseline, 2026-07-07)

> Scope: the approved architecture-modernization program (Phases 0, 1, 2, 3, 11).
> Runtime behavior is FROZEN for the duration of the program: no change to strategy
> behavior, signal timing, indicator outputs, Pine parity, replay outputs, DB schema,
> broker behavior, or API contracts. Every phase ships as one PR and must pass the
> verification harness in §17.3 before the next phase starts.

---

## 10. System Overview & Runtime Flow

### 10.1 Process model

One FastAPI process (`pythonbackend/main.py`, port 8000). Engines are in-process:
one `StrategyRunner` per index, held in a module-level registry
(`strategy_runner.py` bottom — moves to `app/runtime/` in Phase 3). SQLite (WAL) at
repo root is the single persistent store. The Next.js frontend (port 3000) is a
view-only renderer.

### 10.2 Startup sequence (verified against `main.py` lifespan, 2026-07-07)

1. `fyers_model.load_token()` (module import time)
2. `init_db()` — create tables, `PRAGMA journal_mode=WAL`
3. `ensure_manual_trades_table()`
4. LIVE-20 daily reset — `archive_prior_day_open_orders()` (DB-only)
5. `startup_recovery_scan()` — live-lifecycle in-flight order scan (fail-closed)
6. If selected mode is LIVE: `run_position_reconciliation()` (read-only)
7. `start_scheduler()` — auto start/strike scheduler (PAPER-only)
8. `start_poller()` — live order-status poller (self-gating on LIVE mode)
9. `log_startup_diagnostics()` — config/git/runtime parity snapshot
10. Routers mounted; `ApiAuthMiddleware` inside `CORSMiddleware` (order is load-bearing)

Every lifespan step is individually fail-open for app startup (never blocks boot)
and fail-closed for trading (a failed step leaves its gate blocking).

### 10.3 Engine lifecycle (per index)

`POST /strategy/start` → `start_runner(config)` → warmup/backfill
(`_backfill_strikes` → `bootstrap_from_series`) → `is_ready_for_market=True` →
two concurrent loops:

- **Candle loop** (`_run_loop`, 3-min grid) — sole authority for indicators,
  regime, signal generation. Fyers history REST, serialized by `_history_semaphore(1)`.
- **Tick loop** (`_tick_loop` → `_tick_update`, 1 Hz) — sole authority for
  execution controls: fixed SL/TGT, trailing, time exit, forced entry window.

`POST /strategy/stop` → cancel tick task → cancel main task → optional square-off →
runner removed from registry. Restart rehydrates P&L and (on crash) positions from
DB (`_sync_strike_state_from_db`).

### 10.4 Execution lifecycle

```
entry/exit decision (runner)
  → ExecutionService.execute_entry/execute_exit        [single dispatch point]
      → PAPER: PaperExecutionAdapter                    [no broker I/O]
      → LIVE:  _readiness_ok (live_readiness facts)     [fail-closed gates]
               → live_execution_service.submit           [order build + guards]
                   → adapter.place_order                 [ONLY call site: live_execution_service.py]
  → live_order_poller (LIVE, read-only)                 [ACK→FILLED, fill→trade→P&L bridge]
  → trade_state / db.models persistence
```

---

## 11. Ownership Map

Single owner per subsystem. Anything not listed here is owned by the module that
defines it; overlapping ownership is a contract violation.

| Subsystem | Owner (sole authority) | Consumers (read-only) |
|---|---|---|
| Broker order submission | `services/live_execution_service.py` (only `place_order` call site), dispatched exclusively via `services/execution_service.py` | — |
| Execution-mode routing (`selectedMode`) | `services/execution_orchestrator.py` | routes, runner, poller |
| LIVE entry/exit readiness | `services/live_readiness.py` (facts: `collect_runtime_readiness_facts`; verdict: `evaluate_live_readiness` / `evaluate_exit_readiness`) | `execution_service._readiness_ok` (consumes, never re-implements) |
| Broker capability | `services/broker_capability_authority.py` | `live_capability` routes |
| Broker account registry / roles | `services/broker_registry.py` | routes, adapters |
| Kill switch | `adapters/live_kill_switch.py` | orchestrator, execution services |
| Regime / T.MODE / T.TYPE | `strategy/regime_engine.py` — **currently violated by duplicate `_calc_*` copies in `strategy_runner.py`; consolidated in Phase 2** | runner, `strategy_routes` snapshot |
| Signal generation | `strategy/signal_engine.py` (`proc_signal`) | runner candle loop |
| Entry/exit conditions | `strategy/entry_engine.py` / `strategy/exit_engine.py` (FROZEN) | runner |
| Indicators (values) | `strategy/incremental_engine.py` + `strategy/indicators.py` | runner; UI displays only |
| Candle construction / straddle | `strategy/data_engine.py` | runner, replay |
| Fyers symbols | `data_engine.build_fyers_symbol()` | 42 call sites (R9) |
| Zerodha instrument resolution | `adapters/zerodha_resolver.py` | LTP, readiness, order build |
| Per-strike runtime state | `strategy/strike_state.py` | snapshot route |
| Trade lifecycle + persistence | `strategy/trade_state.py` + `db/models.py` (FROZEN) | routes |
| Manual/QTP trades | `routes/manual_trade_routes.py` + `db/manual_models.py` (PAPER-only, isolated from auto strategy state) | `OngoingTradesTable` |
| MTM evaluation + scope state | `StrategyRunner` (`_evaluate_mtm`, `_mtm_*`) — extraction to `MtmSupervisor` deferred (Phase 4, not yet approved) | `routes/mtm_routes.py` reads |
| Day-open acquisition | `StrategyRunner` anchor methods — extraction to `DayOpenService` deferred (Phase 5, not yet approved) | snapshot fields `dayOpen*` |
| Runner registry (engine instances) | `app/runtime/registry.py` (leaf; lifecycle injected by strategy_runner at import time) — Phase 3 | services (direct), routes (via strategy_runner compat delegates) |
| Strategy config | `strategy/config.py` (`StrategyConfig.load_from_disk/save_to_disk`) | all |
| Auth / token state | Fyers: `models/fyers_model.py`; Zerodha: broker registry | `/auth/status` is the sole connection truth for the UI |
| Frontend strike table data | `GET /api/v1/strategy/table-snapshot` (single-sourced) | `StrikePricesTable.tsx` (pure renderer) |

**Readiness domain disambiguation** (the word "readiness" appears in 7 modules —
these are *different domains*, not duplicates):
`live_readiness` = LIVE order gate (authoritative for order submission) ·
`broker_registry.get_readiness` = account/role wiring status ·
`broker_capability_authority` = broker API capability probe ·
`zerodha_resolver.resolver_readiness` = instrument-master file health ·
`m2_preflight.readiness_report` = static-IP/M2 proof ·
route-level `*_readiness` endpoints = read-only aggregation for the UI.

---

## 12. Architectural Invariants (binding)

Status is as-verified on 2026-07-07. Phases may only move a ✗ to ✓, never the reverse.

| # | Invariant | Status | Evidence / enforcement |
|---|---|---|---|
| I1 | `ExecutionService` is the only broker execution boundary; the only `adapter.place_order()` call site is `live_execution_service.py` | ✓ | grep-proof in §15.4; re-proven every phase |
| I2 | `selectedMode` (execution_orchestrator) is the routing authority | ✓ | LIVE-16 |
| I3 | `effectiveMode` is informational only — never used for routing | ✓ | LIVE-16 |
| I4 | `RegimeEngine` is the only authority for regime/mode/trade-type | ✓ (Phase 2, 2026-07-07) | runner `_calc_*` are thin delegates; equivalence proven byte-identical (`tests/test_regime_single_source.py`); replay hashes unchanged |
| I5 | `SignalEngine` is the only signal-generation authority | ✓ | candle loop only |
| I6 | No duplicated business logic (one rule, one home) | ✓ (Phase 2) | §15.2 register resolved |
| I7 | `StrategyRunner` orchestrates; business logic lives in engines/services | partial | decomposition = Phases 4–7 (not yet approved) |
| I8 | Day-open acquisition writes only `day_open*` metadata — never active-trade fields (LIVE-21 immutability) | ✓ | CLAUDE.md §13.5; tests |
| I9 | One readiness implementation per domain (§11 disambiguation) | ✓ | `_readiness_ok` delegates |
| I10 | One runtime-state authority per concern; no new module-level mutable singletons | ✓ for the runner registry (Phase 3): `app/runtime/registry.py` is the sole engine-instance authority; strategy_runner keeps compat delegates + injected lifecycle. Remaining singletons (execution_orchestrator `_rt`, broker_registry) = later phases | `tests/test_runtime_registry.py` (leaf-ness proof) |
| I11 | One broker-capability authority | ✓ | `broker_capability_authority.py` |
| I12 | One persistence owner per entity: trades/state → `db/models.py`, manual → `db/manual_models.py`, live orders → `db/live_models.py` | ✓ | — |
| I13 | No NEW import cycles and no NEW layering violations | ✓ (ratchet) | `tools/arch_audit.py --check` gate |
| I14 | Candle/tick authority split (indicators=candle, execution controls=tick) | ✓ | CLAUDE.md Live Data Health |
| I15 | Frontend computes no strategy state; strike table single-sourced from table-snapshot | ✓ | Architecture Law #1 |

---

## 13. Dependency Rules

### 13.1 Layers

`main` → `routes` → `services` → (`adapters`, `strategy`) → (`models`, `db`, `config`)
plus side layers: `replay`/`parity` (offline, may read `strategy`), `middleware`,
`ai_analysis`, and (Phase 3) `runtime` — a leaf layer holding the runner registry.

### 13.2 Target matrix (strict — where we are going)

| From \ may import | routes | services | adapters | strategy | models | db | config | runtime |
|---|---|---|---|---|---|---|---|---|
| main | ✓ | ✓ | — | — | ✓ | ✓ | ✓ | ✓ |
| routes | — | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ |
| services | ✗ | ✓ | ✓ | ✗* | ✓ | ✓ | ✓ | ✓ |
| adapters | ✗ | ✗* | ✓ | ✗* | ✓ | ✓ | ✓ | ✓ |
| strategy | ✗ | ✗* | ✗* | ✓ | ✓ | ✓ | ✓ | ✓ |
| models | ✗ | ✗* | ✗ | ✗* | ✓ | ✓ | ✓ | — |
| db | ✗ | ✗* | ✗ | ✗* | ✗ | ✓ | ✓ | — |
| runtime | ✗ | ✗ | ✗ | ✗ | ✗ | ✓ | ✓ | ✓ |

`✗*` = currently violated (grandfathered — see 13.3). `runtime` must stay a leaf:
if it imports upward the Phase 3 cycle-break is undone.

### 13.3 Grandfathered debt (allowed today, ratcheted down)

The regression gate (`tools/arch_audit.py --check` vs `tools/arch_baseline.json`)
fails only on NEW cycles/violations, so this debt does not block work but cannot grow.

**Resolved by Phase 3 (2026-07-07)** — baseline ratcheted accordingly:
- ~~12-module cycle~~ (strategy_runner + live-lifecycle + adapters) — DISSOLVED.
  `strategy_runner`, `auto_schedule`, `live_risk_enforcement` are now cycle-free;
  services reach runner state only via `app/runtime/registry.py` (leaf, with
  injected lifecycle). The structural-containment invariant (runner ↮
  live-lifecycle) now holds at the dependency-graph level, not just at import time.
- ~~3-module cycle~~ `fyers_model ↔ broker_registry ↔ db/models` — broken via
  `db/audit.py` (operational-event sink; fyers_model imports the leaf).
- ~~2-module cycle~~ `db/database ↔ db/live_models` — broken via `db/live_schema.py`
  (LIVE DDL leaf; init_db imports it).

**Remaining (registered debt):**
- 6-module service SCC: `execution_orchestrator ↔ execution_service ↔
  live_preparation ↔ live_readiness ↔ m2_preflight ↔ m2_proof` — mutual
  service-layer concerns (mode routing ↔ readiness facts ↔ M2 proof; the
  live_readiness → execution_service edge is an intentional reflective
  capability proof). Later phase, not yet approved.
- 3-module adapter SCC: `zerodha_live_adapter ↔ live_kill_switch ↔
  live_execution_service`. Later phase.
- `db/models`, `db/manual_models` → `app/services/broker_registry` (BA-3
  ownership stamping inside save paths). Later phase.
- `services/strike_selection_master` → `routes/auto_strike_routes` (service
  importing a route). **Phase 8 (not yet approved).**

### 13.4 Always illegal (no grandfathering)

- Any module importing `main`.
- `db/*` importing `app/*` beyond the grandfathered two.
- `strategy_runner` importing the live-lifecycle layer at module top level (structural containment; today's deferred imports are the grandfathered ceiling).
- Routes importing other routes.
- Frontend computing indicators/strategy state.
- Any new `place_order` call site (I1).

### 13.5 Enforcement

`cd pythonbackend && python3 tools/arch_audit.py --check` — run in every phase PR.
After a phase removes debt: `--write-baseline` in the same PR to ratchet down.

---

## 14. Module Responsibilities (must-never register)

| Module / layer | Purpose | Must NEVER |
|---|---|---|
| `routes/*` | HTTP I/O: validate, call services, map DTOs | own business rules; call brokers directly; compute strategy values beyond display assembly (snapshot assembly moves out in Phase 8) |
| `services/execution_service.py` | Single order dispatch (PAPER/LIVE) | re-implement readiness rules; bypass kill switch/risk gates |
| `services/live_execution_service.py` | LIVE order build + submit | be called by anything but `ExecutionService` |
| `services/execution_orchestrator.py` | Mode selection + runtime facts | place orders |
| `services/live_readiness.py` | Readiness facts + verdicts | submit orders; mutate runner state |
| `adapters/*` | Broker-specific I/O behind interfaces | import strategy logic; make routing decisions |
| `strategy/strategy_runner.py` | Orchestrate loops, delegate to engines | grow new business logic (extract instead); import live-lifecycle at top level |
| `strategy/{entry,exit}_engine.py` | Pine-parity conditions (FROZEN) | be edited without explicit user instruction |
| `strategy/regime_engine.py` | Sole regime/mode/ttype authority (post-Phase 2) | — |
| `strategy/data_engine.py` | Candles, straddle build, Fyers symbols | trade decisions |
| `app/runtime/*` | Leaf runtime-state layer (runner registry) | import from routes/services/adapters/strategy/models — it must stay a leaf or the Phase 3 cycle-break is undone |
| `db/live_schema.py` | LIVE DDL single source (leaf) | import from db.database/db.live_models (they import IT) |
| `db/audit.py` | Operational-event sink (leaf over db.database) | import app services or models |
| `db/*` | Persistence only | import app services (grandfathered exceptions aside); own business rules |
| `parity/*`, `replay/*` | Offline ground truth / replay | be imported by runtime request paths |
| `tools/*` | Dev/audit tooling | be imported by app code |
| frontend components | Render API responses | compute strategy state; hardcode strikes; substitute wall-clock for data timestamps |

---

## 15. Phase 0 Baseline Audit (2026-07-07)

All numbers from `tools/arch_audit.py` and the baseline test run on branch
`feature/arch-phase-0-baseline` (parent: `main` @ `9b88c41`).

### 15.1 Graph metrics

- 147 backend modules, 536 import edges.
- Cycles (incl. deferred edges): 12-module SCC, 3-module SCC, 2-module SCC (§13.3).
- Layering violations outside the allowed matrix: 5 (§13.3).
- Top fan-in: `strategy/types` (35), `app.config`, `db.database`, `strategy/constants` (17 each).
- Top fan-out: `main` (34), `strategy_runner` (28), `strategy_routes` (18).
- `strategy_runner.py`: 5,820 lines; largest methods `_tick_update` 653, `_backfill_strikes` 462, `_update_strike_data` 454, `_process_bar` 453, `_sync_strike_state_from_db` 290.

### 15.2 Duplicate-business-logic register

**RESOLVED (Phase 2, 2026-07-07).** The three duplicated Pine rules
(`calcRegime()`/`getMode()`/`calcTType()`) now have exactly one implementation
each in `regime_engine.py`; the runner's `_calc_*` methods are thin boundary
adapters (None→0 coercion + enum→str only — see their docstrings for why the
coercion must stay). Equivalence proof: `tests/test_regime_single_source.py`
keeps the legacy implementations verbatim as a reference and sweeps every
branch boundary; a structural guard asserts the delegation remains. If that
test ever fails, regime_engine and legacy behavior have diverged — that is a
Pine-parity event: reconcile against `docs/pinescript_row.pine`, never patch
the test.

### 15.3 Dead-code register

- `classify_*` dead imports (above) — removed in Phase 2.
- `fetch_option_ltp_dhan` + dhan/hdfc strings in `services/option_ltp.py` (HDFC removed 2026-06-11) — Phase 9 (not yet approved).
- 11 loose `audit_*/test_*/verify_*.py` at `pythonbackend/` root — declared non-runtime; relocation deferred (Phase 9).

### 15.4 Execution-authority proof (I1)

`grep -rn "place_order(" app/` → the only invocation is
`app/services/live_execution_service.py:155` (`await adapter.place_order(order)`).
All other hits are definitions, docstrings, or the PAPER adapter's guard raise.
Re-run and restate this proof in every phase's verification report.

### 15.5 Test baseline

- Phase 0 baseline: **1140 passed, 1 failed, 3 subtests passed** (~62s). After Phases 1–3: **1150 passed** (new: db-pragma, regime-equivalence, runtime-registry tests), same single pre-existing failure.
- The single failure is PRE-EXISTING on `main` and data-dependent, not code-dependent:
  `tests/characterization/test_api_contracts.py::test_api_contract[strategy_status-/api/v1/strategy/status]` —
  stored snapshot (captured at LIVE-16, `c7180e7`) records `config.strikes[].price`
  as `int`; the live config file now holds float prices, so the derived shape says
  `float`. The characterization shape is derived from *values*, so this flips with
  saved config data. Fix (recapture or normalize price typing) needs its own
  decision — NOT silently fixed in any modernization phase.
- Environment note: run on a scratch venv (Python 3.12.1, Intel mac). The committed
  root `.venv` contains arm64 wheels and cannot run tests on this machine. Broker
  SDKs (`fyers-apiv3`, `kiteconnect`) pin a source-only `cryptography`; install
  with `--no-deps` + binary `cryptography` for local test runs.
- Replay/restart parity: not exercised in Phase 0 (docs-only; no engine files
  touched — nothing to certify against). Phase 2 must run the full battery.

### 15.6 Part I staleness register (reconciled in Phase 11 — residuals noted)

- ✅ `app/models/auth_model.py`, `app/models/hdfc_sky_model.py`, `app/strategy/symbol_generator.py` removed from the §2 listing (they no longer exist on disk).
- ⚠ Residual: §2 remains a partial map — post-LIVE-13 additions (`app/services/` 27 modules, `app/replay/`, `db/live_models.py`, `db/manual_models.py`, ~14 route modules, and the Phase 3 `app/runtime/`, `db/live_schema.py`, `db/audit.py`) are documented in Part II §11/§14 rather than duplicated into the Part I tree listing.
- ✅ §4 Mermaid: HDFC Sky removed (broker removed 2026-06-11).
- ⚠ R4 (duplicate `parity_diff.py`) STILL OPEN: `app/strategy/parity_diff.py` and `parity/parity_diff.py` both exist. Needs an ownership decision (not in the approved phases).

---

## 16. Extension Guide

- **New broker**: implement the adapter interface in `app/adapters/`; register in `broker_registry`; capability via `broker_capability_authority`. Never import the adapter from strategy code; `ExecutionService` reaches it through the LIVE service only.
- **New index/strategy instance**: `StrategyConfig` + registry `start_runner()`. No new module globals.
- **New indicator**: `strategy/indicators.py` (+ `incremental_engine` recursive state + `reference_pine.py` ground truth + parity certs). Never in the frontend or routes.
- **New readiness check**: add a fact to `live_readiness.collect_runtime_readiness_facts` and gate it in `evaluate_live_readiness`. Never add a second gate inside `ExecutionService` or a route.
- **New route**: new module under `app/routes/`, mounted in `main.py`; thin controller only.
- **New execution mode**: extend `execution_orchestrator` routing; `ExecutionService` remains the single dispatch point.

## 17. Refactoring Rules & Program Log

### 17.1 Rules for every contributor

1. No duplicate business logic — consult §11 before writing a rule anywhere.
2. No bypassing ownership — consumers read owners' outputs, never re-derive.
3. No new hidden globals — new shared state goes to the `runtime` layer (post-Phase 3).
4. No new import cycles or layering violations — `tools/arch_audit.py --check` must pass.
5. No direct broker calls outside adapters; no `place_order` outside `live_execution_service`.
6. Frozen files (CLAUDE.md §16) require explicit user instruction.
7. Engine-touching changes require replay cert + restart parity + warmup verification.

### 17.2 Approved program

| Phase | Scope | Status |
|---|---|---|
| 0 | This contract + baseline + `tools/arch_audit.py` gate | ✅ delivered 2026-07-07 (`cc3e9dc`) |
| 1 | DB robustness (`busy_timeout=5000`, `synchronous=NORMAL`) + `main.py` startup hygiene (`_startup_step`, ROUTERS list; route table proven identical — 98 routes) | ✅ delivered (`4717d20`) |
| 2 | Regime/mode/ttype single source (runner delegates to `regime_engine`) | ✅ delivered (`8cad485`; +prereq log-guard fix `15158f6`) — replay hashes identical (1500 bars), restart parity PASSED |
| 3 | `app/runtime/registry.py` — dissolved all 3 baseline cycles; supporting leaves `db/live_schema.py`, `db/audit.py`, `market_session.is_market_day` | ✅ delivered (`66411c9`) — replay hashes identical, restart parity PASSED, baseline ratcheted |
| 11 | Finalize this contract post-refactor; reconcile §15.6 | ✅ this update |
| 4–10 | Runner decomposition, thin routes, dead code, frontend polling | NOT approved — do not start |

Certification note: replay-hash identity for Phases 2–3 was established with a
sandboxed PAPER-mode harness (DATA_DIR + DB_PATH redirected; selectedMode=PAPER
so entries actually execute). Two consecutive pre-change runs were proven
byte-identical before trusting before/after comparisons. The hashes in
FINAL_PARITY_REPORT.md predate Sessions 15/17 and no longer match current
main — treat before/after identity on the same tree as the binding gate.

### 17.3 Per-phase verification harness

1. `python3 tools/arch_audit.py --check` — no new cycles/violations (I13).
2. Execution-authority grep proof (I1) restated in the PR.
3. `pytest tests/` — no regressions vs §15.5 baseline (1140 pass / 1 known pre-existing fail).
4. Engine-touching phases only: 4 golden-scenario SHA-256 replay cert + `python -m parity.test_restart_parity` + `tv_parity_diff` zero-FAIL where indicators are in blast radius.
5. PR includes: blast radius, before/after architecture, dependency-graph delta, rollback plan (single-commit revert), and the §12 invariant table with statuses.

---

## 18. Execution ownership & broker-truth (LIVE-24)

Additive to the LIVE execution model. Full detail: `pythonbackend/docs/EXECUTION.md`,
ADR-007 (execution ownership), ADR-008 (broker truth).

- **One execution identity.** `execution_id` (uuid) is minted ONCE in
  `ExecutionService._live_entry` and threaded across `trades`, both `live_orders`
  legs, `broker_fills`, and the `execution_events` timeline. Exit reads it back;
  never regenerates. The only other mint is broker-truth recovery
  (`source=BROKER_TRUTH_RECOVERY`).
- **Position proxy = the trades row** (execution_id-keyed). No positions table.
- **Broker-ACK ownership (24A).** The trades row is created ONLY after BOTH legs
  ACKNOWLEDGED; ACK-then-trade-row-failure flattens + halts. No fills/position
  write precedes ACK.
- **Timeline.** New append-only `execution_events` table (separate from
  `live_order_events`); single idempotent writer `emit_execution_event`.
- **State machine (24G).** `app/services/execution_state.py` — pure transition map,
  mirrors the LIVE_ORDER pattern; not merged with it.
- **Validator (24D).** `execution_consistency_validator` — DETECT-ONLY post-ACK
  cross-record check; raises `ConsistencyError`, never cancels/closes.
- **Recovery (24F) + auto-unblock (24E).** `execution_truth_recovery` adopts broker
  truth for orphans (gated `LIVE_TRUTH_RECOVERY_ENABLED`); transient submit blocks
  (`403`/session/capability) auto-clear on broker-health recovery without replaying
  any order. Reconciliation stays detect-only.
- **PAPER byte-identical.** All LIVE-24 code lives on the LIVE side of the PAPER
  short-circuit; PAPER rows carry `execution_id=NULL`.
- **Schema deltas (additive/idempotent).** `trades.execution_id`,
  `live_orders.execution_id`, `broker_fills.execution_id`, new `execution_events`
  table, plus execution_id indexes. Tests:
  `tests/test_live24_execution_consistency.py`.

---

## 19. Market-open entry ownership (LIVE-25)

`app/strategy/market_open_entry_service.py` — `MarketOpenEntryService` is the SOLE
owner of the ignore_logic / market-open entry workflow (extracted from
`TickProcessor._tick_update`, which had accumulated the LIVE-21/22 exceptions).
Full rule: CLAUDE.md §13.6.

- **Single responsibility**: once `start_time` (parsed incl. seconds) is reached and
  the checkbox is on, execute the market-open straddle as soon as both legs have a
  valid current-session tick, then hand off to `runner._execute_entry` →
  ExecutionService (single execution boundary, unchanged).
- **Bounded wait**: `MARKET_OPEN_TICK_WAIT_SEC=120` replaces the 7s window
  (`TIMED_ENTRY_WINDOW_SECONDS` removed — no dual pipelines). Expiry is loud and
  one-shot (`forced_entry_used=True` + `MARKET_OPEN_ENTRY_DECISION` record).
- **TickProcessor** keeps tick ingestion, freshness gates, session-tick validity
  capture (shared with day-open) — and only delegates.
- **Entry price**: live CE+PE at execution (operator-approved 2026-07-10); broker
  fill still locks the real LIVE price via the poller.
- **Unchanged**: normal signal entries, exits, replay (cert byte-identical
  before/after), restart parity, day-open anchors, frozen `entry_engine`.
- **Tests**: `tests/test_market_open_entry_service.py` (12).
