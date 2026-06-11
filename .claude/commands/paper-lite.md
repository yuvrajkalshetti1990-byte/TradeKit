---
description: Run the lightweight PAPER-safe workflow for small tasks in $ARGUMENTS.
argument-hint: <describe the small safe change>
---

Use the minimal PAPER-safe flow for this task:

**Task:** $ARGUMENTS

## Step 0 — Graph freshness (mandatory, runs before any agent reads files)

Before classifying or delegating to agents:

**1. Detect relevant source changes** (new, modified, deleted, renamed — before commit):

```bash
git status --porcelain \
  | grep -qE '\.(py|ts|tsx|js|jsx|json|md|yml|yaml)$' \
  && python3 -m blast_context.cli scan-project
```

- If relevant changes exist → `scan-project` refreshes the unified graph (1-2s).
- If working tree is clean → skip scan, use existing graph.

**2. Run blast-radius on the target file(s) named in the task:**

```bash
python3 -m blast_context.cli radius <target_file>
```

**3. Read only the files returned by radius first.** Do not open unrelated files.

- Broad Grep/Glob is allowed only when radius returns nothing useful or the file owner is unknown.
- If the graph is empty or returns no context, explain why before falling back to broad search.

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
