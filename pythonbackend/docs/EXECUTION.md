# Execution lifecycle (LIVE-24)

Concise map of the LIVE execution path — single boundary, execution identity,
timeline, state machine, validator, and recovery. Points at code; not a tutorial.

## Single boundary
`StrategyRunner` never calls a broker. All post-signal execution goes through
`ExecutionService` (`app/services/execution_service.py`):

```
execute_entry / execute_exit
  → PAPER: PaperExecutionAdapter                 (byte-identical; execution_id=NULL)
  → LIVE : _live_entry / _live_exit
             → _live_two_leg (readiness gate → build CE+PE → submit both)
             → _submit_leg → live_execution_service.submit_live_order (gate chain)
```

PAPER short-circuits at `execute_entry:109` / `execute_exit:128` BEFORE any LIVE
code. Nothing new runs before that short-circuit, so PAPER stays byte-identical.

## execution_id (identity) — ADR-007
- Minted ONCE in `_live_entry` (`uuid4().hex`). The ONLY other sanctioned mint is
  broker-truth recovery (`source=BROKER_TRUTH_RECOVERY`).
- Threaded: leg dict (`_build_live_legs`) → `submit_live_order` order →
  `_persist_place_result` → `insert_live_order` (`live_orders.execution_id`);
  stamped on the trades row via `set_trade_execution_id` (additive UPDATE, OFF the
  frozen `save_trade` path); on `broker_fills.execution_id`; on every
  `execution_events` row.
- Exit reads it back with `get_trade_execution_id` — NEVER regenerates. Legacy
  NULL → log `EXECUTION_ID_MISSING_LEGACY`, exit proceeds.

## Broker-ACK ownership (24A)
Trades row is created ONLY after BOTH legs are ACKNOWLEDGED
(`leg_result.accepted`). ACK-ok-but-trade-row-fails →
`_flatten_after_trade_row_failure` (cancel both, halt, recon-required). No
`broker_fills`/position write precedes ACK.

## Timeline (execution_events) — ADR-007
Append-only table `execution_events` (SEPARATE from `live_order_events`). Single
writer `emit_execution_event` (in `db/live_models.py`), idempotent for unique
lifecycle stages (`_UNIQUE_EXECUTION_EVENTS`), `unique=False` for per-leg/attempt.

Entry: `REQUESTED → READY → BROKER_SUBMIT(×leg) → BROKER_ACK → TRADE_CREATED →
POSITION_OPEN`. Exit: `EXIT_REQUESTED → EXIT_ACK → POSITION_CLOSED` (booked in
`live_fill_bridge._book_live_close`) `→ RECONCILED` (recovery/recon).

## State machine (24G)
`app/services/execution_state.py`: `ExecutionState` +
`is_valid_execution_transition` (pure). Every non-terminal → FAILED; RECONCILED
from POSITION_CLOSED and (recovery) from FAILED. Mirrors the `LIVE_ORDER`
transition pattern; do NOT merge them.

## Validator (24D) — DETECT-ONLY
`app/services/execution_consistency_validator.py`: after linking, asserts
BROKER_ACK event + trades row (matching execution_id) + both live_orders legs
(matching execution_id) + leg→trade mapping. Raises `ConsistencyError` (prefix
`CONSISTENCY_ERROR`), surfaced in the result — never cancels/closes. Fills are not
checked at entry-ACK (they arrive async via the poller/fill bridge).

## Recovery (24F) + auto-unblock (24E) — ADR-008
- `app/services/execution_truth_recovery.py` (gated `LIVE_TRUTH_RECOVERY_ENABLED`,
  wired into `run_position_reconciliation`): `POSITION_BROKER_ORPHAN` → adopt
  broker truth into new rows (fresh execution_id, RECONCILED);
  `POSITION_LOCAL_ORPHAN` → mark trade `ORPHANED` + FAILED event. No broker
  mutation.
- `live_lifecycle_runtime`: `classify_block_reason` (TRANSIENT vs PERMANENT),
  `auto_unblock_transient_if_healthy` — on broker-health recovery clears a
  TRANSIENT block (`mark_reconciliation_clean`, `AUTO_UNBLOCKED`), never replays an
  order. PERMANENT blocks held for manual intervention.

## Timeline semantics (explicit)
`execution_events` is APPEND-ONLY: rows are only ever inserted, never updated or
deleted. `emit_execution_event` is IDEMPOTENT for unique lifecycle stages
(`_UNIQUE_EXECUTION_EVENTS` — e.g. BROKER_ACK, TRADE_CREATED, POSITION_OPEN): a
duplicate emit for the same `(execution_id, event_type)` is skipped and returns
None. Per-leg / per-attempt events (e.g. BROKER_SUBMIT) pass `unique=False` and
append one row per emit. A timeline write failure never blocks or fails an order
(`_emit` is fire-and-forget). Tested: `test_emit_execution_event_idempotency`.

## Restart safety
`execution_id` lives in the DB, not in memory. A restart between entry and exit is
safe: the new process's exit path reads the id back via `get_trade_execution_id`
and continues the SAME timeline — proven by
`test_restart_during_execution_exit_reuses_execution_id` (entry on one service
instance, exit on a fresh instance; all 4 legs + EXIT_* events share the entry's
execution_id, no second id ever minted). Legacy NULL-execution_id trades exit
normally with no timeline (`test_exit_legacy_null_execution_id_proceeds`).

## Tests
`tests/test_live24_execution_consistency.py` — the five required scenarios +
restart/exit execution_id stability + state-machine map + emit idempotency
(12 tests). Do not delete or skip.
