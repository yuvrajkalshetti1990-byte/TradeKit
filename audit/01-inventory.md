# Phase 1 — Codebase Inventory & Bloat Audit

**Date:** 2026-07-03 | **Mode:** READ-ONLY | **Branch:** local-300

---

## 1. Architecture Map — Signal-to-Order Pipeline

```
Market Data (Fyers/Zerodha)
  │
  ├── REST candle fetch ──► data_engine.py (CE+PE → synthetic straddle)
  │                              │
  │                              ▼
  │                    incremental_engine.py (prev→next state)
  │                    indicators.py (RSI/EMA/ADX/CHOP/VWAP)
  │                    regime_engine.py (10-state classifier)
  │                    signal_engine.py (procSignal parity)
  │                              │
  ├── WS tick (1s) ─────────────┤
  │   _tick_update()            │
  │   CE/PE LTP → strike_state  ▼
  │                    entry_engine.py + exit_engine.py
  │                              │
  │                              ▼
  │                    strategy_runner.py (bar-by-bar + tick loop)
  │                              │
  │                              ▼
  │                    ExecutionService (PAPER/LIVE dispatch)
  │                              │
  │               ┌─────────────┴────────────────┐
  │               ▼                              ▼
  │     PaperExecutionAdapter            live_execution_service.py
  │     (ACTIVE — default)               (8-gate chain, DORMANT)
  │               │                              │
  │               ▼                              ▼
  │         trade_state.py              ZerodhaSendCapableAdapter
  │         db/models.py                (dry-run only, never sends)
  │               │
  ▼               ▼
strategy_routes.py  → GET /api/v1/strategy/table-snapshot
                              │
                              ▼
              trading-ui/ StrikePricesTable.tsx (view-only)
```

---

## 2. Core-Path Inventory (KEEP)

These files directly serve the signal→order pipeline. Do not touch without explicit approval and parity cert.

