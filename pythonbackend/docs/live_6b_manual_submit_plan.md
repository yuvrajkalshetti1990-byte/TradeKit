# LIVE-6B — One Manual Controlled Zerodha Real-Submit Test Path (DESIGN / PLAN ONLY)

> Status: **PLAN ONLY — no code, no order, no LIVE enablement.** This document
> specifies the exact one-order real-submit test so implementation can be approved
> separately. Builds on LIVE-2/2A/5A/6A/7/8/9/9B/10.

---

## 0. Intent
Place **exactly one** real Zerodha order, by an operator, through a hidden test-only
path — proving the real submit + `broker_order_id` ownership + acknowledgement +
cancel lifecycle with **near-zero fill risk**, and proving the entire rest of the
system stays LIVE-disabled and StrategyRunner-free.

---

## 1. Proposed test order (PART A)
| Field | Value | Why |
|-------|-------|-----|
| broker | **ZERODHA** only | only sanctioned strategy-exec broker |
| source | **MANUAL_TEST_ONLY** | never STRATEGY/QTP/MANUAL runtime |
| index / underlying | **NIFTY** only | resolver + lot guard proven |
| instrument | one liquid current-week NIFTY option resolved from the Zerodha master | real, validated tradingsymbol/token |
| side | **BUY** | buy-side risk = premium only; no short-margin/assignment risk |
| quantity | **exactly 1 lot = 65** | smallest unit; matches LIVE-2A guard |
| **order type** | **LIMIT, far below market (will NOT fill)** | first real order must avoid an actual fill/open position |
| limit price | tick-aligned price well below LTP (e.g. ≤ 50% of LTP, ≥ ₹0.05) | rests unfilled; cancel-able; minimal premium blocked |
| product | **MIS** | intraday, auto-flat safety |
| validity | **DAY** | |

**Order-type decision — LIMIT (far-safe), not MARKET.** Rationale: the very first
real broker submit must validate **submit → broker_order_id → ACK → cancel** without
creating a real position. A far-below BUY LIMIT rests in the book and is cancelled;
no fill, no P&L, no square-off-of-a-real-position needed. MARKET (immediate fill) is
explicitly deferred to a later **LIVE-6C** fill-lifecycle test, only after 6B passes.

---

## 2. Enablement gate (PART B)
Triple gate — all required, all default-off:
1. **`LIVE_SEND_CAPABILITY_IMPLEMENTED`** (LIVE-6A source constant) — must be flipped
   to `True` *only inside the 6B implementation branch*; stays `False` until then.
2. **`ZERODHA_MANUAL_SUBMIT_TEST_ENABLED=false`** (new env flag, default false) —
   separate from `ZERODHA_LIVE_EXECUTION_ENABLED`; must be explicitly set for the
   test process only.
3. **Confirmation text in the request body**, exact match required:
   `I_UNDERSTAND_THIS_WILL_PLACE_A_REAL_ZERODHA_ORDER`

Hard rules: **no UI button** (default), **no StrategyRunner path**, **no QTP/manual
generic route**, **no `/api` route exposed to the frontend**. Only an operator-run
CLI script (see PART H). The generic `ZerodhaSendCapableAdapter` stays hard-disabled
(LIVE-6A); 6B uses a *separate, explicitly-gated* submit function, not that adapter's
disabled methods.

---

## 3. Preconditions before submit (PART C)
All must be TRUE or the script aborts before any broker call:
1. Zerodha account configured in the registry (BA-1).
2. Zerodha token validated recently — LIVE-5A `validate_zerodha_profile` → `VALID`
   (re-validated within the same session, not stale).
3. Zerodha instrument resolver **READY** — LIVE-2 `resolver_readiness().status=="READY"`.
4. **NIFTY lot size == 65** for the resolved contract (LIVE-2A guard; abort on stale 75).
5. Reconciliation state **CLEAN** for Zerodha/account —
   `is_live_entry_blocked_by_reconciliation()==False` (LIVE-9B).
