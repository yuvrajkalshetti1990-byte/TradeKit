# ADR-001 — SelectedMode is the execution routing authority

**Status**: Accepted (LIVE-16). **Owner**: `app/services/execution_orchestrator.py`.

## Context
The platform runs one engine that can route order intents to PAPER (simulated
fills) or LIVE (real broker). Several surfaces could plausibly decide the mode:
strategy config (`execution_mode`), broker-registry account roles, UI toggles,
per-request parameters, or runtime health.

## Problem
Multiple mode sources create the worst failure class a trading system has:
an operator believing they are in PAPER while orders route LIVE (or the
inverse, silently missing fills). Any ambiguity about "which mode am I in"
must be structurally impossible.

## Decision
`execution_orchestrator` persists exactly one `selectedMode` record
(`data/execution_orchestrator.json`) and is the ONLY routing authority.
`request_selected_mode()` is the single guarded mode-change entry point for
every path (UI, API, automation). Load is fail-safe: missing/malformed store →
PAPER. `effectiveMode` (what would actually happen given readiness) is
INFORMATIONAL ONLY — it is never consulted for routing.

## Alternatives considered
- *Strategy config owns the mode*: rejected — config is per-index and
  user-editable through settings paths that must never be able to arm LIVE
  (`LIVE_MODE_BLOCKED_BY_BROKER_REGISTRY` guards remain in PUT /config).
- *Derive mode from readiness ("go LIVE when ready")*: rejected — implicit
  transitions are operator surprises; readiness gates BLOCK, they never route.
- *Per-order mode parameter*: rejected — moves the decision to every caller.

## Consequences
- A blocked LIVE order is REJECTED, not re-routed to PAPER (see ADR-006).
- The UI's mode pill reads the backend API, never localStorage (PR #33).
- Startup reconciliation only runs when `get_selected_mode() == "LIVE"`.

## Future considerations
Multi-account routing would extend the record, not add a second authority.
