# BLOCKER — LIVE broker reconciliation assumes a two-leg position

**Status:** OPEN. Blocks CE_ONLY / PE_ONLY in **LIVE** execution mode.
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

- [ ] Make flat-detection leg-aware: a CE_ONLY position checks `ce_pos` only; PE_ONLY checks `pe_pos` only.
- [ ] Set `strike.ep` / `epLong` from the **held leg's** average for a single-leg position.
- [ ] Set `strike.active_option_type` on every adoption path, so the risk series survives reconciliation as it now survives restart.
- [ ] Support adopting a broker-held single-leg position, or fail **closed** and loudly rather than silently resetting to flat.
- [ ] Extend `tests/test_leg_risk_controls.py` with reconciliation cases for all three modes.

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
