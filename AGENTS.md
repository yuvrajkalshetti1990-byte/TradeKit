# AGENTS.md

This file provides guidance to Antigravity and Codex agents when working in this repository.

> Owner: Yuvi (Yuvraj Kalshetti) — yuvrajkalshetti1990@gmail.com
> Style: Direct, no-fluff. Call out weak assumptions. Numbers only.
> Last updated: 2026-06-30

---

## Agent Routing Rule

For any non-trivial project task, classify before work starts:

- **Class A: small safe UI/text/display/read-only change**
  - Route: Code -> Test only.

- **Class B: limited-risk backend/frontend change**
  - Route: Planner Lite -> Code -> Test.

- **Class C: strategy, signal, MTM, DB, broker, execution, LIVE, market-data ownership, adapter runtime, or trade lifecycle**
  - Route: Planner -> approval gate -> Code -> Test -> Audit/Live.
  - Stop before code until user approval.

- **Live-validation-only: read-only runtime/market checks**
  - Route: Audit-only read-only.
  - No code changes, no broker orders, no execution mode changes.

Mandatory Step 0 before broad file reads or agent delegation:

1. Run graph freshness check.
2. Run `python3 -m blast_context.cli scan-project` if relevant files changed.
3. Run `python3 -m blast_context.cli radius <target_file>` and `python3 -m blast_context.cli context <target_file>` for target files.
4. If the target file is unknown, perform a focused owner lookup using task-specific terms, then run radius/context on the likely owner file. Ask one clarification only if multiple unclear owners remain.
5. Read only returned files/functions first.
6. Use broad Grep/Glob only if graph context is empty or insufficient, and briefly explain why.

Do not bypass this routing unless the user explicitly says: no agents, direct answer only, audit only, no code, or skip workflow.

Slash commands remain preferred for explicit control:

- `/paper-lite <task>`
- `/paper-workflow <task>`

Plain/free-form prompts must still auto-route using the same logic when repo instructions are loaded.

---

## Project Reference

> **All architecture law, commands, key files, constants, parity gates, auth, live data health, non-negotiable rules, and frozen boundaries live in `CLAUDE.md` (repo root). Read it before any session.**

Key pointers:
- Architecture map: `ARCHITECTURE.md`
- Live data timing: `LIVE_DATA_HEALTH.md`
- Pine baseline: `pythonbackend/docs/pinescript_row.pine` (read-only)
- Production server: **72.60.202.180** — `ssh root@72.60.202.180`
- Start everything: `bash start-all.sh` or `bash start-all.sh --rebuild`

---

## ForgeOS MCP — When to Call (Token-Gated)

Each ForgeOS MCP call costs ~200–800 tokens of overhead. Only call when it replaces a file read or grep.

| Trigger | Tool |
|---|---|
| "Who calls X?" / "What does X call?" | `forgeos_call_graph` |
| "What breaks if I change X?" | `forgeos_impact_analysis` |
| All paths to a live-order/execution sink | `forgeos_paths_to` |
| Resolve a name to a stable symbol id | `forgeos_symbol` |
| Before planning a Class B or C task | `forgeos_advisory_context <file>` |
| Class C session start / health check | `forgeos_status` |
| Runtime file / endpoint owner lookup | `forgeos_runtime_owner` |

**Skip ForgeOS entirely when:** task is Class A, target file is already in context, or you would call it AND grep the same symbol.

**Graph freshness:** `forgeos status` shows `scanned_at`. If older than the last backend commit, run `forgeos exec-scan pythonbackend/` before using call-graph tools. Full rescan: `forgeos sync ./`.

**Learning:** ForgeOS does NOT learn automatically. After a session with non-obvious decisions, record them: `forgeos memory add --content "..." --tags "..."`. See `CLAUDE.md` → *ForgeOS — Graph Updates & Learning Pipeline* for the full pipeline.

---

## Operational Rules (Antigravity / Codex)

### 1. Core Architecture

Frontend is a **VIEW ONLY** layer. Frontend must NEVER:
- calculate indicators
- estimate synthetic prices
- project strike values
- simulate strategy state
- reconstruct engine state
- create fallback indicator logic

Frontend consumes backend snapshot ONLY via `GET /api/v1/strategy/table-snapshot`.

If engine unavailable: show explicit OFFLINE state. Do NOT fallback. Do NOT cache stale indicator state. Do NOT estimate values.

Forbidden: dual pipelines, temporary fallback logic, silent retries, hidden recovery behavior.

---

### 2. Pine Parity Rules

Authoritative source: locked Pine Script baseline. Python implementation MUST follow Pine behavior exactly.

If mismatch exists: Python changes. Pine logic does NOT change.

Never alter without explicit approval: smoothing methods, warmup behavior, rolling-window logic, crossover semantics, state-reset timing, indicator periods, session-reset behavior.

---

### 3. File Modification Rules

Only modify files directly related to task scope.

Do NOT: refactor unrelated modules, rename files, move architecture, introduce abstractions, create utility layers, add wrappers, add compatibility adapters — unless explicitly requested.

Every change must list: files touched, reason touched, risk introduced.

---

### 4. State Engine Rules

Engine must remain: deterministic, replay-safe, restart-safe, order-consistent, timestamp-consistent.

All recursive state must survive serialization exactly.

Never introduce: implicit resets, hidden mutable state, runtime-derived defaults, partial restoration logic.

---

### 5. Frontend Rules

`StrikePricesTable.tsx` is a pure renderer. Do NOT: compute indicators, derive regime, derive tmode/ttype, estimate missing fields, silently recover from backend failure.

Allowed: render snapshot, render loading state, render engine offline state, render transport error state. Nothing else.

---

### 6. API Rules

Deprecated endpoints must hard fail (HTTP 410 GONE). Never keep old endpoints alive via fallback routing, compatibility bridges, or hidden branching. No dual data paths allowed.

---

### 7. Implementation Workflow

Before coding:
1. Analyze architecture impact
2. Identify parity risks
3. Identify state risks
4. Identify restart risks
5. Identify frontend/backend coupling
6. Identify hidden fallback paths

Then provide: root cause, implementation plan, verification plan, rollback plan. Only then modify code.

---

### 8. Verification Requirements

Trading logic changes REQUIRE: replay verification, restart verification, parity verification, warmup verification, state persistence verification.

UI changes REQUIRE: engine-down verification, no-fallback verification, snapshot-only verification.

---

### 9. Forbidden Patterns

Never introduce: try/catch fallback fetches, mock indicator values, stale cache replay, hidden polling paths, duplicated calculations, "temporary" compatibility logic, magic constants, silent exceptions, auto-healing behavior.

---

### 10. Task Completion Rule

A task is NOT complete until: parity verified, restart verified, no dual path exists, dead code removed, explicit failure states exist, logs reviewed, scope confirmed contained.

---

### 11. Response Format

For all non-trivial tasks provide:
1. Problem
2. Root cause
3. Files impacted
4. Risks
5. Implementation plan
6. Verification plan
7. Rollback plan

Be explicit. Call out weak assumptions immediately. Optimize for auditability over speed.
