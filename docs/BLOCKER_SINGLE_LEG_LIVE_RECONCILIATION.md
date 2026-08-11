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
- [ ] A supervised LIVE session with `openingTradeMode = CE_ONLY` on one side.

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