| File | Role |
|------|------|
| `pythonbackend/main.py` | FastAPI entry, router mounting, lifespan hooks |
| `app/strategy/strategy_runner.py` | Bar loop + tick loop orchestrator (FROZEN) |
| `app/strategy/data_engine.py` | CE+PE candle fetch, straddle build |
| `app/strategy/incremental_engine.py` | Recursive indicator state (FROZEN) |
| `app/strategy/indicators.py` | RMA/EMA/RSI/ROC/VWAP/VWMA/DMI/ADX/CHOP/ST |
| `app/strategy/signal_engine.py` | procSignal() Pine parity |
| `app/strategy/regime_engine.py` | 10-state regime classifier |
| `app/strategy/entry_engine.py` | Long/short entry conditions (FROZEN) |
| `app/strategy/exit_engine.py` | Exit priority ladder |
| `app/strategy/directional_state.py` | Bull/bear state machine |
| `app/strategy/strike_state.py` | Per-strike var lifetimes (S1..S5) |
| `app/strategy/trade_state.py` | Trade lifecycle + DB persistence |
| `app/strategy/symbol_generator.py` | Strike → Fyers option symbol |
| `app/strategy/config.py` | StrategyConfig load/save |
| `app/strategy/constants.py` | INDICATOR_LENGTH, EMA_LENGTH, ST_* |
| `app/strategy/types.py` | IndicatorSnapshot, RecursiveState, enums |
| `app/strategy/utils.py` | MARKET_TZ + session helpers |
| `app/models/fyers_model.py` | Fyers token + REST client |
| `app/models/indicator_model.py` | calc_rsi, calc_roc, calc_dmi_adx, calc_chop |
| `app/models/market_model.py` | is_market_open, fetch_nifty helpers |
| `app/models/price_calculator.py` | Price helpers |
| `app/models/market_session.py` | Session calendar helpers |
| `app/routes/strategy_routes.py` | /api/v1/strategy/* — engine control + snapshot |
| `app/routes/auth_routes.py` | /auth/* — Fyers + Zerodha OAuth |
| `app/routes/manual_trade_routes.py` | /api/v1/manual-trades/* |
| `app/routes/mtm_routes.py` | /api/v1/mtm/* |
| `app/routes/api_routes.py` | /api/v1/market/* (410 hard-fail on deprecated) |
| `app/services/broker_registry.py` | Broker accounts + readiness state |
| `app/services/execution_service.py` | PAPER/LIVE dispatch boundary |
| `app/adapters/paper_adapter.py` | PAPER execution adapter |
| `app/adapters/contracts.py` | OrderRequest/OrderResult contracts |
| `app/adapters/interfaces.py` | Adapter ABC |
| `app/adapters/models.py` | Adapter data models |
| `db/database.py` | aiosqlite init_db, get_db_connection |
| `db/models.py` | Trade/state/audit/snapshot persistence (FROZEN) |
| `db/manual_models.py` | Manual trades table |
| `parity/reference_pine.py` | Pine ground truth (DO NOT MODIFY) |
| `parity/parity_diff.py` | Cross-check util |
| `parity/test_restart_parity.py` | Restart-safety test |
| `docs/pinescript_row.pine` | Pine baseline 1207 lines (READ-ONLY) |
| `data/strategy_config_nifty.json` | S1-S5 strike prices |
| `trading-ui/app/page.tsx` | Dashboard + QTP popup |
| `trading-ui/components/StrikePricesTable.tsx` | Pure renderer |
| `trading-ui/components/StartupOrchestrator.tsx` | Engine boot |

**Live execution infrastructure (KEEP — dormant, not yet active):**

| File | Role |
|------|------|
| `app/services/live_execution_service.py` | 8-gate guarded submit |
| `app/services/live_readiness.py` | LIVE readiness gate |
| `app/services/live_lifecycle_runtime.py` | Startup recovery + recon |
| `app/services/live_risk_config.py` | Risk limit config store |
| `app/services/live_risk_enforcement.py` | Runtime risk gate |
| `app/services/live_order_poller.py` | Fill/trade bridge poller |
| `app/services/live_capability.py` | Operator arm switch |
| `app/services/m2_preflight.py` | IP + preflight proof |
| `app/adapters/zerodha_live_adapter.py` | Dry-run Zerodha adapter scaffold |
| `app/adapters/zerodha_resolver.py` | Instrument master resolver |
| `app/adapters/zerodha_auth.py` | Zerodha OAuth helper |
| `app/adapters/zerodha_dry_run.py` | Dry-run helpers |
| `app/adapters/live_kill_switch.py` | Default-block kill switch |
| `app/adapters/live_duplicate_guard.py` | Correlation idempotency |
| `app/adapters/live_order_ownership.py` | In-flight state guard |
| `app/adapters/live_reconciliation.py` | Position reconciliation |
| `app/adapters/live_squareoff.py` | Square-off helpers |
| `app/adapters/broker_rate_limit.py` | Token-bucket rate limiter |
| `app/adapters/zerodha_readonly.py` | Read-only Zerodha position/order queries |
| `app/models/zerodha_model.py` | Zerodha (Kite) token plumbing |
| `app/models/symbol_master.py` | Symbol master helpers |
| `db/live_models.py` | live_orders, live_order_events tables |
| `scripts/refresh_zerodha_instruments.py` | Instrument master refresh |
| `scripts/live_reconcile.py` | Manual recon script |

---

## 3. Bloat Inventory

| File/Module | Purpose (inferred) | Verdict | Evidence |
|---|---|---|---|
| `app/models/auth_model.py` | HDFC Sky auth flow | DELETE | main.py: "HDFC Sky removed (2026-06-11)"; no active router imports it |
| `app/strategy/broker_adapters.py` | Old BaseBrokerAdapter + HDFCSky/Zerodha/Fyers adapters | UNKNOWN | May still be PAPER adapter; OR superseded by `app/adapters/paper_adapter.py`. Need owner input — STOP gate |
| `app/strategy/parity_diff.py` | Parity comparator (dupe of `parity/parity_diff.py`) | DELETE (one copy) | ARCHITECTURE.md R4: "parity_diff.py coexists in two places — confirm which is authoritative" |
| `app/strategy/validation_engine.py` | Read-only telemetry aggregator | EXTRACT | Not in core signal path; feeds ValidationDashboard only |
| `app/strategy/stats_engine.py` | Performance/risk metrics | EXTRACT | Not in core signal path; optional telemetry |
| `app/strategy/alert_engine.py` | Stoxxo webhook formatter | KEEP | Active signal notification path; core to operator observability |
| `app/strategy/hashing.py` | Execution-hash determinism check | KEEP | Parity cert tooling; small, harmless |
| `app/strategy/schemas.py` | Pydantic response models (telemetry) | KEEP | Used by validation routes |
| `app/routes/ai_analysis_routes.py` | MCP AI analysis (default-disabled) | EXTRACT | Returns `{"status": "disabled"}` when MCP unavailable; inert but not core |
| `app/routes/backtest_routes.py` | Diagnostic one-day replay | EXTRACT | Read-only, not in live signal path; valuable tooling but not core |
| `app/routes/market_data_health_routes.py` | Data health checks | KEEP | Operator observability; feeds SystemHealthPanel |
| `app/routes/broker_readiness_routes.py` | Read-only broker readiness | KEEP | LIVE readiness gate |
| `app/routes/live_readiness_routes.py` | LIVE readiness endpoint | KEEP | Required before enabling LIVE |
| `app/routes/live_risk_routes.py` | Risk config CRUD | KEEP | LIVE-10B, single authority |
| `app/routes/live_capability_routes.py` | Operator arm switch | KEEP | Required for LIVE gate |
| `app/routes/live_execution_arm_routes.py` | ARM state endpoint | KEEP | Required for LIVE gate |
| `app/routes/live_execution_mode_routes.py` | SELECTED mode switch | KEEP | Required for PAPER/LIVE dispatch |
| `app/routes/broker_account_routes.py` | Account registry + routing | KEEP | Multi-broker scaffold |
| `app/routes/symbol_validate_routes.py` | Symbol validation | KEEP | Pre-trade symbol check |
| `app/routes/auto_strike_routes.py` | Auto-strike helpers | KEEP | Strike selection pipeline |
| `app/routes/symbol_master_health_routes.py` | Symbol master health | KEEP | Zerodha master refresh status |
| `app/routes/market_session_routes.py` | Market session status | KEEP | IST session calendar |
| `app/routes/market_quotes_routes.py` | Market quote helpers | KEEP | LTP preflight |
| `app/routes/system_info_routes.py` | System info | KEEP | Ops/debug |
| `app/routes/automation_routes.py` | Auto-schedule endpoints | KEEP | IST-aware auto-start scheduler |
| `app/services/auto_schedule.py` | Auto-start scheduler (IST) | KEEP | Required for unattended pre-market start |
| `app/ai_analysis/` | MCP client + analysis | EXTRACT | Feature-gated off; not in signal path |
| `app/middleware/api_auth.py` | API key auth middleware | KEEP | Security layer |
| `trading-ui/components/AITradingChat.tsx` | AI chat component | EXTRACT | MCP-backed, inert when disabled |
| `trading-ui/app/backtest/page.tsx` | Backtest lab UI | EXTRACT | Dev tooling, not operator runtime |
| `trading-ui/app/ai-analysis/page.tsx` | AI analysis UI | EXTRACT | Same |
| `testbfile.py` (repo root) | Scratch file | DELETE | Mentioned in ARCHITECTURE.md as "loose scratch" |
| `replace_market_strikes.py` (repo root) | Loose migration script | DELETE | ARCHITECTURE.md §2.1 flags it |
| `rewrite_strike_table.py` (repo root) | Loose migration script | DELETE | ARCHITECTURE.md §2.1 flags it |
| `pythonbackend/*.py` loose (audit_*.py, test_*.py, validate_engine.py, etc.) | One-off audit tools | EXTRACT to tools/ | ARCHITECTURE.md §2.1: "not runtime, keep out of import paths" |
| `tests/characterization/` (new in this branch) | Replay harness | KEEP | Defensive characterization tests |
| `trading-ui/components/TradingChart.tsx` | Chart panel | KEEP | Core operator UI |
| `trading-ui/components/BrokerRoutingSettings.tsx` | Broker routing UI | KEEP | Needed for LIVE setup |
| `trading-ui/components/SystemHealthPanel.tsx` | Health/status panel | KEEP | Operator observability |

---

## 4. Dependency Audit

| Package | Usage | Verdict |
|---------|-------|---------|
| `fyers-apiv3` | Fyers REST + WS client — market data (candles, LTP) | KEEP |
| `kiteconnect` | Zerodha KiteConnect — auth flow only today; order placement dry-run | KEEP |
| `fastapi` + `uvicorn` | Core HTTP server | KEEP |
| `aiosqlite` | Async SQLite DB | KEEP |
| `pydantic` | Request/response models | KEEP |
| `anthropic` / MCP client | AI analysis | EXTRACT with ai_analysis module |
| `pandas` | Used in parity/data_engine candle processing | KEEP |
| `numpy` | Indicator math | KEEP |

**No obvious heavyweight-dep-for-trivial-task issues.** The `anthropic` SDK import is guarded by `MCP_AVAILABLE` check so it does not impact core performance.

---

*Next: audit/02-gap-analysis.md*
