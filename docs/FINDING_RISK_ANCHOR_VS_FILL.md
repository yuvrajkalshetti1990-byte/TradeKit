# FINDING — risk anchors measure the DECISION price, not the BROKER FILL

**Status:** OPEN — documented, not fixed. No code change accompanies this file.
**Raised by:** 2026-08-20 supervised LIVE validation, run 1 (PE_ONLY, S5 24400).
**Applies to:** every LIVE trade — **STR straddles equally**. This is NOT a single-leg
or C6 issue; it was simply visible there because the operator was watching one leg.
**Does not affect:** PAPER (no fill exists; decision price IS the trade price).

---

## What happens

`epLong` / `ep` — the anchors that fixed SL, fixed target and TSL measure from — are set
at decision time from the live LTP (`entry_coordinator.py`, `trade_entry_price`). The
broker then fills at a different price. Nothing moves the anchor afterwards.

PR #156 made `trades.entry_price` follow the broker fill. It deliberately did **not**
touch the in-memory anchor, and the anchor is what the exit engine reads.

### The observed trade

```
203.90   epLong anchor          decision-time PE LTP at 09:15:11
207.65   actual BUY fill        MARKET order at the open — 3.75 against
213.90   target trigger         anchor + 10; the PE reached ~219, so it fired CORRECTLY
210.10   actual SELL fill       marketable LIMIT, crossed the spread
─────
  2.45   realized               = Rs.159.25 on 65 qty
```

The operator configured a **10-point** target and realized **2.45**. Nothing
malfunctioned: the target logic is correct and leg-aware (`resolve_risk_ohlc` selected
the PE series — verified). The gap is entirely execution cost measured against the wrong
reference.

## Why it matters

The configured risk numbers do not mean what they appear to mean:

```
real gain  ~=  target - (entry slippage) - (exit spread crossing)
real loss  ~=  stop   + (entry slippage) + (exit spread crossing)
```

Both costs push the SAME direction — they shrink wins and enlarge losses. With a
10-point target on a ~200 premium at the open, ~7.5 of the 10 points were consumed.
A 10-point stop would have lost ~18.

The asymmetry is structural, not bad luck:

* **Entry** is a MARKET order (PR #97) — slippage is whatever the book gives. Observed
  3.75 at 09:15, 0.50 mid-session. Open volatility dominates.
* **Exit** is a deliberately marketable LIMIT (`_EXIT_MARKETABLE_PCT = 0.03`, RC1 from the
  2026-07-17 naked-leg incident) priced through the spread by the deeper of 3% of LTP or
  15 ticks. At a 214 premium that is ~6.4 points of intended give-up; the observed fill
  recovered part of it, costing ~3.8 net.

Neither mechanism is wrong. Both are deliberate and both should stay. The defect is that
the risk controls do not account for them, because they anchor to a price that was never
paid.

## Options (not decided)

1. **Re-anchor to the fill.** On `LIVE_ENTRY_FILL_CONFIRMED`, move `ep`/`epLong` to the
   broker average. Makes SL/target mean what they say. Risk: mutates a live position's
   risk anchor mid-flight; a trade that already exited before confirmation (observed —
   see PR #156) must not be re-anchored; PAPER must be unaffected; straddle behavior
   changes the day it ships, so it needs replay + restart certification.
2. **Leave the anchor, document the arithmetic**, and let operators size targets/stops
   with execution cost included (see below). Zero code risk, permanent footgun.
3. **Surface it** — show configured vs effective SL/target in the UI from the fill once
   known. Informational only, no behavior change.

Option 1 is the honest fix. It is NOT a small change and must not be bundled into C6
work.

## Interim operator guidance

Until an option is chosen, size around the cost. At a premium `P` (per leg):

```
exit crossing  ~=  max(0.03 x P, 0.75)      # 15 ticks floor
entry slippage ~=  3-4 pts at 09:15, <1 pt mid-session
round trip     ~=  crossing + slippage      # ~8 pts at P=200 at the open
                                            # ~3 pts at P=140 mid-session
```

So a target of `10 + round_trip` is needed to actually capture 10 points, and a stop of
`S` will actually cost about `S + round_trip`.

## Related

* PR #156 — `trades.entry_price` now follows the fill (the recorded price; NOT the anchor).
* `docs/BLOCKER_SINGLE_LEG_LIVE_RECONCILIATION.md` — the 2026-08-20 validation session.
* `_EXIT_MARKETABLE_PCT` / `_EXIT_MARKETABLE_MIN_TICKS` in `execution_service.py` (RC1).
* Trade-row `highest_high` is written from the COMBINED series even for a single-leg
  trade (observed 312.15 on a PE trade anchored at 203.90). It is metadata and is NOT
  what the exit engine reads — `resolve_risk_ohlc` correctly selected the PE series.
  Cosmetic, but it misleads anyone reading the row. Separate, minor.
