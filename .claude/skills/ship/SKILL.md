---
name: ship
description: TradeKit ship pipeline — branch, commit, PR, merge via gh, deploy to the production server, and PROVE local + server + origin/main sit on the same commit. Trigger the FULL pipeline only on full-ship intent — "ship", "ship it", "deploy", "push to prod", "merge and deploy", "get this live", "make sure local and server are aligned". A bare "commit this" or "raise a PR" runs the pipeline ONLY up to that stage (its rules for branch base, --no-verify, and cert gates still apply); never continue to merge or deploy beyond what the user asked. Includes the parity-cert gate and the 09:15–15:30 IST deploy guard.
---

# /ship — commit → PR → merge → deploy → parity proof

One invocation takes the current working-tree changes all the way to production
**and ends with evidence**, because two past merges silently didn't land and the
same "fixed" bug was re-reported 3 times when local/server drifted.

Arguments: `/ship <branch-name> "<PR title>"` — if omitted, derive branch name
(`local-NNN` next number) and title from the diff.

Partial intent stops at the named stage: "commit this" → pipeline step 1 only;
"raise a PR" → steps 1–2; only full-ship intent runs steps 3–7. The hard rules
below apply to whichever steps run.

## Hard rules (learned the hard way — do not skip)

1. **Base every branch on fresh `origin/main`**, never on another feature branch.
   `git fetch origin && git checkout -b <branch> origin/main` (cherry-pick or stash-pop
   the working changes onto it if needed).
2. **`git commit --no-verify`** — the pre-commit hook false-positives on
   `indicator_model` for all commits (see CLAUDE.md). Only bypass consciously:
   confirm the staged diff does not actually touch `indicator_model`.
3. **Merges go through `gh` CLI, not the GitHub UI** (user authorized this).
   After merging, **verify via API** — never trust the command's exit code alone:
   ```bash
   gh pr view <num> --json state,mergedAt,mergeCommit   # state MUST be MERGED
   git fetch origin && git log origin/main -1 --oneline # merge commit MUST be visible
   ```
4. **Certification gate before merge** if the diff touches any parity-sensitive
   file (`strategy_runner.py`, `incremental_engine.py`, `indicators.py`,
   `entry_engine.py`, `regime_engine.py`, `signal_engine.py`, `data_engine.py`,
   `trade_state.py`): run replay cert (4 golden scenarios) + `python -m
   parity.test_restart_parity` + `python -m pytest tests/`. Frontend diff → `npx
   tsc --noEmit`. Report results in the PR body. One known pre-existing test
   failure is documented in memory (`tradekit-cert-and-env.md`) — do not count it
   as a new failure.
5. **Market-hours guard for deploy**: if now is 09:15–15:30 IST on a weekday,
   STOP before the server deploy and ask — restarting `trading-backend` kills the
   live engine mid-session. Outside market hours, proceed without asking.

## Pipeline

1. **Branch + commit**: base on `origin/main` (rule 1), stage only the files
   belonging to this change, commit with `--no-verify` (rule 2).
2. **PR**: `git push origin <branch>` then `gh pr create --base main`. Body =
   Files changed / Before → After / Validation run / Blast radius.
3. **Self-review**: read the full PR diff once, looking for scope creep and
   frozen-file (§16) violations. Fix or call out before merging.
4. **Merge + verify** (rule 3). Then delete the remote branch:
   `git push origin --delete <branch>`.
5. **Sync local**: `git checkout main && git pull`. If frontend files changed,
   `bash start-all.sh --rebuild` is required for the change to be visible locally —
   an un-rebuilt `.next` is the #1 cause of "still broken on local" false alarms.
6. **Deploy** (rule 5 guard first):
   ```bash
   ssh root@72.60.202.180 "cd ~/TradeKit && git pull && pm2 restart trading-backend"
   # only if frontend changed:
   ssh root@72.60.202.180 "cd ~/TradeKit/trading-ui && npm run build && pm2 restart trading-frontend"
   ```
7. **Parity proof — mandatory final step.** Emit this table with real values:

   | Where | Commit (`git rev-parse --short HEAD`) | Runtime check |
   |---|---|---|
   | origin/main | … | PR state = MERGED |
   | local | … | rebuilt: yes/no/n-a; spot-check endpoint if backend changed |
   | server | … (`ssh … git rev-parse --short HEAD`) | pm2 status + `curl -s 127.0.0.1:8000/api/v1/strategy/status` (with X-API-Key from `pythonbackend/.env`) returns 200 |

   All three commits must be identical. If the change affects expiry/symbol
   resolution, additionally compare the AUTO STRIKE PREVIEW source
   (`/api/v1/strategy/config?index=NIFTY`) on local vs server and state whether
   the resolved expiry matches — this exact field regressed 3 times in July 2026.

Never report "shipped" without step 7's table. A merge without the parity proof
is an unfinished ship.