6. **No open `live_orders`** in SUBMITTING / SUBMITTED / ACKNOWLEDGED / PARTIALLY_FILLED
   / UNKNOWN / RECONCILIATION_REQUIRED (`get_open_live_orders()` filtered).
7. No `broker_order_id` duplicate risk (LIVE-7 duplicate guard armed).
8. Kill-switch / cancel path available (LIVE-10 + a real cancel function — see §6).
9. Market open (only relevant for MARKET; for the LIMIT-far-safe order, submit during
   market hours so the broker accepts/rests it).
10. Operator explicitly approves the exact instrument, side, quantity, order type,
    and limit price at runtime (printed back, typed-confirm).

---

## 4. DB lifecycle (PART D)
**Before broker call**
- Insert `live_orders` row, status `CREATED`, with `canonical_instrument_json`,
  `broker_symbol`, `broker_instrument_token`, `client_order_id` (idempotency key),
  `correlation_id`, `requested_qty=65`, `raw_request_json`. `broker_order_id=null`.
  `sendOrder` is only set true in the request after all gates pass.
- Transition `CREATED → SUBMITTING`; append `ORDER_SUBMITTING`. **(then, and only
  then, the real broker call is made.)**

**On broker response success**
- Persist `broker_order_id` **immediately** (first DB write after the call).
- `SUBMITTING → SUBMITTED`; append `ORDER_SUBMITTED`.
- `SUBMITTED → ACKNOWLEDGED` only if broker status confirms it; append `ORDER_ACKNOWLEDGED`.

**Ambiguous / timeout**
- `→ UNKNOWN`; `reconciliation_status=RECONCILIATION_REQUIRED`; append `ORDER_UNKNOWN`;
  block all further LIVE submit; **no automatic retry** (LIVE-7 helper).

**Broker success but DB write fails (the critical case)**
- Enter `CRITICAL_RECONCILIATION_REQUIRED`; persist whatever is possible (best-effort
  log + `live_order_events`); block LIVE; require manual broker check; **no further
  orders**. The broker truth (an order may exist) outranks DB; never assume failure.

Idempotency: reuse the one `client_order_id`; on any ambiguous failure the resolver
queries the broker by tag before any (manual) resubmit — never blind-resubmit.

---

## 5. Fill handling (PART E)
- **Scope of 6B = submit + broker_order_id + ACK + cancel.** Fill is *not* the goal
  (the LIMIT is designed not to fill).
- If the broker unexpectedly returns a fill: route it through the **LIVE-8 fill model**
  (`broker_fills` row, `source=BROKER`, fill price from broker), recompute filled/
  pending/avg from broker fills, transition to PARTIALLY_FILLED/FILLED.
- If no fill: status stays `ACKNOWLEDGED`; **no fake fill, no broker_fills row, no P&L**.
- **Strict rules:** `No LIVE P&L from LTP.` · `No LIVE close without broker fill confirmation.`

---

## 6. Exit / square-off plan (PART F) — defined BEFORE submit
1. **Order rests open (expected):** cancel it via a real `cancel_order(broker_order_id)`
   (implemented in 6B as a separate gated function); confirm `CANCELLED` via broker
   status; transition `… → CANCEL_REQUESTED → CANCELLED`, append events.
2. **Order unexpectedly filled:** a real position now exists → build a LIVE-10
   square-off plan from the **broker position** (BUY 1 → SELL 1), submit a real
   square-off order (same gated path), mark closed **only** on confirmed broker fill.
3. **Cancel fails:** mark `RECONCILIATION_REQUIRED`; operator manually cancels/flattens
   in the Kite terminal; reconcile; no automation.
4. **State undeterminable:** `UNKNOWN` / `RECONCILIATION_REQUIRED`; manual resolution.

No automatic StrategyRunner square-off anywhere.

---

