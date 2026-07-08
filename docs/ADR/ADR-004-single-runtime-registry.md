# ADR-004 — Single RuntimeRegistry ownership

**Status**: Accepted (Phase 3, 2026-07-07). **Owner**: `app/runtime/registry.py`.

## Context
One StrategyRunner instance exists per index. Services (readiness, risk
enforcement, auto-schedule, preparation) and routes all need "the runner for
NIFTY" or "all running engines".

## Problem
The registry lived as module globals at the bottom of strategy_runner.py, so
every service needing runner STATE had to import the 5.8k-line runner MODULE —
producing a 12-module import cycle that made the strategy↔live-lifecycle
containment invariant hold only by deferred-import convention.

## Decision
`app/runtime/registry.py` is a LEAF module (imports nothing from app.*) owning
the instance registry. Lifecycle is dependency-inverted: strategy_runner
injects `_start_runner_impl/_stop_runner_impl` via `set_lifecycle()` at import
time; calling start before injection raises loudly. The runner keeps
exact-signature compat delegates for forward importers. The `runtime` layer
must stay a leaf — `tools/arch_audit.py --check` fails any new cycle.

## Alternatives considered
- *Registry inside execution_orchestrator*: rejected — conflates mode
  authority (ADR-001) with instance ownership.
- *Deferred imports forever*: rejected — hides the cycle from Python but not
  from the architecture; it re-tangles under change.

## Consequences
- Services import the registry, never the runner; the 12-module SCC dissolved.
- Tests register/pop fake runners through the registry primitives.

## Future considerations
Additional process-level runtime state (caches, singletons currently in
services) should migrate INTO this layer, keeping it a leaf.
