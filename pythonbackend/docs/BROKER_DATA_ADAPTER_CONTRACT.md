# Broker/Data Adapter Contract

> Status: **Phase 1 Complete — Contract definitions only. Zero runtime wiring.**
> Last updated: 2026-05-25 (Session 18)
> Owner: Yuvi (yuvrajkalshetti1990@gmail.com)

---

## Why This Contract Exists

The current system has Fyers-specific API calls embedded directly in `strategy_runner.py`,
`data_engine.py`, and `fyers_model.py`. This works for the live PAPER path but creates three
future problems:

1. **Backtesting** requires the same strategy logic to consume historical candles instead of
   live quotes — without changing `strategy_runner.py`.
2. **Zerodha/LIVE** requires a different data feed, symbol format, and order API — without
   forking the strategy.
3. **Testing** requires replay-safe deterministic inputs — impossible when strategy logic
   directly calls broker APIs.

The adapter boundary solves all three by defining clear contracts between:

```
Strategy Logic
    ↕
Adapter Contracts (interfaces.py)
    ↕
Concrete Implementations
(fyers_adapter.py | paper_adapter.py | zerodha_adapter.py | backtest_adapter.py)
    ↕
Broker APIs / Historical DB / CSV / Mock Sources
```

---

## Adapter Layer Diagram

```
┌─────────────────────────────────────────────────────┐
│                  Strategy Engine                     │
│   strategy_runner.py  ·  entry_engine.py            │
│   exit_engine.py  ·  regime_engine.py               │
│             (frozen — never broker-specific)         │
└─────────────┬───────────┬───────────┬───────────────┘
              │           │           │
    ┌─────────▼──┐ ┌──────▼──┐ ┌─────▼────────────┐
    │  Market    │ │ Hist.   │ │   Symbol         │
    │  Data      │ │ Data    │ │   Resolver       │
    │  Adapter   │ │ Adapter │ │   Adapter        │
    └─────────┬──┘ └──────┬──┘ └─────┬────────────┘
              │           │           │
    ┌─────────▼───────────▼───────────▼────────────┐
    │              Execution Adapter                │
    │  place_order / square_off / fills / cancel    │
    └─────────────────────┬─────────────────────────┘
                          │
    ┌─────────────────────▼─────────────────────────┐
    │       Position Reconciliation Adapter          │
    │  get_positions / get_margins / reconcile       │
    └───────────────────────────────────────────────┘
                          │
    ┌─────────────────────▼─────────────────────────┐
    │          Fill Model Adapter (BACKTEST only)    │
    │  compute_fill / compute_charges / describe     │
    └───────────────────────────────────────────────┘
```

---

## Contract Files

| File | Purpose |
|------|---------|
| `app/adapters/models.py` | Broker-neutral domain models (Quote, Candle, Fill, etc.) |
| `app/adapters/interfaces.py` | Abstract base classes for all 6 adapter contracts |
| `app/adapters/error_codes.py` | Standardized error code string constants |
| `app/adapters/fyers_adapter.py` | Fyers data adapter skeletons (Phase 2–3) |
| `app/adapters/paper_adapter.py` | Paper/Live/Backtest execution skeletons (Phase 4–6) |
| `app/adapters/symbol_resolver.py` | Symbol resolver skeletons (Phase 3, 5) |
| `app/adapters/cost_model.py` | Fill model implementations for backtest (Phase 5) |

**Not modified:** `app/strategy/broker_adapters.py` (legacy, dead code, imported by frozen
`strategy_runner.py` — leave in place until Phase 2 wiring is approved and tested).

---

## Mode Behavior Matrix

| Capability | PAPER | BACKTEST | LIVE | REPLAY_VALIDATION |
|---|---|---|---|---|
| Market data source | Fyers live WS + REST | Historical candles / DB | Broker live WS + REST | Recorded historical sequence |
| Execution | Synthetic paper fills | FillModelAdapter | Broker order API | Simulated |
| Fill price | `strike.close` at tick | Configured fill model | Broker-confirmed price | Configured fill model |
| Fill type | `FillType.PAPER` | `FillType.BACKTEST` | `FillType.BROKER` | `FillType.BACKTEST` |
| DB mutation | Allowed (paper tables) | Isolated only (no live tables) | Only after broker fill confirm | Isolated only |
| Broker order calls | **FORBIDDEN** | **FORBIDDEN** | Required + tracked | **FORBIDDEN** |
| Reconciliation | Not required | Not required | **MANDATORY at restart** | Not required |
| Symbol format | Fyers compact | Fyers or CSV-lookup | Broker-specific | Fyers or CSV |
| `execution_mode` value | `"PAPER"` | `"BACKTEST"` (future) | `"LIVE"` | `"REPLAY"` (future) |