## 7. Reconciliation requirement (PART G)
- **Before submit:** reconciliation must be `CLEAN` (§3.5).
- **After submit:** run a **read-only broker order-status check** for the single
  `broker_order_id` (this is the one real read 6B introduces — narrowly scoped to the
  one order, not a full orderbook/tradebook sweep). On any mismatch vs DB → persist
  `RECONCILIATION_REQUIRED`, block further orders.
- Full orderbook/tradebook/positions reconciliation against real broker state stays in
  the later real-broker reconciliation phase (extends LIVE-9 from simulated to real).

---

## 8. Interface choice (PART H)
**CLI script only** — e.g. `pythonbackend/scripts/live6b_manual_submit.py`, run by the
operator in a dedicated terminal. **No API endpoint, no UI button.** Rationale:
maximal friction / minimal accidental-trigger surface; the script prints the exact
order and requires a typed confirmation string + the env gate + the source constant.
An endpoint is explicitly rejected for the first real submit.

---

## 9. Stop conditions (PART I)
Abort immediately (before or during) on any of: token invalid/stale · resolver not
READY · NIFTY lot ≠ 65 · reconciliation not CLEAN · any active/unknown live_order
exists · order payload mismatch vs operator approval · DB cannot create CREATED row ·
DB cannot transition to SUBMITTING · broker response ambiguous/timeout · DB cannot
persist `broker_order_id` · `broker_order_id` duplicate · broker fill mismatch ·
cancel/square-off unavailable. Any stop → no further orders that session.

---

## 10. Files that WOULD change in implementation (future, on approval)
- `pythonbackend/app/adapters/zerodha_live_adapter.py` — a real, separately-gated
  `submit_manual_test_order()` + `cancel_manual_test_order()` (NOT the disabled generic
  methods); flips `LIVE_SEND_CAPABILITY_IMPLEMENTED` only within this gated branch.
- `pythonbackend/app/adapters/live_order_ownership.py` — real-submit variants reusing
  the LIVE-7/8 transition + broker_order_id + UNKNOWN logic (broker call replaces the
  simulated response).
- `pythonbackend/scripts/live6b_manual_submit.py` (new) — operator CLI + triple gate +
  typed confirmation + precondition checks + post-submit status check + cancel.
- `pythonbackend/app/config.py` / `.env` — `ZERODHA_MANUAL_SUBMIT_TEST_ENABLED` flag.
- (Read-only) Kite client usage for `place_order`/`order cancel`/single `order status`
  — the first real broker calls, confined to the gated functions.
- tests — gate/precondition/abort tests (mocked broker); **no real order in CI**.

---

## 11. Explicit out-of-scope
StrategyRunner wiring · QTP/manual LIVE · UI/route exposure · MARKET fill test (→ 6C) ·
full real reconciliation sweep · multi-order/automation · enabling
`ZERODHA_LIVE_EXECUTION_ENABLED` for any runtime path · real LIVE strategy P&L.

---

## 12. Proof obligations
- **No StrategyRunner automation:** 6B lives in a CLI script + gated adapter functions;
  `grep` shows no StrategyRunner import of the submit path; the shadow flag and runtime
  remain unchanged; entry/exit code untouched.
- **LIVE disabled outside this path:** `LIVE_SEND_CAPABILITY_IMPLEMENTED` stays False
  for the generic adapter; `broker_registry.update_routing` still rejects LIVE;
  readiness `liveAllowed=false`; the only send-capable code path requires all three
  gates + typed confirmation, reachable only from the operator CLI.

---

## Final recommendation
**Ready for LIVE-6B implementation: YES — conditional on:** (a) explicit operator
approval of the exact instrument/side/qty/order-type/limit-price at run time, (b)
implementing the triple gate + CLI exactly as specified, (c) the post-submit single-order
read-only status check, and (d) a verified real cancel path before the resting order is
placed. Recommend implementing **submit+ack+cancel (LIMIT far-safe)** as 6B, and
deferring **MARKET fill lifecycle** to 6C.
