# ADR-007 — Execution ownership and identity

**Status**: Accepted (LIVE-24).

## Context
Before LIVE-24 a LIVE strategy action (a CE+PE straddle) had several partial
identities — `straddle_group_id`, per-leg `correlation_id`, `client_order_id`,
`broker_order_id` — but no single identity spanning the whole execution
(both legs + the trades row + the fills + the audit timeline). There was also no
enforced invariant pinning *when* the strategy trades row may be created, and no
post-ACK check that the cross-record state is internally consistent.

## Decision
1. **One execution identity.** A LIVE execution owns a single
   `execution_id = uuid4().hex`, minted EXACTLY ONCE in
   `ExecutionService._live_entry` (the primary, sanctioned generation point) and
   threaded through both legs → `live_orders.execution_id`,
   `trades.execution_id`, `broker_fills.execution_id`, and every
   `execution_events` row. Exit NEVER regenerates it — it is read back from the
   trades row; legacy (pre-LIVE-24) trades have NULL and log
   `EXECUTION_ID_MISSING_LEGACY` (exits are never failed for legacy trades).
   The ONLY other sanctioned generation point is broker-truth recovery
   (ADR-008), stamped `source=BROKER_TRUTH_RECOVERY`.

2. **The trades row is the position proxy.** No new positions table. The
   `execution_id`-keyed trades row IS the position record.

3. **Broker-ACK ownership (24A invariant).** The strategy trades row is created
   ONLY after BOTH broker legs are ACKNOWLEDGED (`leg_result.accepted`, i.e.
   `sent AND status=="ACKNOWLEDGED"` for each leg). No `broker_fills`/position
   write precedes ACK. If ACK succeeds but the trades row cannot be created →
   `_flatten_after_trade_row_failure` (best-effort cancel both legs, halt,
   reconciliation-required) — a real position is never left untracked-open.

4. **Append-only execution timeline.** `execution_events` (a NEW table, separate
   from `live_order_events`) records the lifecycle: `REQUESTED → READY →
   BROKER_SUBMIT(×leg) → BROKER_ACK → TRADE_CREATED → POSITION_OPEN`, and on exit
   `EXIT_REQUESTED → EXIT_ACK → POSITION_CLOSED → RECONCILED`. A single writer
   `emit_execution_event` is idempotent for the unique lifecycle stages
   (skip-if-exists per `(execution_id, event_type)`); per-leg/per-attempt events
   pass `unique=False`.

5. **Consistency validator is DETECT-ONLY (24D).**
   `ExecutionConsistencyValidator.validate_entry` runs after linking and asserts:
   BROKER_ACK event exists, trades row exists with matching execution_id, both
   live_orders legs exist with matching execution_id, and every leg maps to the
   trade. Fills are NOT required at entry-ACK (they arrive asynchronously). On a
   mismatch it raises `ConsistencyError` (prefix `CONSISTENCY_ERROR`) which the
   caller logs and surfaces in the result — it NEVER cancels/closes/flattens (the
   position is real and ACKed).

6. **Execution state machine (24G).** `execution_state.ExecutionState` +
   `is_valid_execution_transition` is a pure map (mirrors the LIVE_ORDER
   transition pattern; do NOT merge them). Every non-terminal state may escalate
   to FAILED; RECONCILED is reachable from POSITION_CLOSED and (recovery only)
   from FAILED.

## Invariants (executable form: `tests/test_live24_execution_consistency.py`)
- Both legs ACK → exactly one trades row; execution_id identical across trades +
  both live_orders + timeline.
- One leg REJECTED → `accepted=False` → NO trades row, no TRADE_CREATED event.
- ACK ok but trade-row fails → flatten fires; no orphan trades row.
- PAPER path is byte-identical (no code before the PAPER short-circuit); PAPER
  rows carry `execution_id=NULL`.

## Consequences
Every LIVE entry/exit change must preserve the 24A creation-after-ACK invariant
and the single-identity threading. Adding a new lifecycle event means adding one
emit point and (if unique) one entry to `_UNIQUE_EXECUTION_EVENTS`.
