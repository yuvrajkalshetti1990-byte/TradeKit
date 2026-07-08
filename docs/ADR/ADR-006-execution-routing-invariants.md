# ADR-006 — Execution routing invariants

**Status**: Accepted (LIVE-16, LIVE-20, LIVE-21).

## Context
Routing sits at the intersection of mode authority (ADR-001), the execution
boundary (ADR-002), and fail-closed readiness (ADR-005). These invariants pin
the composed behavior.

## The invariants
1. **No silent re-route.** If selectedMode is LIVE and readiness blocks, the
   order is REJECTED with reasons — never downgraded to PAPER. Routing follows
   the operator's selection; safety follows the gates.
2. **Context-aware forced-entry readiness (LIVE-21).** The forced 09:15 timed
   entry relaxes exactly ONE fact — `day_open_ok` (a proxy for "indicators
   warmed", which a pre-warmup entry intentionally predates). Every other gate
   (market-data freshness, session-tick validity per leg, tick age ≤ 60s,
   static IP, broker session, kill switch, reconciliation, capability, risk,
   arm, operator authorization) applies unchanged. Normal signal entries keep
   the full pipeline including `day_open_ok`. Never unify the two paths.
3. **Daily convergence to broker truth (LIVE-20).** Prior-session unresolved
   live orders are archived at startup (DB-only) so yesterday's runtime can
   never block today; still-open exposure is recovered from the broker book,
   never synthesized locally.
4. **Dirty reconciliation blocks NEW orders only.** Position-reconciliation
   failure keeps submissions rejected until clear; it never triggers automatic
   squareoffs and never blocks the exit path (ADR-005).
5. **One-shot forced entry.** `forced_entry_used` kills the ignore-logic
   branch permanently for the strike's session; subsequent entries require
   real signals regardless of the checkbox.
6. **MTM scopes route consequences differently.** ACCOUNT scope is a day kill
   switch (blocks all future entries until manual reset); STRATEGY/MANUAL
   scopes are position protection only (square off, reset, never latch a
   halt). See CLAUDE.md "MTM scope semantics".

## Consequences
Any change to entry/exit routing must be checked against all six; the
LIVE-21 test suite and the wiring tests are the executable form.

## Future considerations
Partial fills and order modification will need invariant extensions (fill-
based P&L authority), to be recorded as a superseding ADR.