---

## Safety Rules

### LIVE Safety

1. **No DB trade open unless broker order accepted.**
   `OrderResult.accepted=True` is required before writing any DB row.
   `OrderResult.order_id` must be populated and stored.

2. **No DB trade close unless broker fill confirmed.**
   `OrderStatus.status == "FILLED"` with `filled_qty == requested_qty` required
   before `close_trade()` is called. Partial fills must be tracked separately.

3. **No LTP-as-fill in LIVE.**
   `strike.close` (the PAPER fill price) must never be used as a LIVE fill price.
   LIVE fill price = `Fill.price` from broker fill ledger only.

4. **No fake square-off.**
   `square_off()` returning `accepted=False` must NOT write a DB trade close.
   `SQUAREOFF_FAILED` error must be surfaced to the operator.

5. **Restart requires reconciliation.**
   `LIVE_RECONCILIATION_REQUIRED` log (already in `strategy_runner._sync_strike_state_from_db`)
   must be enforced by calling `PositionReconciliationAdapter.reconcile()`.
   If `ReconciliationReport.has_critical=True`, new entries must be blocked.

6. **Partial fills must be represented.**
   `Fill.is_partial=True` must prevent position-full assumptions.
   Pending qty must be tracked via `get_order_status()` until fully filled or cancelled.

7. **Rejected/cancelled orders must not become filled trades.**
   `OrderStatus.status == "REJECTED"` → no DB row.
   `OrderStatus.status == "CANCELLED"` → no DB row if not partially filled.

### PAPER Safety

1. **No broker calls.**
   `PaperExecutionAdapter` must never call any broker REST or WS API.

2. **PAPER fills must be labeled.**
   `Fill.fill_type = FillType.PAPER` on every synthetic fill.

3. **Fill price is backend-owned LTP.**
   `strike.close` at the moment of `_tick_update()` — not frontend price,
   not entry_price snapshot, not cached value from previous tick.

4. **PAPER Book uses current backend LTP.**
   `strategy_runner.book_trade()` fetches current `strike.close` at call time.
   Frontend cannot pass a price for PAPER Book.

### BACKTEST Safety

1. **No live DB writes.**
   `BacktestExecutionAdapter` must use an isolated state object.
   It must never write to the `trades` table used by the live PAPER session.

2. **No broker calls.**
   Fill prices come from `FillModelAdapter.compute_fill()` only.

3. **Fill model must be explicit.**
   `BacktestFillConfig.fill_model` must be recorded in `BacktestRunResult`.
   Two runs with different fill models will produce different P&L — this is expected.

4. **Slippage and charges must be recorded.**
   Every run must record `BacktestFillConfig` so results are reproducible.

### REPLAY_VALIDATION Safety

1. **Isolated state.**
   Replay must not mutate live strategy state or live DB rows.

2. **Deterministic.**
   Same input candle sequence must produce the same output regardless of run order.

3. **Comparison target explicit.**
   Replay must declare what it is validating against:
   live DB trades, Pine export, or golden scenario SHA-256 hash.

---

## Method Contracts

### `MarketDataAdapter.get_quote(symbol)`

| Property | Spec |
|---|---|
| Input | `symbol: str` (broker-format, e.g. `"NSE:NIFTY2660523450CE"`) |
| Output | `Quote` with `reliable=False` for stale/missing |
| On missing symbol | Return `Quote(symbol=symbol, ltp=0.0, reliable=False)` — do not raise |
| Modes | PAPER, LIVE |
| Retry responsibility | Caller (strategy_runner tick loop retries on next tick) |
| Mutation | None |
| Timeout | < 2s |
| Idempotent | Yes |
| Fyers note | `vol_traded_today == 0` → `reliable=False` (WS subscription snapshot guard) |

### `HistoricalDataAdapter.get_candles(symbol, from_time, to_time, timeframe_minutes)`

| Property | Spec |
|---|---|
| Input | broker-format symbol, datetime range, timeframe in minutes |
| Output | `list[Candle]`, may include off-grid bars — caller must filter |
| On gap | Return available bars, log gap — do not raise |
| `Candle.finalized` | Always `True` for historical bars |
| On 429 exhaustion | Return `[]`, log `FYERS_429_EXHAUSTED` |
| Modes | PAPER (warmup), BACKTEST, REPLAY_VALIDATION |
| Mutation | None |
| Timeout | Controlled by `_history_semaphore`; each call holds for `api_time + 0.3s` |
| Idempotent | Yes |

