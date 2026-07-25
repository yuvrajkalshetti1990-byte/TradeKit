# A5 — UI verification (Project A) + A6 guardrail design note

## A5 — UI verification of two concurrent SIGNAL trades

Goal: confirm the display surfaces correctly render a SHORT on one strike and a LONG on a
disjoint strike simultaneously, with no single-side / single-trade-per-strike assumption.
Audit-and-fix display only.

Findings (code audit):

- **PinePnLTable.tsx** (`:146-201`) renders **per-strike**: `isShortActive = strike.lSig`,
  `isLongActive = strike.lSigLong === 2`, `entryPrice = strike.isLong ? epLong : ep`,
  `currentLots = (isLongActive||isLong) ? lotsLong : lotsShort`, floating P&L summed
  across strikes. Because state is per-strike and (under the disjoint-scope assumption)
  each strike hosts exactly one side, S2 renders SHORT and S4 renders LONG independently.
  `strike.currentTradeId` (singular) is correct — one trade per strike. ✅ No defect.
- **AccountSummary.tsx** (`:329-362`) renders **per-trade** from the active-trades list
  (`.filter(m => m.isActive && m.tradeId)`), each row keyed off its own `t.direction`
  (`s/b` flags derived per trade). Two concurrent trades → two rows. ✅ No defect.
- **StrikePricesTable.tsx** is the single-sourced per-strike table (table-snapshot);
  per-row LONG/SHORT actions are direction-parameterized. ✅ No defect.
- No global "strategy direction" badge or single-active-trade assumption was found in the
  strategy display path. MTM strategy scope is list-based over SIGNAL trades (Session 18).

Conclusion: **no display defect; no code change.** The UI already handles concurrent
LONG/SHORT because every strategy surface is per-strike or per-trade, and the disjoint-
scope assumption (A1) guarantees each strike hosts one side (so `currentTradeId` singular
and per-strike rendering remain correct).

**Browser smoke — NOT RUN** (no browser in the build env). Reviewer to confirm on desktop
+ one mobile viewport with both sides active: PinePnLTable shows S-side on one strike and
L-side on another; AccountSummary lists both active trades; MTM strategy scope sums both;
no row collapses or mislabels direction.

## A6 — guardrail design note (pre-implementation)

**A6 is a GUARDRAIL only, not a reconciliation implementation.** It adds a single
fail-closed readiness blocker — `SIDE_AWARE_RECON_REQUIRED` — that prevents *LIVE*
enablement of independent both-side trading until Project B (side-aware reconciliation)
ships. It introduces **no** reconciliation logic, no per-side verdict, no `strategy_side`
schema, no broker tagging, no adoption changes, and no modification to the existing
account-level reconciliation. Its entire behavior is: when LIVE routing is selected AND
both legs are enabled, surface an explicit blocker in the LIVE readiness gate so entries
cannot go LIVE — a mechanical enforcement of the PAPER-only boundary that A1–A5 already
rely on. All reconciliation ownership, identity, restart, adoption, and migration work
remains entirely in **Project B (B1–B3)**; A6 is the temporary fence that B3 removes. This
keeps the Project A / Project B boundary clean: Project A never absorbs a reconciliation
responsibility — it only refuses to go LIVE without one.
