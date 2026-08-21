# RCA 2026-08-21 — a stale pre-market quote poisoned the intra-bar low a stop reads

**Severity:** P0-class. A risk control fired against a price the session never printed.
**Impact observed:** one LIVE trade closed on a false `FIXED_SL`. Loss ₹29.25 (1 lot).
**Scope:** ALL shapes — STR straddles included. Not a C6 / single-leg issue.
**Status:** FIXED (`tick_processor.py`, extremes moved below the freshness gate).

---

## Timeline (NIFTY26AUG24300CE, LONG, 1 lot, CE_ONLY)

```
09:15:00  TICK_FIRST_QUOTE_RECEIVED | S3 | ltp=185.65     <- seeded the intra-bar extremes
09:15:00  TICK_GATE_BLOCK | S3 | ce_age=299.36 | pe_age=299.36 | block_sec=60
                                                          <- the SAME quote was 5 min STALE
09:15:02  TICK_GATE_CLEAR | S3 — fresh ticks restored
09:15:02  MARKET_OPEN_ENTRY_DECISION | ENTER | entry_price=100.25 | ce_first_ltp=100.25
09:15:02  EXECUTION_CONSISTENCY_OK | optionType=CE | legs=1
09:15:05  LIVE_ENTRY_FILL_CONFIRMED | entryPrice=99.4
09:15:08  C6_SINGLE_LEG_VALIDATION_EXIT | reason=FIXED_SL     <- stop 20 pts -> trigger 80.25
09:15:09  LIVE_EXIT_FILL_BOOKED | exitPrice=98.95 | realizedPnl=-29.25
```

A 20-point stop fired on a 0.45-point move, and the exit filled at 98.95 — you cannot
sell at 98.95 into a market at 80. The trigger price and the fill were mutually
impossible, which is what made this identifiable rather than "a fast market".

## Root cause

`tick_processor._tick_update` evaluated in this order:

```
  update tick_high / tick_low / ce_tick_* / pe_tick_*      <- ran FIRST, on ANY quote
  Phase 1 tick-freshness gate  -> if stale: TICK_GATE_BLOCK; continue
  resolve_risk_ohlc(...) -> exit engine reads r_high / r_low
```

The running extremes were latched from **any** quote — including one the freshness gate
was about to reject. At 09:15:00 the S3 quote was 299 seconds old (a pre-market
snapshot, not a session trade) and it seeded `ce_tick_low` with a price below the stop
trigger. The gate then correctly froze that tick and `continue`d — **but the poisoned
low was already stored.**

Extremes reset only on a new bar (`_update_strike_data`) or `daily_reset()`. The 09:15
bar had not closed, so one stale seed governed the entire first bar of the session.

Two seconds later the entry opened at `epLong=100.25` and the next fresh tick evaluated:

```python
cond_sl = long_fixed_sl > 0 and r_low <= epLong - long_fixed_sl
#          20 > 0          and  <stale pre-market low>  <= 80.25    -> True
```

The exit order was then priced off the REAL current LTP (~100), producing the
impossible trigger/fill pair.

## Why it was not caught earlier

* The freshness gate did its job — it logged `TICK_GATE_BLOCK` and blocked trading on
  that tick. Nothing looked broken. The damage was the *side effect* that had already
  happened one block earlier.
* Realized P&L was computed from broker fills, so the P&L was correct. Only the exit
  REASON was wrong, and a small loss on a 1-lot validation trade invites no scrutiny.
* The window is narrow: it needs a stale seed and a position opened in the same bar.
  The 09:15 market-open forced entry hits both conditions by construction, which is
  why a feature designed to trade the open is the maximum-exposure path.

## Fix

The extremes block moved from above the gate to below it. Only quotes that pass
freshness may define an intra-bar extreme, for the combined (STR) pair and the per-leg
(CE/PE) pairs alike. No other behavior changed:

* the display LTP still updates from stale quotes, still flagged `tick_stale` for the UI
* `mtm_trusted` still drops while frozen
* open positions are still never force-exited on a stale price
* `TICK_FIRST_QUOTE_RECEIVED` now means "first FRESH quote this bar" — the stale-seeded
  variant was never a meaningful signal

## Verification

* `tests/test_stale_tick_extreme_poisoning.py` — 8 tests, **all 8 fail without the fix**:
  the stale tick sets no extreme at all; the production stale→fresh sequence leaves only
  fresh prices; `resolve_risk_ohlc` never surfaces the stale value for STR / CE / PE; the
  incident's `cond_sl` no longer fires (and the test asserts the poisoned value WOULD
  have fired it, so the test has teeth); display LTP still updates while stale; and an
  AST invariant that every extreme assignment sits below the gate's `continue`, so no
  future edit can reintroduce it.
* `tests/test_ws_parallel_warmup_gate.py` harness updated to seed tick-ARRIVAL
  timestamps. Those tests are about the WARMUP gate; with no arrival times the harness
  reads as stale and legitimately writes no extremes now. The assertions are unchanged —
  only the precondition was made explicit. **They were previously passing *because* a
  stale quote could reach the risk series.**
* Full suite: 2716 passed; 1 pre-existing failure (`test_egress_ip_proof_match`,
  network-dependent, fails identically on `main`).
* Replay certification: 4/4 golden scenarios, 375 bars each, **hashes byte-identical to
  `main`** (the tick path is not exercised by replay).
* Restart parity: PASS.

## Evidence contamination — READ BEFORE USING THE C6 VALIDATION RESULTS

The 2026-08-20 supervised LIVE validation ran on the defective code.
`docs/BLOCKER_SINGLE_LEG_LIVE_RECONCILIATION.md` records three runs; the **exit reason**
of any of them may have been produced by a poisoned extreme.

Specifically, run 1 (PE_ONLY, S5 24400) exited on `FIXED_TARGET` 3 seconds after entry.
A stale *high* trips a fixed target exactly as a stale low trips a stop. The operator
independently observed that the PE genuinely traded to ~219 against a 213.90 trigger, so
that target **may well have been legitimate**.

**Mark it POTENTIALLY CONTAMINATED, not invalid.** There is no logged `pe_tick_high`
value to settle it either way, and asserting either conclusion would be inventing
evidence.

What those runs still prove, unaffected by this defect — these depend on entry
construction and broker state, not on the intra-bar extremes:

* the broker held exactly one leg on every run (one BUY + one SELL, same symbol, 65 qty)
* `EXECUTION_CONSISTENCY_OK legs=1` on every run
* both shapes reach the broker; both exit paths flatten a single leg
* reconciliation CLEAN and flat afterwards

What is now in doubt: **the exit REASONS**, and therefore any claim about how the risk
controls behaved on a single leg. That part of the validation needs re-running on the
fixed build.

## Follow-ups (not in this change)

* **Log the extreme values on a risk-control exit.** `FIXED_SL` / `FIXED_TARGET` should
  record the `r_high` / `r_low` that fired them. This RCA required inferring the trigger
  from an impossible fill; one log line would have made it immediate.
* `docs/FINDING_RISK_ANCHOR_VS_FILL.md` — separate open finding: anchors measure the
  decision price, not the fill. Independent of this defect.
