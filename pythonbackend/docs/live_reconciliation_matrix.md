# LIVE Reconciliation Matrix (LIVE-1)

> Companion to `live_execution_contract.md`. **Design only** — no runtime
> reconciliation, no broker calls, no schema change. Defines how the future
> reconciliation engine classifies DB-vs-broker disagreements and what each
> classification does to the system.

Source of truth on restart/ambiguity: **the broker** (orderbook + tradebook +
positions). The DB is a mirror that must be corrected to match broker truth via
an audited action — never the reverse.

---

## 1. Matching keys (priority order)

1. `broker_order_id` (strongest)
2. `client_order_id` / `correlation_id` (our idempotency tag)
3. `broker_symbol` + `side` + `qty` + timestamp window (heuristic fallback)

A match found only by key 3 is **WARN at best** and should be confirmed before
acting.

---

## 2. Classification → severity → action

| Type | Condition | Severity | overallStatus effect | Recommended action |
|------|-----------|----------|----------------------|--------------------|
| `MATCHED_ACTIVE` | DB ACTIVE ↔ broker open position, qty+side+price agree | INFO | OK | Restore runtime from broker truth |
| `MATCHED_CLOSED` | DB CLOSED ↔ broker flat, fills agree | INFO | OK | None; record reconciled |
| `DB_ACTIVE_BROKER_MISSING` | DB says ACTIVE, broker has no position/order | BLOCKING | RECONCILIATION_REQUIRED | Manual: was it never placed, rejected, or already closed? Query orderbook/tradebook; do NOT auto-close |
| `BROKER_POSITION_DB_MISSING` | Broker has a position, DB has no trade | BLOCKING | RECONCILIATION_REQUIRED | Manual: adopt position into DB or flatten; never ignore a live position |
| `ORDER_UNKNOWN` | DB order in UNKNOWN/SUBMITTING; broker state not yet resolved | BLOCKING | RECONCILIATION_REQUIRED | Query broker by client_order_id; resolve to a terminal/working state |
| `FILL_MISMATCH` | Fills present but counts/prices differ from DB | BLOCKING | RECONCILIATION_REQUIRED | Adopt broker fills as truth; recompute P&L from fill price |
| `QTY_MISMATCH` | filled/position qty differs (e.g. partial) | BLOCKING | RECONCILIATION_REQUIRED | Reconcile to broker qty; decide accept-partial vs flatten |
| `PRICE_MISMATCH` | avg fill price differs beyond tolerance | WARN→BLOCKING | WARN or RECONCILIATION_REQUIRED | Adopt broker fill price; if material, block until acknowledged |
| `DUPLICATE_ORDER` | two broker orders share one client_order_id intent | BLOCKING | RECONCILIATION_REQUIRED | Idempotency breach — manual cancel of the duplicate |
| `STALE_DB_OPEN` | DB open from a prior session, broker flat today | WARN | WARN | Mark closed at last known broker fill; audit |

Rule: **any BLOCKING row → block all new LIVE entries** and set overall
`RECONCILIATION_REQUIRED` until cleared by an audited manual action.

---

## 3. overallStatus rollup

| Condition | overallStatus |
|-----------|---------------|
| All rows `MATCHED_*` | `OK` |
| Only WARN-severity rows, no blocking | `WARN` |
| Any BLOCKING row | `RECONCILIATION_REQUIRED` (treated as `BLOCKED` for entry gating) |
| Reconciliation could not run (broker unreachable) | `BLOCKED` (cannot prove safety → no LIVE entries) |

`BLOCKED` and `RECONCILIATION_REQUIRED` both block new LIVE entries; the
distinction is *why*: `BLOCKED` = couldn't check; `RECONCILIATION_REQUIRED` =
checked and found disagreement.

---

## 4. Worked examples

**Partial fill across restart**
DB: requested 75, status ACKNOWLEDGED. Broker tradebook: 50 filled, order
CANCELLED for remainder.
→ `QTY_MISMATCH` (BLOCKING). Action: set filled_qty=50 from broker, avg price from
fills, status reconciled to FILLED(50)/CANCELLED(25 remainder); operator confirms
accept-partial; entries unblock only after confirmation.

**DB insert failed after broker accepted (C-9)**
Broker has order + fill; DB has no `ACTIVE` row (insert crashed).
→ `BROKER_POSITION_DB_MISSING` (BLOCKING) + `CRITICAL_RECONCILIATION_REQUIRED`.
Action: adopt the broker position into DB with broker fill price; never trade until
adopted.

**Ambiguous submit (C-5/C-8)**
Submit timed out; local state UNKNOWN.
→ `ORDER_UNKNOWN` (BLOCKING). Action: query orderbook by client_order_id. If found
working/filled → adopt; if absent → resolve to REJECTED/never-placed. Only then
unblock.

---

## 5. Tolerances

- **Qty**: zero tolerance (must match exactly).
- **Price**: configurable absolute/relative tolerance for `PRICE_MISMATCH` WARN vs
  BLOCKING (e.g. WARN if within 1 tick; BLOCKING beyond). Default conservative:
  any difference > 0 is at least WARN and is logged.
- **Timestamp window** (heuristic match only): bounded (e.g. ±2 min) and never the
  sole basis for a non-WARN classification.

---

## 6. Non-goals (this phase)

- No engine, no endpoint, no broker calls, no schema.
- No auto-resolution: the matrix defines *recommended actions*, all of which are
  manual/audited in the first LIVE phase. Automation of safe resolutions is a
  later, separately-approved step.