### `SymbolResolverAdapter.resolve_option_symbol(index, strike, option_type, expiry_date)`

| Property | Spec |
|---|---|
| Input | index name, strike float, `"CE"`/`"PE"`, expiry `date` |
| Output | `ResolvedSymbol` with `validated=False` unless broker-confirmed |
| Weekly/monthly | Must call `get_expiry_type()` — never assume compact format for all expiries |
| On format error | Return `ResolvedSymbol(broker_symbol="")`, log — do not raise |
| Modes | All |
| Mutation | None |
| Idempotent | Yes |
| Fyers note | Monthly = last Thursday of month → `NSE:NIFTY26MAY23450CE`; weekly → `NSE:NIFTY2660523450CE`. -300 error means wrong format. |

### `ExecutionAdapter.place_order(order)`

| Property | Spec |
|---|---|
| Input | `OrderRequest` with symbol, side, qty, order_type, execution_mode |
| Output | `OrderResult` with `accepted`, `order_id`, `error_code` |
| PAPER | Synchronous synthetic fill. Returns `accepted=True` immediately. |
| LIVE | Broker API call. `accepted=True` only on broker acknowledgement. `order_id` required. |
| BACKTEST | Deterministic via `FillModelAdapter`. `accepted=True` with synthetic fill price. |
| On rejection | `accepted=False` with `error_code`. No DB mutation. |
| Idempotent | No (creates side effects) |
| Mutation | Yes (creates trade record or pending order) |

### `ExecutionAdapter.square_off(position_ref)`

| Property | Spec |
|---|---|
| Input | `position_ref: str` (trade_id for PAPER, broker position ID for LIVE) |
| Output | `OrderResult` |
| PAPER | Calls `book_trade(trade_id)`. Must update `strike.banked` and close DB row. |
| LIVE | Places broker market order. DB trade NOT closed until fill confirmed. `accepted=False` + `SQUAREOFF_FAILED` if broker rejects. |
| BACKTEST | Simulated close via `FillModelAdapter`. Isolated state. |
| LIVE fake close | **PROHIBITED** — see LIVE safety rules |
| Idempotent | No |
| Mutation | Yes |

### `ExecutionAdapter.get_order_status(order_id)`

| Property | Spec |
|---|---|
| Modes | LIVE only (PAPER fills are synchronous) |
| Output | `OrderStatus` with `status`, `filled_qty`, `pending_qty`, `avg_fill_price` |
| Partial fill | `filled_qty < requested_qty`, `status = "PARTIAL"`, `is_partial=True` on Fill |
| Timeout | < 3s |
| Idempotent | Yes |

### `ExecutionAdapter.get_fills(order_id=None)`

| Property | Spec |
|---|---|
| Modes | PAPER (from DB), LIVE (from broker), BACKTEST (from replay state) |
| `order_id=None` | Return all fills for session |
| `Fill.fill_type` | Must match mode: PAPER / BROKER / BACKTEST |
| `Fill.broker_trade_id` | Required for LIVE (empty for PAPER/BACKTEST) |
| Idempotent | Yes |

### `PositionReconciliationAdapter.reconcile(expected_positions)`

| Property | Spec |
|---|---|
| Input | `expected_positions: list[BrokerPosition]` from local DB/runtime |
| Output | `ReconciliationReport` |
| Severity mapping | CRITICAL: sign mismatch or local orphan. WARNING: qty drift or broker orphan. INFO: pnl drift. |
| `has_critical=True` | LIVE startup must block new entries until operator resolves |
| Must not | Auto-close or auto-open any positions |
| Idempotent | Yes |
| Timeout | < 10s |

---

## Error Taxonomy

### Market Data

| Code | Meaning | Action |
|---|---|---|
| `SYMBOL_NOT_FOUND` | Broker -300 rejection | Check symbol format (weekly vs monthly) first |
| `QUOTE_UNAVAILABLE` | No data from broker | Log, skip this tick |
| `STALE_QUOTE` | `vol_traded_today == 0` | Set `reliable=False`, do not enter |
| `WS_DISCONNECTED` | WebSocket lost | Log, attempt reconnect |
| `TOKEN_EXPIRED` | Daily Fyers token expiry | Re-auth required before engine start |
| `RATE_LIMITED` | 429 from broker | Retry ×3 with 1s wait; `FYERS_429_EXHAUSTED` on failure |
| `DATA_GAP` | Missing ticks in WS stream | Log; indicator freshness timer detects this |
| `SUBSCRIPTION_PARTIAL` | Some symbols rejected | Log rejected list; never enter on zero-LTP |

