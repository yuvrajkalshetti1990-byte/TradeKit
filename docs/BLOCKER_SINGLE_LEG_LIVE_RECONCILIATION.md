# BLOCKER — LIVE broker reconciliation assumes a two-leg position

**Status:** OPEN — but the reconciliation half is now FIXED. See
"C6 Phase 2 — what changed" at the bottom. The `SINGLE_LEG_LIVE_BLOCKED` guard
**remains in force**: three non-reconciliation two-leg assumptions still stand, and the
guard is not lifted until they are also fixed and a supervised LIVE session certifies it.

**Blocks CE_ONLY / PE_ONLY in **LIVE** execution mode.**
**Raised by:** anchor-consumption audit for Fix B (`ep` / `epLong` / `hh` / `ll`), 2026-08-10.
**Deliberately NOT fixed in Fix B** — recorded here as a separate follow-up per operator instruction.
**Does not affect:** PAPER mode, or STRADDLE (`openingTradeMode = BOTH`) in any mode.

---

## What is wrong

`strategy_runner.py` (~lines 460–485, `_reconcile_with_broker`) reconciles engine
state against broker positions on the assumption that a strategy position is
**always CE + PE**. Opening Trade Mode (PR #141) made single-leg strategy
positions possible; this code was not updated.

Three concrete defects:

1. **False flat-detection resets a real position.**
   ```python
   if strike.lSig == -1:
       if not ce_pos or not pe_pos:
           logger.warning("RECONCILIATION: Engine SHORT but Broker flat. Resetting to flat.")
           strike.lSig = 0
           strike.ep = None
   ```
   A CE_ONLY short holds **only** a CE position. `pe_pos` is legitimately `None`,
   so the guard reads "Broker flat" and **wipes engine state for a position that
   is actually open at the broker**. The result is an orphaned live leg the engine
   no longer knows about — the same failure class as the 2026-07-16 naked-leg RCA.
   The long branch (`if strike.lSigLong == 2: if not ce_pos and not pe_pos`) uses
   `and`, so it is safer, but is still not leg-aware.

2. **Adoption builds a combined entry price for a single-leg fill.**
   ```python
   ce_avg = abs(ce_pos['buyAvg'] or ce_pos['sellAvg'])
   pe_avg = abs(pe_pos['buyAvg'] or pe_pos['sellAvg'])
   strike.ep = ce_avg + pe_avg
   ```
   For a single-leg position this must be that leg's average alone. After Fix B,
   `ep` is the **risk anchor**, so a wrong value here directly mis-places fixed SL,
   target and TSL.

3. **Adoption cannot represent a single leg at all.** The flat→SHORT adoption
   branch requires `ce_pos and pe_pos and ce_pos['netQty'] < 0 and pe_pos['netQty'] < 0`.
   A broker-held single-leg short can never be adopted, and
   `strike.active_option_type` is never set on this path — so the Fix B resolver
   falls back to `STR` and compares a leg-priced `ep` against combined H/L.

## Why Fix B does not fix it

Fix B changes what the anchors *mean*; this code invents anchors from broker
state on a different path. It is a distinct ownership chain
(`broker positions → reconciliation → strike state`) with its own LIVE-only
blast radius, and it was explicitly scoped out.

Fix B is **safe as shipped** because it does not touch this path and PAPER never
reaches it.

## Required before CE_ONLY / PE_ONLY runs LIVE

- [x] Make flat-detection leg-aware — **resolved by deletion.** The whole Fyers block is
      gone (it read the wrong broker entirely); shape awareness lives in Chain B.
- [x] Set `strike.ep` / `epLong` from the held leg's average — **moot.** Nothing writes
      anchors from broker state any more; `ep`/`epLong` are owned solely by the entry
      path and by restart rehydration from the trade row (`recovery_service.py:316`).
- [x] Set `strike.active_option_type` on every adoption path — **moot.** The phantom
      adoption path that bypassed it no longer exists.
- [x] Fail **closed** rather than silently resetting to flat — shape defects are BLOCKING
      mismatches; `UNKNOWN` (unfetched book, unestablished qty) is also blocking. Nothing
      auto-repairs, nothing auto-adopts.
- [x] Reconciliation test coverage for all three modes — `tests/test_c6_shape_reconciliation.py`
      (30 tests) and `tests/test_position_shape.py` (42 tests). Placed there rather than
      in `test_leg_risk_controls.py`: that file owns risk anchors, this owns reconciliation.

### Still required — the guard stays until ALL of these are done

- [x] **Phase 3A** — `_live_exit` no longer falls back to CE+PE when the trade is absent
      from `active_trades`. The exit leg set is derived from that trade's ENTRY rows in
      `live_orders` (`position_shape.resolve_exit_leg_set`), falls back to
      `trades.option_type`, and REFUSES (`EXIT_SHAPE_UNKNOWN`, runbook §7) rather than
      guessing a straddle. The PAPER twin — `resolve_exit_price` settling a leg at the
      COMBINED close — is fixed with the same shape hint.
- [x] **Phase 3B** — `execution_consistency_validator.py` expected leg count is derived
      from `trades.option_type` via `legs_of_shape` instead of the hardcoded
      `len(legs) < 2`. `!=` also catches duplicate/extra legs, which `< 2` never could.
      STRADDLE byte-identical; still detect-only.
- [x] **Phase 3C** — `zerodha_strategy_cert.py` certifies the shape the config would
      actually send. It now derives `option_type` from `config.<side>.opening_trade_mode`
      through the same `opening_option_type` mapper the entry path uses, passes it to
      `_build_live_legs`, and keys all five phase dicts by the certified legs with
      `passed = all(...)`. The report states `optionType`, `legsCertified` and
      `openingTradeMode`, so a passing cert says WHAT passed. `CERT_MISSING_LEG` — which
      was dead code, since `option_type` was never passed and the builder always produced
      both legs — now fires when an EXPECTED leg is absent, and a new
      `CERT_UNEXPECTED_LEG` catches the reverse. An explicit `option_type` argument lets
      an operator certify the STR signal-entry path while the opening mode is single-leg.
      STRADDLE byte-identical: the whole LIVE-11A suite passes unmodified.
- [x] A supervised LIVE session with `openingTradeMode = CE_ONLY` on one side —
      **done 2026-08-20** (CE_ONLY ×2 and PE_ONLY ×1, real Zerodha fills). See
      "Supervised LIVE validation — 2026-08-20" below. **The guard does NOT lift on
      this alone**: two gaps that section states explicitly remain open.

**All four layers now agree on shape** — reconciliation (what exists), exit (what to
close), the validator (does reality match expectation), certification (is this safe to
authorise). Each reads the same `position_shape.legs_of_shape`. What remains before the
guard can be lifted is runtime evidence, not code: the PAPER session, the CLEAN
reconciliation across a real Zerodha book, and the supervised LIVE session below.

## Interim operating guidance — ENFORCED IN CODE

`openingTradeMode = CE_ONLY | PE_ONLY` is **PAPER-only** until the above is done.
This is no longer a convention: `ExecutionService.execute_entry` fails closed.

```
SR_ENTRY_BLOCKED | reason=SINGLE_LEG_LIVE_NOT_CERTIFIED | mode=LIVE | optionType=CE
-> OrderResult(accepted=False, error_code="SINGLE_LEG_LIVE_BLOCKED")
```

Guard properties (all asserted in `tests/test_single_leg_live_blocked.py`, 22 tests):

* Sits **after** the PAPER short-circuit, so PAPER CE_ONLY/PE_ONLY is untouched.
* Sits **before** `_live_entry`, therefore before `_readiness_ok`,
  `_build_live_legs` and any broker submission. Ordering proven via AST — no
  order is ever constructed, let alone sent.
* A blocked LIVE entry **never falls back to PAPER** (that would fake a position).
* **ENTRY only.** `execute_exit` is deliberately NOT guarded: an already-open
  single-leg position must always be flattenable. Guarding exits would trap a
  real position at the broker — strictly worse than the bug this file describes.
* LIVE `BOTH`/`STR`/absent `option_type` reach the normal path unchanged.

**Lift the guard only together with the checklist above**, in one change: the
guard and the reconciliation defect are two halves of the same contract.

`BOTH` (straddle) is unaffected and unchanged in every mode.

Related: `docs/AUDIT_SINGLE_LEG_STRIKE_SELECTION.md`,
`docs/IMPL_PLAN_OPENING_TRADE_MODE.md`, CLAUDE.md §13 (broker/LIVE rules).

---

## C6 Phase 2 — what changed (2026-08-11)

The audit found the defect was worse, and differently shaped, than described above.

**There were two reconcilers, not one.**

* **Chain A** — `strategy_runner.py:419-484`, inline in `start()` (there was never a
  function called `_reconcile_with_broker`; the name lived only in comments). It read
  positions from the **market-data broker**, where no strategy order is ever placed. Its
  symbol→position map was therefore empty for every strategy symbol on every start, so
  `not ce_pos or not pe_pos` read "Broker flat" for **straddles too** — the failure it
  existed to prevent was one it could cause. It persisted no verdict and gated nothing.
  Its flat→SHORT "adoption" wrote `lSig`/`ep` with no `trade_id`, no trade row and no
  `active_trades` entry. **RETIRED — deleted, not repaired.**
* **Chain B** — `live_reconciliation.py` + `live_lifecycle_runtime.py`, against the
  Zerodha execution account, comparing broker net-qty per symbol to `broker_fills`
  truth, persisting a verdict that actually gates submits. Already **fully leg-agnostic**
  — it never paired CE with PE. **Now the sole LIVE reconciliation authority.**

**Chain B's real gap was different** and is what Phase 2 closed: it compared fills to
positions, which answers "does the broker agree with our fills?" but not "is the broker
holding the shape this trade opened?" — a leg that was never opened has no fills to
disagree with. New `app/strategy/position_shape.py` supplies that comparison, fed by an
expected-shape ledger built from `trades.option_type` + `live_orders.filled_qty`.

**Two pre-existing defects were fixed as a side effect:**

1. Chain A queried the wrong broker (above).
2. `_reconcile_paper_active_trades_on_recovery` was **unreachable in production**. Its
   only call site sat in the `else` of `if self.config.trading_mode == "live"`, and the
   shipped config is `tradingMode: "live"` — that field is the DATA mode (live|paper|
   replay), orthogonal to `executionMode`. Chain A ran in its place. Now hoisted and
   guarded on `CRASH_RECOVERY` alone.

**Verdict vocabulary:** no new status enum. The seven states are mismatch *types*
(`SHAPE_MISSING_EXPECTED_LEG`, `SHAPE_UNEXPECTED_LEG`, `SHAPE_WRONG_POSITION_SHAPE`,
`SHAPE_QUANTITY_MISMATCH`, `SHAPE_UNKNOWN`) rolling up into the four existing persisted
statuses. `MANUAL_INTERVENTION_REQUIRED` stays where it was — a transport fact
(creds/fetch failure), not a shape fact. **No DB change.**

**Expected quantity comes from broker-fill truth, never config.** `resolve_lots` is
leg-scoped and mutable mid-session (per-strike lots, `bb888e4`); re-deriving an open
position's size from it would fabricate a `QUANTITY_MISMATCH` the moment an operator
edits a lot override. Pinned by `test_config_lot_change_cannot_move_the_expectation`.

**Severity:** `SHAPE_QUANTITY_MISMATCH` is **BLOCKING** (these positions are
strategy-owned by construction). The per-symbol `POSITION_QTY_MISMATCH` keeps its
**WARN** severity for symbols with no strategy linkage — an operator's own position must
not block the strategy.

**Detect only.** Nothing adopts, repairs or flattens.

---

## Supervised LIVE validation — 2026-08-20

Three single-leg LIVE trades on real Zerodha fills, on the temporary
`c6-single-leg-live-validation` branch (`56a8e0d`, then `6e0fe69`). Operator: yuvi.
Authorization was granted per-run through the in-process supervised-validation gate
(1 lot / 1 strike / 1 open position) and revoked after each run.

### Runs

| # | time | shape | strike | lots | entry (fill) | exit (fill) | exit reason | P&L |
|---|------|-------|--------|------|--------------|-------------|-------------|-----|
| 1 | 09:15:11 | PE_ONLY LONG | S5 24400 | 1 | 207.65 | 210.10 | FIXED_TARGET (auto) | +₹159.25 |
| 2 | 10:40:00 | CE_ONLY LONG | S1 24100 | 1 | 202.60 | 203.05 | SQUARE_OFF (manual) | +₹29.25 |
| 3 | 11:00:00 | CE_ONLY LONG | S2 24200 | 1 | 138.80 | 138.25 | STRUCTURE_BREAK (auto) | −₹35.75 |

Net +₹152.75. Every run: `outcome=ENTER` within ~1s of arming, both CE and PE session
ticks valid (the gate requires both legs even for a single-leg shape).

### What is PROVEN

* **The broker held exactly one leg, every time.** `live_orders` shows one BUY and one
  SELL on the same option symbol, 65 qty each, no opposite leg on any run.
  `EXECUTION_CONSISTENCY_OK | optionType=CE|PE | legs=1` fired independently each time.
* **Both shapes execute LIVE.** CE_ONLY ×2, PE_ONLY ×1, through the unchanged
  `_live_entry → _live_two_leg → _build_live_legs` path.
* **Both exit paths work on a single leg.** Automatic (FIXED_TARGET, STRUCTURE_BREAK)
  and operator (`SQUARE_OFF` / `MANUAL_BOOK`). No `EXIT_SHAPE_UNKNOWN`, no
  `EXIT_QTY_FALLBACK_RECOMPUTE`, no `LIVE_EXIT_BOOK_LEG_UNMATCHED`. This confirms the
  deliberate choice to leave `execute_exit` unguarded: an open single-leg position was
  flattenable on demand.
* **Flat after every run**, engine and broker agreeing; no orphaned leg.
* **No hard-stop condition fired** on any run.

### What this session ALSO found (fixed, PR #156)

Run 1 exposed that `trades.entry_price` never received the broker fill:
`db.models.save_trade` writes `entry_price` only on INSERT, so
`LIVE_ENTRY_FILL_CONFIRMED` was a no-op on the row for EVERY LIVE trade of EVERY shape.
Run 1's row read `entry 203.90 / exit 210.10 / realized 159.25` — the price columns imply
₹403, a 2.5× overstatement. Not shape-related; straddles were equally affected.

Fixed by `db.live_models.set_trade_entry_price` (additive UPDATE, off the frozen
`save_trade` path) + status-correct persistence in `live_fill_bridge`. Runs 2 and 3 both
recorded the fill correctly (`persisted=True`), and run 3 did so in the exact adverse
ordering — exit triggered 11:00:01, entry fill confirmed 11:00:04 — with the row
arithmetic `(138.25 − 138.80) × 65 = −₹35.75` matching `realized_pnl` exactly.

### What is NOT proven — the guard stays until these are closed

1. **Reconciliation against an OPEN single-leg position.** This is the exact defect the
   blocker was raised about, and it was never exercised. The three positions lived 3s,
   54s and 1s. Worse, the `CLEAN` verdicts sampled during run 3 carried
   `checkedAt=2026-08-20T04:56:48Z` (10:26 IST) — the *persisted* verdict from before the
   trade, not a fresh comparison against a broker book holding one leg. No reconciliation
   pass has ever run against an open single-leg position.

2. **Restart with an open single-leg position.** Never attempted. Restart churn around
   two-leg positions is what produced the 2026-07-16/17 orphans and a naked leg; the
   single-leg equivalent is untested.

**Why the positions would not hold, and how to get this evidence.** A *mid-session*
forced entry cannot be held: `ignore_logic` bypasses the ENTRY signal but not the EXIT
engine, which evaluates on the next tick. `STRUCTURE_BREAK` reads the COMBINED synthetic
straddle close (not the held leg), and mid-session that condition is frequently already
true before the entry — run 3 exited one second after entering, with SL 30 / target 60
never in play. Widening the risk parameters does not help. The evidence needs a genuine
**09:15 market-open** forced entry, where structure is not yet established, with a wide
target, left alone for 10–15 minutes, sampling a FRESH reconciliation while open.

### Environment

Zerodha LIVE, NIFTY 26AUG expiry, lot size 65, `maxLotsPerOrder=1`. Kill switch
disengaged, execution armed, static IP allowlisted, reconciliation CLEAN at session
start, E-Stop off throughout. Backend `6e0fe69` for runs 2–3 (`56a8e0d` for run 1, which
predates PR #156).

### Unrelated defects observed (separate PRs, not blockers)

* **Day-open confirmation lost across a mid-session restart.** `day_open` survives
  rehydration but `day_open_source` / `day_open_confirmed` come back `None` / `False`
  (`DAY_OPEN_RESTORED | source=None | confirmed=False` at 10:50:30, while the persisted
  row read `REST_CANDLE_0915 / 1` a minute later once the next bar re-derived it). Cost:
  `NOT_READY_dayOpenOk` blocks normal signal LIVE entries for up to one candle after every
  restart — and a config save during market hours always restarts the engine. Forced
  entries are unaffected (they relax `day_open_ok`). Root cause not yet established.
* **`FORENSIC_*` diagnostics log at `CRITICAL`**, including
  `FORENSIC_DATE_FORMAT ... formats_match=False`, which reads as a failure but is routine.
