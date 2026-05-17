# tradingUi-main 2 — Architecture Map (Folder-Level)

> **Purpose.** Single, persistent navigation map for this repo. Future sessions read this **first** before re-scanning the tree. Update this file when folders move, not on every code change.
>
> **Authoritative sources:** `pythonbackend/docs/pinescript_row.pine` (Pine baseline) and `pythonbackend/parity/reference_pine.py` (Pine-parity ground truth in Python). If Python diverges, Python changes.
>
> **Snapshot contract:** Frontend consumes one endpoint only — `GET /api/v1/strategy/table-snapshot`. No fallback, no derivation. (See "Critical Risks" — current route registration is broken.)

---

## 1. Top-Level Layout

```
tradingUi-main 2/
├── pythonbackend/          # FastAPI engine, Pine-parity strategy core, parity tooling
├── trading-ui/             # Next.js 15 frontend (view-only renderer)
├── data/                   # Repo-root data dir (empty placeholder)
├── strategy_data.db        # SQLite — engine state + trades (8 MB at scan time)
├── .claude/agents/         # Repo-local agent prompts (pine-script-analyst, etc.)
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
│   ├── models/                   # Broker + market + indicator wrappers
│   │   ├── auth_model.py         # HDFC Sky auth flow
│   │   ├── fyers_model.py        # Fyers token + REST client
│   │   ├── hdfc_sky_model.py     # HDFC Sky REST client
│   │   ├── zerodha_model.py      # Zerodha (Kite) token plumbing
│   │   ├── market_model.py       # is_market_open, fetch_nifty_* helpers
│   │   ├── indicator_model.py    # ⚠ MISSING ON DISK — only .pyc exists (see Risks)
│   │   └── price_calculator.py   # ⚠ MISSING ON DISK — only .pyc exists (see Risks)
│   ├── routes/
│   │   ├── api_routes.py         # /api/v1/market/* + /api/v1/auth/status
│   │   ├── auth_routes.py        # /auth/* — Fyers, Zerodha, HDFC OAuth
│   │   └── strategy_routes.py    # /api/v1/strategy/* — engine control + snapshot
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
│       ├── symbol_generator.py   # Strike → option symbol generation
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

## 3. Frontend — `trading-ui/` (Next.js 15 App Router)

```
trading-ui/
├── app/
│   ├── page.tsx                  # Home — dashboard tabs (dashboard|charts|history|validation)
│   ├── layout.tsx                # Root layout
│   ├── settings/page.tsx         # Settings UI
│   ├── trades/page.tsx           # Trade history view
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
        HD[HDFC Sky]
    end

    subgraph BACKEND["pythonbackend/"]
        AUTH["app/models/*_model.py<br/>(auth tokens)"]
        BA["app/strategy/broker_adapters.py<br/>BaseBrokerAdapter +<br/>HDFCSky/Zerodha/Fyers"]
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
        DB[("strategy_data.db<br/>(SQLite via db/models.py)")]
    end

    subgraph FRONTEND["trading-ui/"]
        FX["app/page.tsx + tabs"]
        SPT["components/<br/>StrikePricesTable.tsx<br/>(view-only)"]
        OT["OngoingTradesTable<br/>PinePnLTable<br/>ValidationDashboard"]
        SO["StartupOrchestrator"]
        FP["app/api/market/* proxy"]
    end

    PINE[/"docs/pinescript_row.pine<br/>BASELINE"/]

    FY --> AUTH
    ZE --> AUTH
    HD --> AUTH
    AUTH --> BA
    BA --> DE --> IND --> REG --> SIG --> ENT --> STK --> TRD --> ALR
    RUN -.orchestrates.-> DE
    RUN -.orchestrates.-> SIG
    RUN -.orchestrates.-> ENT
    STK --> SNAP
    TRD --> DB
    DB --> SNAP
    VAL --> SNAP
    PINE -. parity ref .-> PAR
    PAR -. validates .-> IND
    PAR -. validates .-> SIG

    SNAP -- "JSON snapshot" --> SPT
    SNAP --> OT
    FX --> SO
    SO -. start/stop .-> RUN
    FP -- "proxy" --> SNAP