### Historical Data

| Code | Meaning | Action |
|---|---|---|
| `CANDLE_GAP` | Fewer bars than expected | Report in `DataQualityReport`; block backtest for symbol |
| `INCOMPLETE_SESSION` | < 125 bars | `REPLAY_DATA_MISSING` guard fires; skip strike |
| `EXPIRED_SYMBOL_UNAVAILABLE` | Historical contract not in API | Use offline data source or mark unavailable |
| `HOLIDAY_OR_NO_SESSION` | NSE holiday / weekend | Expected zero bars; not an error |
| `TIMEFRAME_MISMATCH` | Off-grid bar returned | Caller must filter via `_is_on_grid()` |

### Execution

| Code | Meaning | Action |
|---|---|---|
| `ORDER_REJECTED` | Broker rejected order | No DB mutation; log with broker response |
| `ORDER_TIMEOUT` | No broker response | Status unknown; poll via `get_order_status()` |
| `PARTIAL_FILL` | Partial qty filled | Track remaining; continue polling |
| `NO_FILL` | Order placed, no fill | Potential cancel after session |
| `BROKER_DISCONNECTED` | Lost broker connection | No DB mutation; operator alert |
| `LIVE_REQUIRES_BROKER_EXECUTION` | LIVE guard — not implemented | Surface to operator |
| `LIVE_BOOK_REQUIRES_BROKER_EXECUTION` | Book action in LIVE mode | Surface to operator |
| `SQUAREOFF_FAILED` | Broker rejected square-off | No DB close; operator alert |
| `SQUAREOFF_PARTIAL` | Square-off only partially filled | Track remaining open qty |

### Reconciliation

| Code | Meaning | Severity | Action |
|---|---|---|---|
| `BROKER_POSITION_MISMATCH` | Qty differs, sign same | WARNING | Alert, allow after ack |
| `LOCAL_ORPHAN_POSITION` | Local has position, broker shows zero | **CRITICAL** | Block LIVE entries |
| `BROKER_ORPHAN_POSITION` | Broker has position, local has none | WARNING | Alert |
| `SIGN_MISMATCH` | Inverted position direction | **CRITICAL** | Block LIVE entries |
| `RECONCILIATION_REQUIRED` | LIVE restart with active trades | **CRITICAL** | Enforce reconcile() call |
| `RECONCILIATION_FAILED` | `has_critical=True` after reconcile | **CRITICAL** | Block LIVE entries |

### Symbol

| Code | Meaning | Action |
|---|---|---|
| `SYMBOL_FORMAT_INVALID` | Generated symbol wrong format | Check weekly/monthly logic |
| `EXPIRY_NOT_FOUND` | Expiry date not available | Check NSE calendar |
| `STRIKE_NOT_FOUND` | Strike not listed at expiry | Check strike step (50/100/100) |
| `WEEKLY_MONTHLY_MISMATCH` | Wrong compact/month-name format | Fix `_is_monthly_expiry()` |
| `BROKER_REJECTION` | Valid format, broker rejects | May be expired/delisted |

---

## Migration Phases

### Phase 1 — Contract definitions (COMPLETE)

**What:** `app/adapters/` package with all 6 adapter ABCs, domain models, error codes,
Fyers/Paper/Backtest skeletons.

**What NOT:** No runtime wiring. No behavior change.

**Files added:** `__init__.py`, `models.py`, `interfaces.py`, `error_codes.py`,
`fyers_adapter.py`, `paper_adapter.py`, `symbol_resolver.py`, `cost_model.py`.

---

### Phase 2 — FyersMarketDataAdapter wiring

**What:** Wrap `fyers_model.fetch_quotes()` and `create_ws_socket()` behind
`FyersMarketDataAdapter`. Wire into `strategy_runner._tick_update()` and `_start_ws()`.

**Go gates (ALL must pass):**

- [ ] `/table-snapshot` CE/PE/LTP values identical before and after wiring (3+ candle cycles)
- [ ] WS subscription symbol list unchanged (compare log `WS_STARTED | symbols=N`)
- [ ] `_ltp_cache` ownership unchanged (still in `strategy_runner`)
- [ ] `vol_traded_today > 0` guard preserved (stale WS snapshot protection)
- [ ] `use_cache=False` enforced in tick loop (5s cache must not activate at 1Hz)
- [ ] Startup 09:15 behavior unchanged (no early fill from snapshot price)

