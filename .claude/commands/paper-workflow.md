---
description: Run the classified PAPER-trading workflow for the task in $ARGUMENTS. Full 4-agent flow is used only for risky work.
argument-hint: <describe the change you want>
---

Run the PAPER-safe workflow for this task:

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

## TOKEN CONTROL RULE

Do not run all agents by default. First classify task size:

- **Class A: tiny/safe** — UI text, tooltip, CSS, small display-only change; no strategy, MTM, DB, broker, execution, live market-data ownership, or frozen files.
- **Class B: medium** — small backend/UI change with limited ownership impact; no broker/LIVE/execution/DB mutation.
- **Class C: risky** — strategy logic, signal, MTM, DB/schema, broker, execution, live market-data ownership, frozen files, or high-risk runtime ownership.
- **Live validation only** — websocket/tick/symbol/status/log checks with no code changes.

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
5. No final Audit unless ownership risk is found.
6. Return max 15 bullets total.

For Class C:
1. Run `01-planner`.
2. **APPROVAL GATE** — if Planner output contains "APPROVAL REQUIRED" (strategy logic, execution, MTM, DB schema, broker, live market-data ownership, or any frozen file), STOP and ask me to approve before continuing.
3. Run `02-code` with the approved plan + handoff.
4. After Code Agent finishes: run `python3 -m blast_context.cli radius <each_changed_file>` on the actual changed files. Pass this blast-radius output to Test Agent.
5. Run `03-test` starting with the affected files from the blast-radius output.
6. Run `04-audit-live` with the Test handoff.
7. Return: **Planned** · **Changed** · **Tested** · **Audited** · **Still pending** · **Safe to complete? (yes/no + why)**.

For live-market validation only:
1. Run `04-audit-live` read-only.
2. Do not run Code.
3. If market is closed, return HOLD/PENDING with exact next-session checks.

## Hard limits

- Do not run full 4-agent workflow for Class A tasks.
- Do not inspect unrelated files.
- Do not repeat known project history.
- Do not print long explanations.
- Do not produce more than needed for the task.
- Use existing memory/context only when directly relevant.

Safety: this workflow is PAPER-only. No broker orders, no LIVE enablement, no execution-mode change, no real square-off, no destructive DB mutation — at any step. If any agent reports a conflict or a frozen-file requirement, stop and report instead of guessing.
