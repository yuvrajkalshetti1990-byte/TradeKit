# StrategyRunner Ownership Map (SPEC-0B) — prerequisite for SPEC-1/SPEC-2

Source: `pythonbackend/app/strategy/strategy_runner.py` (5,618 LOC). 62 methods (top-level; excludes nested closures like `_on_ws_message`, `_f`, `_tt_today`, `_ltt_date_today`). Classified by authority, state mutated, and which characterization test currently covers the behavior. **No frozen file edited to produce this.**

## Authority/Module groupings (proposed SPEC-2 split boundaries)

### A. Candle loop — signal/regime/decision authority → `loops/candle_loop.py`
| Method | Line | Mutates | Char. coverage |
|--------|------|---------|----------------|
| `_run_loop` | 633 | orchestration | (live path; indirectly) |
| `_process_bar` | 795 | lSig, lSigLong, indicators, trades | decisions(9)/indicators(10) via backfill twin |
| `_build_bar_data` | 1250 | — (read) | indicators(10) |
| `_backfill_strikes` | 2662 | indicators, banked, trades (replay) | **driven by replay_session — 2,4,8,9,10** |
| `_update_strike_data` | 3167 | strike OHLC, day_open, tick_high/low | strike_state(4)/day_open(5) |
| `_calc_regime_str` / `_calc_mode_str` / `_calc_trade_type` / `_resolve_use_strict` | 4283-4341 | — (derive) | indicators(10)/decisions(9) |

### B. Tick loop — execution-control authority → `loops/tick_loop.py`
| Method | Line | Mutates | Coverage |
|--------|------|---------|----------|
| `_tick_loop` | 1623 | strike.close/ce/pe, tick_high/low | NOT covered (tick path not driven offline) |
| `_tick_update` | 1931 | day_open(0915 provisional), forced entry | NOT covered → **stale-day-open (Task 11) target** |
| `_tick_age`/`_sym_tick_fresh`/`_strike_tick_fresh`/`tick_feed_status`/`_tick_feed_watchdog`/`_safe_enqueue` | 1421-1605 | freshness state | NOT covered |
| `_acquire_broker_option_open` / `_finalized_0915_candle` / `_acquire_session_open_anchor` | 1717-5379 | day_open anchor | partial (day_open Task 5) |

### C. Entry/exit execution — SHARED primitives (SPEC-1 P&L target) → `pnl/` + execution
| Method | Line | Mutates | Coverage |
|--------|------|---------|----------|
| `_execute_entry` | 3699 | active_trades, ep/epLong, forced_entry_used | **decisions(9), pnl(2)** |
| `_execute_exit` | 3851 | banked (Session-17 line), realized_pnl, trade close | **pnl(2), invariants(8), decisions(9)** |
| `_entry_blocked_by_time_exit` | 3824 | — (guard) | (live) |
| `book_trade` / `close_strategy_trade_by_id` / `_square_off_all` | 4666-4341 | trade close, banked | partial |
| `_calculate_slippage` | 5474 | — | — |

### D. P&L / banked seeding / rehydration → `rehydration.py` + `pnl/banked.py`
| Method | Line | Mutates | Coverage |
|--------|------|---------|----------|
| `_sync_strike_state_from_db` | 3912 | daily/account realized, per-strike banked | **rehydration(7)** — found `source=="LIVE"` filter |
| `_reconcile_paper_active_trades_on_recovery` | 4204 | active trades on crash | NOT covered (needs LIVE trades) |
| `_persist_bootstrap_strike_state` | 3126 | DB strike_state | strike_state(4) indirectly |
| `reset_state` / `day_reset` | 324/4805 | full reset | — |

### E. Snapshot/status → `snapshot/builder.py`
| Method | Line | Coverage |
|--------|------|----------|
| `get_status` | 4440 | TestClient contract (Task 13 — pending) |
| (table-snapshot dict-builder lives in `strategy_routes.py:get_table_snapshot`, NOT here) | — | Task 3/13 (pending) |

### F. MTM → (out of SPEC-1/2 scope; own module)
`_evaluate_mtm` (5211), `_mtm_squareoff_strategy_single` (4877), `_mtm_squareoff_scope` (5107), `_refresh_mtm_manual_cache` (4825), `_compute_manual_floating` (4840), `_check_price_reliable` (4857). Coverage: existing `test_mtm_*` suites (not characterization).

### G. Risk / gates
`_evaluate_row_risk_controls` (2577), `_check_risk_limits` (5501), `_global_trading_blocked` (1514), `_trading_frozen_for` (1521). Coverage: existing risk tests.

### H. Lifecycle / WS / config (infra)
`start` (357), `stop` (596), `_startup_routine` (548), `_self_halt_cleanup` (763), `_start_ws`/`_stop_ws` (1299/1406), `_log_startup_timing` (344), `hot_reload_config` (4491), `_validate_config_scope_fingerprint` (3654), `_get_strike_config` (4276), `_is_market_hours` (4430), `capture_drift` (5537). Coverage: none / infra.

## Key findings for SPEC-1/SPEC-2
1. **Two decision-orchestration sites**: live `_process_bar` (~1005-1151) and backfill `_backfill_strikes` (~2995). They share `can_enter_*`/`_execute_entry` primitives. SPEC-1 (P&L consolidation) targets the SHARED primitives — validly covered. SPEC-2 (split) must preserve BOTH orchestrations. This duplication is itself an audit finding.
2. **`_execute_exit` (3851)** holds the Session-17 `banked +=` line — a SPEC-1 consolidation target; covered by pnl(2)/invariants(8).
3. **Uncovered before SPEC-1**: the tick path (`_tick_loop`/`_tick_update`), crash-recovery active-trade reconciliation, and the live (non-backfill) decision orchestration. SPEC-1 touches none of these directly, but SPEC-2 (split) will — they need coverage before SPEC-2.