**Hold condition:** Any of the above fails, or main table live feed breaks.

---

### Phase 3 — FyersHistoricalDataAdapter + FyersSymbolResolver wiring

**What:** Wrap `fyers_model.fetch_symbol_history()` and `data_engine.build_fyers_symbol()`
behind adapters. Wire into `data_engine.fetch_strike_candles()`.

**Go gates (ALL must pass):**

- [ ] Backfill candles byte-identical to current (compare raw candle lists before/after)
- [ ] `FyersSymbolResolver.resolve_option_symbol()` output byte-identical to `build_fyers_symbol()` for all configured strikes, expiries, indices
- [ ] `_history_semaphore` preserved (Semaphore(1), api_time + 0.3s hold)
- [ ] 429 retry behavior unchanged (×3 with 1s wait, FYERS_429_EXHAUSTED log on failure)
- [ ] Off-grid candle filter untouched (`_reject_off_grid` stays in `data_engine`)
- [ ] Indicator warmup state identical: run `python -m parity.test_restart_parity` — must pass 375 bars
- [ ] Parity cert: run all 4 golden scenarios — SHA-256 hashes must match `FINAL_PARITY_REPORT.md`

**Hold condition:** Any of the above fails, or parity diff shows regression.

---

### Phase 4 — PaperExecutionAdapter wiring

**What:** Route `book_trade()` and `_mtm_squareoff_scope()` through
`PaperExecutionAdapter`. Manual PAPER trade close through adapter boundary.

**Go gates (ALL must pass):**

- [ ] Strategy Book DB row (trade_id, exit_price, realized_pnl, exit_reason) identical
- [ ] `strike.banked` update after Book identical (same session and post-restart)
- [ ] MTM square-off produces same trade DB closure as current `book_trade()` path
- [ ] Manual PAPER trade close unchanged via `close_matching_manual_trades()`
- [ ] `pnlPoints` in `/api/v1/strategy/status` identical before and after

**Hold condition:** Book/Square-Off behavior differs or `strike.banked` regression.

---

### Phase 5 — BacktestExecutionAdapter + Replay Runner MVP

**What:** Implement `BacktestExecutionAdapter` with configurable `FillModelAdapter`.
One-day replay first. No live DB writes.

**Go gates (ALL must pass):**

- [ ] Isolated state — no writes to `trades` table used by live PAPER session
- [ ] `DataQualityReport.complete=True` for all replay symbols before run
- [ ] One-day replay P&L manually explainable from candle data and fill model config
- [ ] `BacktestRunResult` records `fill_model`, `slippage_value`, `total_charges`
- [ ] `FyersHistoricalDataAdapter.get_trading_days()` returns correct NSE trading calendar
- [ ] `BacktestSymbolResolver` resolves expired contracts for historical dates

**Hold condition:** Live DB contamination, or replay result not auditable.

---

### Phase 6 — LiveExecutionAdapter (Broker LIVE execution)

**What:** Implement real broker order placement with fill confirmation and reconciliation.

**Go gates (ALL must pass):**

- [ ] `order_id` stored at order creation before any DB write
- [ ] DB trade only opened after `OrderStatus.status == "FILLED"` (or first partial fill)
- [ ] DB trade only closed after broker fill confirmation for square-off
- [ ] `Fill.fill_type = FillType.BROKER` on all LIVE fills
- [ ] Partial fills handled: `Fill.is_partial=True`, `pending_qty` tracked
- [ ] `PositionReconciliationAdapter.reconcile()` called on LIVE restart with active trades
- [ ] `has_critical=True` blocks new LIVE entries until operator resolves
- [ ] `LIVE_BOOK_REQUIRES_BROKER_EXECUTION` guard removed only after above gates pass
- [ ] No LTP-as-fill anywhere in the LIVE path

**Hold condition:** Any DB mutation without broker confirmation.

---

### Phase 7 — ZerodhaAdapter implementation

**What:** Implement `ZerodhaMarketDataAdapter`, `ZerodhaHistoricalDataAdapter`,
`ZerodhaExecutionAdapter`, `ZerodhaPositionReconciliationAdapter` — all implementing
the same ABCs as the Fyers adapters.

**Go gates (ALL must pass):**

