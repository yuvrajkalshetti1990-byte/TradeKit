# ADR-008 — Broker truth is authoritative for recovery

**Status**: Accepted (LIVE-24).

## Context
`live_reconciliation.reconcile_live_state` is a PURE DETECT-ONLY report — it flags
`POSITION_BROKER_ORPHAN` (broker has exposure, TradeKit is missing it) and
`POSITION_LOCAL_ORPHAN` (TradeKit thinks a position is open, broker is flat) but
mutates nothing. LIVE-24 adds a sanctioned consumer that converges local DB state
to broker truth, plus automatic recovery from transient submit blocks — without
ever mutating the broker or replaying an order.

## Decision
1. **Detect and recover are separate.** `reconcile_live_state` stays detect-only.
   `execution_truth_recovery.recover_from_reconciliation` is the ONLY consumer
   that turns findings into local state. It is gated OFF by default
   (`LIVE_TRUTH_RECOVERY_ENABLED`), wired into the reconciliation consumption
   path (`run_position_reconciliation`), never on its own timer.

2. **Broker is the source of truth; never fabricate.**
   - `POSITION_BROKER_ORPHAN` → CREATE the missing TradeKit state: a `live_orders`
     recovery row (and, when a broker net position with qty+avg_price is supplied,
     a trades row) with a FRESHLY minted `execution_id` and
     `source=BROKER_TRUTH_RECOVERY`; then emit `RECONCILED`. Values are COPIED
     EXACTLY from broker truth; anything the broker does not report stays NULL or a
     documented NOT-NULL sentinel (`0` / `"UNKNOWN"`) — never a fabricated market
     value.
   - `POSITION_LOCAL_ORPHAN` → mark the local trade `ORPHANED` (a new, additive,
     free-text `trades.status` value) and emit a `FAILED` execution state + audit
     log. NO broker mutation, ever.

3. **Transient vs permanent blocks (24E).** A submit block is TRANSIENT
   (`403` / broker-session / capability-fetch failure) when broker health recovery
   can clear it; PERMANENT (in-flight `UNKNOWN` / unresolved recon mismatch)
   otherwise. The classification is embedded in the EXISTING reconciliation-state
   `reason` field via a `[CLASS:…]` token (no schema change). In the read-only
   `reconciliation_tick`, when a TRANSIENT block is active and a broker-health
   re-probe (the same capability/session check used at preparation) passes,
   `mark_reconciliation_clean` unblocks FUTURE submits and logs `AUTO_UNBLOCKED`.
   PERMANENT blocks are left for manual intervention. NO order is ever enqueued or
   replayed — only the gate is cleared. Fail-closed: any probe error holds the
   block.

## Consequences
Recovery may create local rows but is fail-safe (default-off, dormant recon path).
Auto-unblock only ever *removes* a gate; it never causes a send. Both behaviours
are covered by `tests/test_live24_execution_consistency.py` (broker/local orphan
recovery; transient auto-unblock with no order submitted; permanent block held).

## Future considerations
When true LIVE fills flow, broker-truth recovery should also adopt `broker_fills`
rows (execution_id-stamped) so recovered positions carry fill-based P&L; to be
recorded as a superseding ADR.
