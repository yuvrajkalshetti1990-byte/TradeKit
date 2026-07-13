---
description: Classify a TradeKit code task (Class A/B/C or live-validation-only) and run the matching PAPER-safe agent flow — up to the full 4-agent Planner → Code → Test → Audit chain, with a mandatory approval gate for every Class C task. Trigger for any change touching strategy, signals, MTM, DB/schema, broker, execution, LIVE readiness, market-data ownership, or a frozen/high-risk file — and whenever the risk class is unknown. If the task is already known to be small and safe, /paper-lite is the cheaper path.
argument-hint: <describe the change you want>
---

Run the PAPER-safe workflow for this task:

**Task:** $ARGUMENTS

## Step 0 — Graph freshness (mandatory, runs before any agent reads files)

**1. Refresh the graph only if graph-scoped sources changed.** The graph indexes
`pythonbackend/` and `trading-ui/` code only — .md/.yml files and root scripts
are outside graph scope, so changes to them never require a rescan:

```bash
git status --porcelain \
  | grep -qE '\.(py|ts|tsx|js|jsx|json)$' \
  && python3 -m blast_context.cli scan-project
```

**2. Run blast-radius on the target file(s) named in the task:**

```bash
python3 -m blast_context.cli radius <target_file>
```

**3. Read only the files radius returns, then stop reading.** Broad Grep/Glob is
a fallback, not a default.

Step 0 edge cases — handle them, do not stall and do not silently skip:

- **Target file is new/untracked**: it is not in the graph until after
  `scan-project` — scan first, then radius.
- **radius returns nothing useful, or the owner file is unknown**: do ONE focused
  owner lookup (task-specific grep), then radius the likely owner. State in one
  line why you fell back. Ask one clarification only if multiple unclear owners
  remain.
- **CLI fails** (import error, missing/corrupt graph): fall back to manual blast
  analysis — read the target file, grep its direct callers, enumerate
  signature/return-type changes, confirm no frozen file is touched. Report that
  the CLI failed.
- **Frontend target (.tsx)**: the graph is file-level only here — use radius to
  pick candidate files, then read them directly; do not trust its symbol-level
  frontend output.

## Classify (CLAUDE.md "Agent Routing Rule" governs on any conflict)

- **Class A: tiny/safe** — UI text, tooltip, CSS, small display-only change; no strategy, MTM, DB, broker, execution, live market-data ownership, or frozen/high-risk files.
- **Class B: medium** — small backend/UI change with limited ownership impact; no broker/LIVE/execution/DB mutation.
- **Class C: risky** — strategy logic, signal, MTM, DB/schema, broker, execution, LIVE readiness, live market-data ownership, frozen files (§16a/b), or high-risk files (§16c).
- **Live-validation-only** — websocket/tick/symbol/status/log checks with no code changes.

**If torn between two classes, take the higher one.** Any edit inside a §16c
high-risk file (`strategy_runner.py`, `entry_engine.py`, `indicator_model.py`,
`incremental_engine.py`, `regime_engine.py`, `trade_state.py`) is at least
Class C, even if the diff looks tiny.

## Flows

For Class A:
1. Run `02-code`.
2. Run `03-test`.
3. Return only: **Files changed**, **Test run**, **Result**.
4. No Planner, no Audit, no broad grep, no architecture explanation unless risk is detected.

For Class B:
1. Run `01-planner` in **Planner Lite** mode. Planner output max 8 bullets.
2. Run `02-code`.
3. After Code Agent finishes: run `python3 -m blast_context.cli radius <each_changed_file>` on the actual changed files. Pass this blast-radius output to Test Agent.
4. Run `03-test` starting with the affected files from the blast-radius output.
5. If `03-test` fails: send the exact failure back to `02-code` ONCE; if it fails again, stop and report the failure honestly — do not loop.
6. No final Audit unless ownership risk is found.
7. Return max 15 bullets total.

For Class C:
1. Run `01-planner`.
2. **APPROVAL GATE — unconditional for every Class C task.** Stop after Planner
   and present: files to touch / minimal change plan / blast radius / regression
   risk. Wait for explicit user approval before any code. Do NOT key the gate on
   the plan containing "APPROVAL REQUIRED" or any other phrase — the absence of a
   magic string never skips the gate.
3. Run `02-code` with the approved plan + handoff. If the Code Agent needs to
   exceed the approved scope, stop and re-ask — approval does not transfer to a
   bigger diff.
4. After Code Agent finishes: run `python3 -m blast_context.cli radius <each_changed_file>` on the actual changed files. Pass this blast-radius output to Test Agent.
5. Run `03-test` starting with the affected files from the blast-radius output. Same one-retry rule as Class B.
6. Run `04-audit-live` with the Test handoff.
7. Return: **Planned** · **Changed** · **Tested** · **Audited** · **Still pending** · **Safe to complete? (yes/no + why)**.

For live-market validation only:
1. Run `04-audit-live` read-only.
2. Do not run Code. No code changes at all.
3. Market hours are 09:15–15:30 IST, Mon–Fri. Outside them, return HOLD/PENDING
   with the exact checks to run next session — never report a PASS from stale
   (pre-close / prior-session) data.

## Hard limits

- Do not run the full 4-agent workflow for Class A tasks.
- One code→test retry max per task.
- Do not inspect unrelated files.
- Do not repeat known project history.
- Do not print long explanations.
- Do not produce more than needed for the task.
- Use existing memory/context only when directly relevant.

Safety: this workflow is PAPER-only. No broker orders, no LIVE enablement, no execution-mode change, no real square-off, no destructive DB mutation — at any step. If any agent reports a conflict or a frozen-file requirement, stop and report instead of guessing.