- [ ] Zero changes to `strategy_runner.py` or any strategy logic file
- [ ] `ZerodhaSymbolResolver` output validated against Zerodha instrument master
- [ ] Quote feed validated: CE/PE LTP from Zerodha matches expected strikes
- [ ] Historical candles validated against Fyers (same symbol, same date range, same timeframe) — acceptable tolerance for minor data source differences
- [ ] `ZerodhaPositionReconciliationAdapter.reconcile()` tested with live paper positions

**Hold condition:** Any strategy logic change required by Zerodha integration.

---

## Backtest Readiness

### What Phase 1–3 enables

- Clean boundary for `BacktestExecutionAdapter` (isolated state, no live DB writes)
- `FyersHistoricalDataAdapter` skeleton shows exactly what `get_candles()` must return
- `DataQualityReport` contract enables pre-backtest data validation
- `BacktestFillConfig` captures all fill assumptions for audit trail
- `BacktestRunResult` captures all run statistics
- `FillModelAdapter` implementations (`MarketClose`, `NextBarOpen`, `VWAP`, `WorstCase`)
  are ready to plug into replay runner
- Domain models (`Candle`, `Fill`) are broker-neutral — replay engine can consume
  Fyers API data or CSV data without changing strategy logic

### What remains before 6-month backtest

1. **Phase 3**: `FyersHistoricalDataAdapter.get_candles()` implemented and wired
2. **Phase 5**:
   - NSE holiday calendar for `get_trading_days()` (no Fyers API for this — needs offline source)
   - `BacktestSymbolResolver.list_available_expiries()` for expired weekly contracts
   - Replay runner that feeds `Candle` objects into `strategy_runner` without touching live tables
   - Isolated `BacktestState` (separate from `StrategyState` used in live session)
   - `BacktestExecutionAdapter.place_order()` using `get_fill_model()` factory
   - Charges calculation per fill (brokerage + STT + exchange fee + stamp duty)
   - `BacktestRunResult` generation

---

## LIVE / Zerodha Readiness

### What Phase 1 enables

- `LiveExecutionAdapter` skeleton already returns `LIVE_REQUIRES_BROKER_EXECUTION`
  on all methods — mirrors the existing production guard in `book_trade()`
- `PositionReconciliationAdapter` contract forces reconciliation design to be completed
  before LIVE claims to be safe
- `ReconciliationReport.has_critical` provides the startup gate mechanism
- Domain models (`OrderRequest`, `OrderResult`, `Fill`, `OrderStatus`) are
  broker-neutral — Zerodha implementation can reuse them directly

### What remains before LIVE execution

1. Broker authentication (Zerodha KiteConnect) — token management, session refresh
2. `ZerodhaExecutionAdapter.place_order()` — real API call, `order_id` tracking
3. `ZerodhaExecutionAdapter.get_order_status()` — polling loop for fill confirmation
4. DB trade write only after fill confirmation (not on order acknowledgement)
5. `ZerodhaExecutionAdapter.get_fills()` — broker fill ledger query
6. Partial fill tracking (`Fill.is_partial`, `pending_qty`)
7. `ZerodhaPositionReconciliationAdapter.reconcile()` — startup safety gate
8. LIVE restart reconciliation wired into `strategy_runner._sync_strike_state_from_db()`
9. `LIVE_BOOK_REQUIRES_BROKER_EXECUTION` guard replaced with real `square_off()` call
10. End-to-end test: paper LIVE round-trip (place → fill → close → reconcile → DB match)

---

## Current Phase 1 Status

**Adapter files created (no runtime wiring):**

```
pythonbackend/app/adapters/
├── __init__.py              # package marker
├── models.py                # 15 domain model dataclasses + constant classes
├── interfaces.py            # 6 adapter ABCs with full docstrings
├── error_codes.py           # 5 error code namespaces (35 codes total)
├── fyers_adapter.py         # FyersMarketDataAdapter + FyersHistoricalDataAdapter skeletons
├── paper_adapter.py         # PaperExecutionAdapter + LiveExecutionAdapter + BacktestExecutionAdapter
├── symbol_resolver.py       # FyersSymbolResolver + BacktestSymbolResolver skeletons
└── cost_model.py            # MarketClose + NextBarOpen + VWAP + WorstCase fill models
```

**Runtime impact: ZERO**

```
grep -R "from app.adapters\|import app.adapters" \
    pythonbackend/app/strategy \
    pythonbackend/app/routes \
    pythonbackend/main.py
→ (no output)
```

**No existing runtime file was modified** by Phase 1 or Phase 2 contract work.
The legacy `app/strategy/broker_adapters.py` remains untouched.
