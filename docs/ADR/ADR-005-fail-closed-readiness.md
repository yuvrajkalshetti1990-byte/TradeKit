# ADR-005 — Readiness gates are fail-closed

**Status**: Accepted. **Owner**: `app/services/live_readiness.py` (LIVE order
gate); consumed by `ExecutionService._readiness_ok`.

## Context
A LIVE order is safe only when many facts hold simultaneously: broker session
valid, static egress IP proven, market data fresh, kill switch disengaged,
execution armed, reconciliation clean, capability verified, risk limits clear.

## Problem
Every fact source can be UNKNOWN (expired proof, no runner, API hiccup). A
gate that treats "unknown" as "probably fine" will eventually send an order
under exactly the conditions it existed to prevent.

## Decision
Unknown ⇒ blocker. `collect_runtime_readiness_facts` gathers facts with NO
network calls at submit time (cached proofs only — deterministic submit
latency); any genuinely unavailable fact stays a named blocker
(`NOT_READY_*`, `UNKNOWN_*`), and `evaluate_live_readiness` returns
`strategyRunnerLiveAllowed=False` with explicit operator reasons. Exits use a
separate minimal gate (`evaluate_exit_readiness`) so an open position can
always be closed if the order can be transmitted — fail-closed must never
trap exposure. Startup lifespan steps are fail-open for BOOT but fail-closed
for TRADING (a skipped step leaves its gate blocking).

## Alternatives considered
- *Fail-open with alerts*: rejected — alert latency > order latency.
- *Refresh proofs at submit time*: rejected (LIVE-15) — network egress inside
  the submit path adds nondeterministic latency and new failure modes.

## Consequences
- Blocked orders produce explicit reason lists in logs and API responses.
- One readiness implementation per domain (ARCHITECTURE.md §11): the word
  "readiness" appears in several modules but each covers a distinct domain;
  the LIVE order gate has exactly one authority.

## Future considerations
New gates are added as facts in the collector + rules in the evaluator —
never as ad-hoc checks inside ExecutionService or routes.
