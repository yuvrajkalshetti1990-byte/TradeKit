---
description: Fast path of the PAPER-safe workflow for tasks already known to be small and safe (Class A/B) — UI text, tooltips, CSS, display-only tweaks, small wiring with an obvious owner. Skips Planner for Class A and caps token spend. Do NOT trigger when the task touches strategy, signals, MTM, DB/schema, broker, execution, LIVE, market-data ownership, or frozen/high-risk files, or when the risk class is unknown — that is /paper-workflow, and this skill must escalate there on contact.
argument-hint: <describe the small safe change>
---

Use the minimal PAPER-safe flow for this task:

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

## Flow

1. Classify quickly.
2. If Class A tiny/safe, run `02-code`, then `03-test`.
3. If Class B medium, run `01-planner` in Planner Lite mode first, then `02-code`, then `03-test`.
4. If Class C risky, STOP and switch to `/paper-workflow`.
5. Return only:
   - **Files changed**
   - **Test run**
   - **Result**

## Allowed for paper-lite

- UI text, tooltip, CSS, small display-only changes.
- Small safe frontend wiring when the source and consumer are obvious.
- Small backend/UI changes with limited ownership impact.
- No strategy, MTM, DB mutation, broker, execution, live market-data ownership, or frozen files.

## Escalate out of paper-lite

If the task touches strategy logic, signal behavior, MTM, DB/schema,
broker/LIVE, execution, live market-data ownership, or a frozen/high-risk file,
STOP and switch to `/paper-workflow`.

## Token limits

- No long planning.
- Planner Lite max 8 bullets for Class B.
- No Audit unless risk is detected.
- No broad grep (use graph context first).
- No architecture explanation.
- Keep the final answer under 10 bullets.

Safety: PAPER-only. No broker orders, no LIVE enablement, no execution-mode
change, no real square-off, no destructive DB mutation.
