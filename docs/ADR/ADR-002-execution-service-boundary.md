# ADR-002 — ExecutionService is the only execution boundary

**Status**: Accepted. **Owner**: `app/services/execution_service.py` →
`app/services/live_execution_service.py`.

## Context
Order intents originate in several places: signal entries (bar path), forced
timed entries (tick path), exits (tick + bar), square-offs (MTM, engine stop,
row BOOK). Brokers differ (Fyers data, Zerodha execution).

## Problem
Any code path that can reach a broker order API directly is a path that can
bypass the kill switch, readiness gates, risk limits, and duplicate guards.

## Decision
All entry/exit intents flow through `ExecutionService.execute_entry/execute_exit`.
The ONLY `adapter.place_order()` call site in the backend is
`live_execution_service.py:155`, reachable exclusively from ExecutionService's
LIVE path after `_readiness_ok` (ADR-005). PAPER routes to the paper adapter
through the same dispatch point. The strategy layer never imports broker
adapters for execution; Phase 7 pinned this with a wiring test asserting the
coordinators call `self._r.execution_service.execute_*`.

## Alternatives considered
- *Adapter-per-caller*: rejected — N callers × M brokers of gate duplication.
- *Broker calls inside strategy_runner*: rejected and structurally prevented
  (structural-containment invariant; runner ↮ live-lifecycle imports).

## Consequences
- Execution-boundary verification is a one-line grep re-run every phase:
  `grep -rn "place_order(" app/` → exactly one invocation site.
- New brokers implement the adapter interface; they inherit every gate free.

## Future considerations
Order modification/cancellation, when built, must enter through the same
service — extend ExecutionService, never add a sibling.
