# M1 — First Real Zerodha Submit Runbook (operational, day-of)

> **This is a runbook only. It does NOT grant approval for a real submit.**
> One supervised order. CLI-only. All gates default-OFF. Abort on any deviation.
> Design rationale lives in `docs/live_6b_manual_submit_plan.md`; this file is the
> day-of execution checklist.

---

## 0. Scope and standing constraints

- Runbook only — executing it is **not** authorization to place a real order.
- **Real submit remains BLOCKED** until ALL of the following hold at the moment of
  submit: same-session Zerodha token validation, a fresh market-open preflight
  returning `go=true`, clean live DB tables, live operator supervision, controlled
  code-gate approval, the env gate, and the exact confirmation phrase.
- `LIVE_SEND_CAPABILITY_IMPLEMENTED=True` is a **separate M1 code gate**. It is `False`
  in `main` and **must not be changed in this docs PR** — flipping it is its own
  approved, controlled build step.
- **Out of scope:** RAW_CAPTURE / the Replay Harness (`PHASE2_REPLAY_DESIGN.md`),
  StrategyRunner LIVE, and any UI LIVE controls.
- PAPER trading, MTM, QTP/manual behavior, and DB schema are unchanged by M1.

Placeholders used below (fill in at runtime; never commit real values):
`<ZERODHA_CLIENT_ID>`, `<STATIC_SERVER_IP>`, `<M1_DATE>`, `<WEEKLY_EXPIRY>`, `<ATM_STRIKE>`.

---

## 1. Candidate (decide T-1, confirm day-of)

- Underlying **NIFTY**, expiry `<WEEKLY_EXPIRY>`, strike `<ATM_STRIKE>` (near-ATM),
  option type **CE**, side **BUY**, **1 lot**, product **MIS**, validity **DAY**,
  order type **LIMIT**.
- Limit price = far-safe proposal: `LTP − max(5% of LTP, ₹5, 20 ticks)`, rounded down
  to the tick grid; classification must read `FAR_SAFE_RESTING` (a resting BUY LIMIT
  that should NOT fill). This is a safety proposal, not a trading decision.
- Resolved NIFTY lot size must be **65** (abort on stale 75).

---

## 2. Pre-day (T-1)

1. Confirm operator availability during market hours; Kite terminal open in parallel
   for manual fallback.
2. Refresh the Zerodha instruments master if older than ~1 week (lot must resolve = 65).
3. Confirm the deployment commit on the execution host `<STATIC_SERVER_IP>` matches the
   intended commit.

---

## 3. Day-of, BEFORE market (≈09:00 IST on `<M1_DATE>`)

> Zerodha access tokens expire daily — a prior day's VALID status is stale.

1. Complete Zerodha login so the broker-registry account `<ZERODHA_CLIENT_ID>`
   (`strategyExecution` role) shows `tokenStatus: VALID` **this session**. Verify via
   the registry list endpoint (read-only); do not rely on the slower per-account
   validate endpoint.
2. Confirm live DB tables are all **0**: `live_orders`, `live_order_events`,
   `broker_fills`, `live_reconciliation_state`.
3. Confirm reconciliation is **CLEAN** and there are **no open** `live_orders`.
4. Confirm backend online and execution host is the intended one.

---

## 4. Market open (≥09:20 IST) — rehearsal (no gate, no phrase)

1. Run **preflight-only**:
   ```
   live6b_manual_submit.py --preflight-only \
     --underlying NIFTY --expiry <WEEKLY_EXPIRY> --strike <ATM_STRIKE> \
     --option-type CE --side BUY --lots 1 --limit-price 1 \
     --product MIS --validity DAY
   ```
   Require: `go=true`, a selected provider, fresh LTP (`sessionState=NORMAL_OPEN`),
   `tickAligned=true`, `fillRiskAssessment=FAR_SAFE_RESTING`.
2. Run a **dry-run** (no real send) to confirm: token source resolves to the registry
   `strategyExecution` account (not a divergent env account), the traceability tag
   format `LIVE6B<8-hex>`, and which gates fire. A token-source mismatch must fail
   closed (`MANUAL_SUBMIT_TOKEN_SOURCE_MISMATCH`) before any broker call.

---

## 5. Real submit — ONLY after §3–§4 all green AND explicit in-the-moment approval

1. Approve and apply the controlled code-gate flip
   `LIVE_SEND_CAPABILITY_IMPLEMENTED=True` in the dedicated 6B build (separate approval;
   not part of any docs change).
2. Set env `ZERODHA_MANUAL_SUBMIT_TEST_ENABLED=true` **for that operator terminal only**
   (never default, never in shared config).
3. Run the submit with the exact confirmation phrase
   `I_UNDERSTAND_THIS_WILL_PLACE_A_REAL_ZERODHA_ORDER`; type-confirm the printed order
   (instrument, side, qty, type, limit price) — payload must match the approved order.
4. Capture the `broker_order_id`. Run the narrow **read-only order-status check** for
   that one order only. Expected: order **resting (not filled)** — the far-safe limit.

---

## 6. Exit / square-off (defined BEFORE submit)

1. **Resting (expected):** cancel via the gated cancel function; confirm `CANCELLED`
   via broker status; append events.
2. **Unexpectedly filled:** a real position exists → square off BUY 1 → SELL 1 via the
   same gated path; mark closed only on a confirmed broker fill.
3. **Cancel fails / state ambiguous:** persist `RECONCILIATION_REQUIRED`; the operator
   manually cancels/flattens in the Kite terminal; reconcile; **no further orders that
   session**.
4. No automatic StrategyRunner square-off anywhere.

---

## 7. Hard stops (abort; no further orders this session)

Token invalid/stale · resolver not READY · NIFTY lot ≠ 65 · reconciliation not CLEAN ·
any open/unknown `live_order` · payload ≠ approved order · DB cannot create/transition/
persist `broker_order_id` · duplicate `broker_order_id` · ambiguous/timeout broker
response · broker fill mismatch · cancel/square-off unavailable.

---

## 8. Always-off invariants

No UI button · no API submit route · no StrategyRunner submit path · PAPER unchanged ·
MTM untouched · generic send-capable adapter stays hard-disabled · DB schema unchanged.

---

## 9. Remaining blockers before M1 real submit

1. Same-session Zerodha token re-validation on `<M1_DATE>` morning (daily expiry).
2. Fresh market-open preflight `go=true` on `<M1_DATE>`.
3. Approved, controlled flip of `LIVE_SEND_CAPABILITY_IMPLEMENTED` + env gate + exact
   confirmation phrase.
4. Live operator supervision with the Kite terminal open for manual fallback.

**Real submit remains a separate, explicit, in-the-moment approval — not granted by
this document.**