```

---

## 5. Critical Risks (read before touching anything)

### R1 — Source files referenced but missing on disk (CRITICAL)
`app/models/indicator_model.py` and `app/models/price_calculator.py` do **not exist** as source, but their compiled bytecode lives in `app/models/__pycache__/`. `main.py:13` imports `from app.models.indicator_model import calc_rsi, calc_roc, calc_dmi_adx, calc_chop`. Several engine modules import it too. The engine currently runs on **orphaned bytecode**. A clean `find . -name __pycache__ -exec rm -rf` will brick the system. A fresh `git clone` cannot start. **Restore source from git history before any other work.**

### R2 — Table-snapshot route path is double-prefixed (HIGH)
`strategy_routes.py` declares `router = APIRouter(prefix="/api/v1/strategy")`. `main.py:53` mounts it with no extra prefix. The route is defined as `@router.get("/v1/strategy/table-snapshot")` — final URL = `/api/v1/strategy/v1/strategy/table-snapshot`. Frontend (`StrikePricesTable.tsx:423`) calls `/api/v1/strategy/table-snapshot`. Either the route works only because something else is serving the URL the frontend hits, or the dashboard has been silently 404'ing on snapshot and falling back somewhere. Verify in logs **before** "fixing" — see also R3.

### R3 — `api_routes.py:228` explicitly redirects to `/v1/strategy/table-snapshot`
A 410-style message says `"REMOVED: Use /v1/strategy/table-snapshot"` — the deprecation message references a path that doesn't actually exist either. Two route names in flight; pick one and hard-fail the other.

### R4 — Parity baseline files coexist
`pythonbackend/app/strategy/parity_diff.py` and `pythonbackend/parity/parity_diff.py` both exist. Confirm which is authoritative and delete the other (per global rule: no dual pipelines).

### R5 — Loose top-level scripts pollute repo root
`testbfile.py`, `replace_market_strikes.py`, `rewrite_strike_table.py` at repo root, plus ~10 `audit_*.py` and `test_*.py` at `pythonbackend/` root. None are wired into runtime. Move to `pythonbackend/scripts/` or `tools/`, or delete.

### R6 — SQLite as engine state store
`strategy_data.db` is 8 MB and lives in repo root. For multi-broker scaling this is a hard ceiling. Acceptable for now; flagged for the migration roadmap (see §7).

### R7 — Frontend has no engine-down rendering review yet
`StrikePricesTable.tsx` was not exhaustively audited in this pass. Project rule says it must render explicit OFFLINE state with no fallback. Needs a dedicated audit before broker work continues.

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

1. **R1 — restore missing source files** for `indicator_model.py` + `price_calculator.py` from git history. Without this, restart is broken.
2. **R2/R3 — collapse to one canonical snapshot route** and hard-fail the deprecated path with HTTP 410.
3. **R4 — delete the duplicate `parity_diff.py`** (pick one; remove the other).
4. **Audit `StrikePricesTable.tsx` for engine-down / transport-error rendering paths** (no fallback values).
5. **Fyers MCP integration in `broker_adapters.FyersAdapter`** — keep the adapter signature; do not refactor surrounding code.
6. **Introduce `app/brokers/` package additively** — re-export existing models so old import paths still work. Then migrate imports in a second pass.
7. **Stand up `app/execution/`** before second broker goes live.
8. **Move loose audit/scratch scripts** into `tools/`.

Every step above ships independently. None of them touch Pine logic.

---

## 9. How to use this map

- **Future sessions:** read this file first. Do **not** re-walk the tree unless a folder listed here has changed.
- **When you edit a file:** if you add a new top-level folder or move a major module, update §2/§3 and the Mermaid in §4.
- **When you change Pine-touching code:** update §6 (parity risk register) and re-run `pythonbackend/parity/test_restart_parity.py`.
- **When you discover a new risk:** add it to §5 with severity (CRITICAL / HIGH / MED) and a fix owner.

Last verified against repo state: 2026-05-15.
