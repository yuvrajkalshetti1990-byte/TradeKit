# LIVE Execution Contract & Reconciliation Design (LIVE-1)

> Status: **DESIGN / SPECIFICATION ONLY.** No LIVE runtime behavior is added.
> No order is placed, no broker order/fill/position API is called, no DB schema is
> changed in this phase. This document defines the contract that a future LIVE
> phase must implement and the gates that must pass before LIVE can be enabled.
>
> Builds on: BA-1 (account registry + routing), BA-2 (adapter contracts +
> canonical instrument resolver), BA-3 (PAPER ownership metadata), BA-4
> (read-only per-role readiness).

---

## 0. Where this fits

| Phase | Delivered | This phase consumes |
|-------|-----------|---------------------|
| BA-1  | `broker_registry` accounts + routing; LIVE blocked | account/routing source of truth |
| BA-2  | `CanonicalInstrument`, `BrokerInstrumentRef`, `ExecutionAdapter`/`PositionReconciliationAdapter` Protocols | the interfaces a LIVE adapter must implement |
| BA-3  | PAPER trades stamped `execution_broker/role/mode/account_id` | the metadata columns LIVE extends |
| BA-4  | `/api/v1/broker/routing/readiness` per role; `liveAllowed:false` | the gate that must flip last |

The LIVE adapter is a concrete implementation of BA-2's
`contracts.ExecutionAdapter` + `contracts.PositionReconciliationAdapter`. It is
**broker-agnostic by contract**; the first concrete implementation is **Zerodha,
strategy-only**.

Architecture law preserved (CLAUDE.md §13): the strategy runner must NOT call
broker APIs directly. All broker calls live behind the LIVE adapter.

---

## 1. Architecture overview

```
                 ┌──────────────────────────────────────────────┐
   Strategy      │  StrategyRunner (signal/entry/exit decisions) │
   decision  ───▶│  — UNCHANGED. Emits an intent, not an order.  │
                 └───────────────┬──────────────────────────────┘
                                 │ OrderRequest (BA-2 contract)
                                 ▼
                 ┌──────────────────────────────────────────────┐
                 │  ExecutionRouter (future)                     │
                 │  mode=PAPER → PaperExecutionAdapter (today)   │
                 │  mode=LIVE  → LiveExecutionAdapter (future)   │
                 └───────────────┬──────────────────────────────┘
                                 │ (LIVE only)
                                 ▼
                 ┌──────────────────────────────────────────────┐
                 │  LiveExecutionAdapter : ExecutionAdapter      │
                 │  place/cancel/status/positions/trades         │
                 │  + idempotency, retries, ambiguity handling   │
                 └───────────────┬──────────────────────────────┘
                                 │ Zerodha Kite REST (future)
                                 ▼
                          Broker (Zerodha)
```

Two **sources of truth**, deliberately separated:

- **PAPER**: the local SQLite DB is authoritative (current behavior).
- **LIVE**: the **broker** is authoritative for orders/fills/positions. The DB is
  a *mirror* that must be reconciled against the broker on every restart and on
  any ambiguity.

---

## 2. Order lifecycle state machine

### 2.1 States

| State | Meaning |
|-------|---------|
| `CREATED` | Intent persisted locally; not yet sent to broker. Has `client_order_id`. |
| `SUBMITTING` | Request in flight to broker; response not yet received. **Entry-blocking.** |
| `SUBMITTED` | Broker accepted the request transport (HTTP 200) but no order-level ack yet. |
| `ACKNOWLEDGED` | Broker returned a `broker_order_id`; order is working. |
| `PARTIALLY_FILLED` | Some `filled_qty > 0`, `pending_qty > 0`. |
| `FILLED` | `filled_qty == requested_qty`, `pending_qty == 0`. Terminal (success). |
| `REJECTED` | Broker rejected. No position created. Terminal. |
| `CANCEL_REQUESTED` | Cancel sent; not yet confirmed. |
| `CANCELLED` | Cancel confirmed by broker. Terminal. |
| `MODIFY_REQUESTED` | Modify sent; not yet confirmed. |
| `EXPIRED` | Order lapsed by validity (e.g. IOC unfilled, DAY end). Terminal. |
| `UNKNOWN` | Submission/result ambiguous (timeout, network error, parse failure). **Entry-blocking.** |
| `RECONCILIATION_REQUIRED` | DB vs broker disagreement that needs manual action. **Entry-blocking.** |

**Entry-blocking states**: `SUBMITTING`, `UNKNOWN`, `RECONCILIATION_REQUIRED`
(also `CANCEL_REQUESTED`/`MODIFY_REQUESTED` for the same instrument). While any
exist for the strategy account, **no new LIVE entry may be created** (rule C-4).

### 2.2 Allowed transitions

```
CREATED            → SUBMITTING | CANCELLED(local abort before send)
SUBMITTING         → SUBMITTED | REJECTED | UNKNOWN
SUBMITTED          → ACKNOWLEDGED | REJECTED | UNKNOWN
ACKNOWLEDGED       → PARTIALLY_FILLED | FILLED | REJECTED | CANCEL_REQUESTED | MODIFY_REQUESTED | EXPIRED | UNKNOWN
PARTIALLY_FILLED   → PARTIALLY_FILLED | FILLED | CANCEL_REQUESTED | EXPIRED | UNKNOWN
CANCEL_REQUESTED   → CANCELLED | PARTIALLY_FILLED | FILLED | UNKNOWN
MODIFY_REQUESTED   → ACKNOWLEDGED | REJECTED | UNKNOWN
UNKNOWN            → (resolved only via orderbook/tradebook query) →
                      ACKNOWLEDGED | PARTIALLY_FILLED | FILLED | REJECTED |
                      CANCELLED | EXPIRED | RECONCILIATION_REQUIRED
ANY                → RECONCILIATION_REQUIRED   (on detected disagreement)
```

Terminal: `FILLED`, `REJECTED`, `CANCELLED`, `EXPIRED`.
`RECONCILIATION_REQUIRED` is terminal **for automation** — only a manual action
clears it.

### 2.3 Invalid transitions

Any transition not listed above is invalid. On an attempted invalid transition:

1. **Block** the transition (state is not changed).
2. **Audit log** `LIVE_INVALID_TRANSITION` with `from`, `to`, `broker_order_id`,
   `client_order_id`, current snapshot.
3. Escalate the order to `RECONCILIATION_REQUIRED` and block new entries.

Never silently coerce a terminal state into a non-terminal one. Never move from a
fill state back to `ACKNOWLEDGED` except via an explicit reconciliation decision.

---

## 3. DB schema proposal (PROPOSAL ONLY — not applied in LIVE-1)

> All additions are **additive** (ALTER TABLE ADD COLUMN, nullable) to match the
> BA-3 migration pattern. **No column is added or changed in this phase.** This is
> a proposal requiring explicit approval before any migration is written.

### 3.1 `trades` table — LIVE order fields (extends BA-3 ownership columns)

BA-3 already added: `market_data_provider, historical_data_provider,
execution_broker, execution_account_id, execution_mode, execution_role`.

Proposed additions for LIVE:

| Column | Type | Notes |
|--------|------|-------|
| `canonical_instrument_json` | TEXT | serialized `CanonicalInstrument` (BA-2 `to_dict`) |
| `broker_symbol` | TEXT | execution symbol from Zerodha resolver (NOT the FYERS data symbol) |
| `broker_instrument_token` | TEXT | Zerodha instrument token |
| `broker_order_id` | TEXT | Zerodha order id (authoritative key) |
| `broker_exchange_order_id` | TEXT | exchange order id if returned |
| `broker_parent_order_id` | TEXT | for bracket/cover or modify chains |
| `client_order_id` | TEXT | our idempotency key (== `correlation_id`) |
| `correlation_id` | TEXT | trace id across audit log |
| `order_side` | TEXT | BUY / SELL |
| `order_type` | TEXT | MARKET / LIMIT / SL / SL-M |
| `requested_qty` | INTEGER | units requested |
| `filled_qty` | INTEGER | units filled |
| `pending_qty` | INTEGER | units still working |
| `avg_fill_price` | REAL | weighted average broker fill price |
| `last_fill_price` | REAL | most recent fill price |
| `order_status` | TEXT | lifecycle state (§2.1) |
| `order_status_updated_at` | TEXT | ISO; last state change |
| `broker_rejection_reason` | TEXT | broker-provided text |
| `submitted_at` | TEXT | when SUBMITTING began |
| `acknowledged_at` | TEXT | when broker_order_id received |
| `filled_at` | TEXT | when FILLED reached |
| `cancelled_at` | TEXT | when CANCELLED confirmed |
| `last_reconciled_at` | TEXT | last reconciliation pass |
| `reconciliation_status` | TEXT | OK / REQUIRED / RESOLVED |
| `reconciliation_reason` | TEXT | machine code + detail |

> `entry_price`/`exit_price` remain for PAPER. For LIVE, **`avg_fill_price` is
> authoritative for P&L** (§4). The runner's LTP-derived `entry_price` must never
> be used as a LIVE fill price.

### 3.2 New `broker_fills` table (PROPOSAL)

One row per broker trade/fill (a LIVE order may have many fills):

| Column | Type | Notes |
|--------|------|-------|
| `broker_fill_id` | TEXT PK | broker trade id |
| `broker_order_id` | TEXT | FK → trades.broker_order_id |
| `trade_id` | TEXT | FK → trades.trade_id |
| `broker_symbol` | TEXT | |
| `side` | TEXT | BUY / SELL |
| `fill_qty` | INTEGER | |
| `fill_price` | REAL | **authoritative price** |
| `fill_time` | TEXT | broker fill timestamp |
| `brokerage` | REAL NULL | placeholder; cost model later |
| `taxes` | REAL NULL | placeholder |
| `source` | TEXT | always `BROKER` |
| `created_at` | TEXT | local persist time |

### 3.3 New `live_order_events` table (audit, PROPOSAL)

Append-only audit of every LIVE state change / broker interaction:

| Column | Type | Notes |
|--------|------|-------|
| `id` | INTEGER PK AUTOINCREMENT | |
| `timestamp` | TEXT | |
| `trade_id` | TEXT | |
| `client_order_id` | TEXT | |
| `broker_order_id` | TEXT NULL | |
| `event_type` | TEXT | SUBMIT / ACK / FILL / REJECT / CANCEL / TIMEOUT / RECON / INVALID_TRANSITION |
| `from_status` | TEXT NULL | |
| `to_status` | TEXT NULL | |
| `payload_json` | TEXT | masked broker request/response (no secrets) |

Reuses the existing `trade_audit_events`/`operational_events` patterns; secrets
are never logged.

---

## 4. Fill / P&L rules

1. **`LIVE P&L must use broker fill price, not LTP.`** Realized/unrealized P&L for
   a LIVE trade is computed from `broker_fills.fill_price` (weighted to
   `avg_fill_price`), never from `strike.close`/tick LTP.
2. A LIVE trade is `ACTIVE` only after at least one confirmed broker fill creating
   the position; it is `CLOSED` only after confirmed exit fills.
3. LTP may still drive **floating/MTM display** for a LIVE position, but realized
   P&L on exit uses exit fill price.
4. Brokerage/taxes are placeholders in LIVE-1; a later cost-model phase wires them
   (the existing `app/adapters/cost_model.py` is the intended home — out of scope here).

---

## 5. LIVE execution rules (non-negotiable)

| # | Rule |
|---|------|
| C-1 | No DB `ACTIVE` LIVE trade without a `broker_order_id`. |
| C-2 | No LIVE `FILLED` trade without broker fill confirmation (a `broker_fills` row). |
| C-3 | No LTP-as-fill in LIVE (see §4). |
| C-4 | No second entry while any prior order for the strategy account is `UNKNOWN`/`SUBMITTING`/`RECONCILIATION_REQUIRED`/`CANCEL_REQUESTED`. |
| C-5 | If submission response is ambiguous → `UNKNOWN` + block new entries until resolved via orderbook query. |
| C-6 | If broker rejects → no active position; trade ends `REJECTED`; reason stored. |
| C-7 | On partial fill → track `filled_qty`; decision policy: **accept partial** (default), **cancel remaining**, or **block until manual review** (configurable per safety policy; default = cancel remaining + accept filled, then continue only if filled qty ≥ min lot). |
| C-8 | On broker timeout → query orderbook/tradebook before deciding status; never assume success or failure. |
| C-9 | If broker order exists but DB insert fails → `CRITICAL_RECONCILIATION_REQUIRED`; block all LIVE trading. |
| C-10 | Every LIVE action (submit/ack/fill/cancel/reject/timeout/recon) is audit-logged. |

**Idempotency:** every order carries a unique `client_order_id`. Resubmission
after an ambiguous failure must reuse the same `client_order_id` and first query
the broker for an existing order with that tag, to avoid duplicate orders.

---

## 6. Restart / crash recovery spec

**Source of truth:** PAPER → local DB. LIVE → broker orderbook + tradebook/fills
+ positions.

On restart (LIVE account):

1. Load DB LIVE trades in `ACTIVE`/open/`UNKNOWN`/`SUBMITTING`/`RECONCILIATION_REQUIRED`.
2. Fetch broker **positions**.
3. Fetch broker **orderbook**.
4. Fetch broker **tradebook/fills**.
5. Match each DB trade ↔ broker records by, in priority order:
   `broker_order_id` → `client_order_id`/`correlation_id` → (`broker_symbol` + `side` + `qty` + timestamp window).
6. Classify each (see §7 + matrix):
   `MATCHED_ACTIVE`, `MATCHED_CLOSED`, `DB_ACTIVE_BROKER_MISSING`,
   `BROKER_POSITION_DB_MISSING`, `ORDER_UNKNOWN`, `FILL_MISMATCH`,
   `QTY_MISMATCH`, `PRICE_MISMATCH`.
7. If **all matched** → restore runtime state from broker truth (fill prices,
   qty, status) and resume.
8. If **any mismatch** → set overall `RECONCILIATION_REQUIRED`, **block new LIVE
   entries**, surface explicit reason(s), require manual action.

**Never auto-close broker positions during startup.** Startup only reads and
classifies; it never sends orders.

---

## 7. Reconciliation report model

```json
{
  "overallStatus": "OK|WARN|BLOCKED|RECONCILIATION_REQUIRED",
  "broker": "ZERODHA",
  "accountId": "...",
  "checkedAt": "ISO-8601",
  "dbTradesChecked": 0,
  "brokerPositionsChecked": 0,
  "brokerOrdersChecked": 0,
  "brokerFillsChecked": 0,
  "matches": [
    { "dbTradeId": "...", "brokerOrderId": "...", "type": "MATCHED_ACTIVE" }
  ],
  "mismatches": [
    {
      "type": "QTY_MISMATCH",
      "severity": "BLOCKING|WARN|INFO",
      "dbTradeId": "...",
      "brokerOrderId": "...",
      "brokerSymbol": "...",
      "expectedQty": 75,
      "brokerQty": 50,
      "expectedStatus": "FILLED",
      "brokerStatus": "PARTIALLY_FILLED",
      "reason": "...",
      "recommendedAction": "..."
    }
  ],
  "blockingReasons": []
}
```

This maps onto BA-2's `ReconciliationReport` / `ReconciliationMismatch`
dataclasses (`app/adapters/contracts.py`); the runtime endpoint would serialize
those. **Statuses**: `OK` (all matched), `WARN` (non-blocking info, e.g. a closed
trade with extra fills already accounted), `BLOCKED`/`RECONCILIATION_REQUIRED`
(any blocking mismatch). See `live_reconciliation_matrix.md` for the full
type → severity → action table.

---

## 8. Kill switch / square-off spec (DESIGN ONLY)

1. User explicitly confirms the kill-switch action (two-step confirm).
2. System fetches **broker positions first** (broker is truth, not the DB).
3. Square-off orders are generated from **broker positions**, not DB rows.
4. Submit square-off orders (MARKET, IOC/DAY per policy).
5. Confirm fills via tradebook before marking anything closed.
6. Mark DB trades `CLOSED` **only after** broker fill confirmation, using broker
   fill price for realized P&L.
7. If any square-off status is unknown → block further trading, set
   `RECONCILIATION_REQUIRED`, require manual action.

This integrates with the existing MTM kill-switch (CLAUDE.md §12 ACCOUNT scope):
in LIVE the ACCOUNT kill switch must square off **broker** positions, not just
PAPER rows. **No kill-switch execution is implemented in this phase.**

---

## 9. Manual intervention rules

- A `RECONCILIATION_REQUIRED`/`UNKNOWN`/`CRITICAL_RECONCILIATION_REQUIRED` state
  can only be cleared by an explicit, audited manual action (operator decision).
- Manual options per mismatch: **accept broker truth** (overwrite DB from broker),
  **mark trade closed at broker fill**, **flatten position** (square-off), or
  **acknowledge & hold** (keep blocked).
- Every manual action writes a `live_order_events` row with operator note.
- Manual intervention never bypasses C-1..C-3 (no fabricated fills/positions).

---

## 10. Audit trail

- Every LIVE state change and broker interaction → `live_order_events`
  (append-only, secrets masked).
- Reconciliation passes → persisted report + `operational_events` entry.
- Existing `trade_audit_events` continues to record open/close/state transitions.
- Logs must be reconstructable into the full lifecycle of any `client_order_id`.

---

## 11. First LIVE scope

| Dimension | LIVE-phase-1 scope |
|-----------|--------------------|
| Strategy execution broker | **ZERODHA only** (fixed by BA-1 routing) |
| Data provider | FYERS or DHAN (independent of execution — never mixed) |
| Execution symbol | from **Zerodha resolver** (`BrokerInstrumentRef.tradingsymbol`/`instrument_token`), never the FYERS/DHAN data symbol |
| Supported instruments | only canonical contracts that resolve to a valid Zerodha instrument |
| QTP LIVE | **disabled** |
| Manual LIVE | **disabled** |

---

## 12. QTP / Manual LIVE — future rules (documented, not in scope)

- QTP/manual execution broker selectable FYERS/DHAN/ZERODHA (per BA-1 routing).
- Single-leg orders must resolve the execution symbol via the **selected
  execution broker's** resolver (not the data provider's symbol).
- Row exit must use broker order/fill ownership (broker_order_id + fills), same
  rules as strategy LIVE.
- **No QTP/manual LIVE until strategy LIVE lifecycle is proven** in production.

---

## 13. Safety gates before LIVE can be enabled

LIVE mode stays **blocked** (BA-1/BA-4) until **all** of:

1. Zerodha account configured **and token valid** (BA-4 readiness = READY).
2. Zerodha **instrument resolver** implemented (BA-2 `ZerodhaInstrumentResolver`
   currently raises `BROKER_SYMBOL_RESOLUTION_NOT_IMPLEMENTED`).
3. Broker **order contract implemented** (concrete `LiveExecutionAdapter`).
4. DB **fields/migration approved** (§3) and applied.
5. **Reconciliation endpoint implemented** (§6–7).
6. **Dry-run order simulation** passes (validate request shaping with no real send).
7. **PAPER parity stable** (parity gates green, CLAUDE.md).
8. **Kill-switch design approved** (§8).
9. **Manual intervention workflow approved** (§9).
10. **User explicitly enables LIVE mode** (and BA-1 `update_routing` LIVE block is
    intentionally lifted behind these gates).

Until then, `broker_registry.update_routing()` rejects LIVE and
`get_readiness()` reports `liveAllowed:false` — unchanged by this phase.

---

## 14. Out of scope (LIVE-1)

- Any order placement / cancel / modify / square-off.
- Any Zerodha/FYERS/DHAN order, orderbook, tradebook, or positions API call.
- Any DB schema change or migration.
- Any StrategyRunner / PaperExecutionAdapter / Manual / QTP / MTM / Book change.
- Any change to readiness/settings LIVE-blocking.

---

## 15. Implementation phase plan (after approval)

| Phase | Deliverable | Gate |
|-------|-------------|------|
| LIVE-2 | Zerodha instrument resolver (instruments dump → tradingsymbol/token) + token readiness | gate 1–2 |
| LIVE-3 | DB migration (§3) — additive columns + `broker_fills` + `live_order_events` | gate 4 (approval) |
| LIVE-4 | `LiveExecutionAdapter` (place/cancel/status/positions/trades) — **dry-run only**, no real send | gate 6 |
| LIVE-5 | Reconciliation engine + endpoint (§6–7) | gate 5 |
| LIVE-6 | Kill-switch + manual intervention workflow | gate 8–9 |
| LIVE-7 | Enable LIVE for strategy (Zerodha) behind explicit user toggle | gates 1–10 |

Each phase is independently reviewed; none unblocks LIVE until LIVE-7 with all
gates green and explicit user enablement.

---

## 16. Execution identity, timeline & recovery (LIVE-24, additive)

See `EXECUTION.md`, ADR-007, ADR-008 for the full contract. Summary of the
additive guarantees:

- **execution_id** — one uuid per LIVE strategy action, minted ONCE in
  `ExecutionService._live_entry` (second sanctioned mint: broker-truth recovery).
  Threaded onto `trades.execution_id`, `live_orders.execution_id`,
  `broker_fills.execution_id`, and `execution_events`. Exit reads it back; never
  regenerates (legacy NULL → `EXECUTION_ID_MISSING_LEGACY`, exit still proceeds).
- **Broker-ACK ownership (24A)** — the trades row is created ONLY after BOTH legs
  are ACKNOWLEDGED; no `broker_fills`/position write precedes ACK; trade-row
  failure after ACK flattens + halts (unchanged behaviour, now asserted).
- **execution_events** — NEW append-only table, distinct from `live_order_events`.
  Single writer `emit_execution_event` (idempotent for unique lifecycle stages).
- **Consistency validator (24D)** — DETECT-ONLY post-ACK; raises `ConsistencyError`
  (surfaced, never acted on). Fills are not required at entry-ACK time.
- **Broker-truth recovery (24F)** — consumes the DETECT-ONLY reconciliation report
  (which is unchanged): adopt broker orphans into new rows; mark local orphans
  `ORPHANED` + FAILED. Gated `LIVE_TRUTH_RECOVERY_ENABLED`. No broker mutation.
- **Transient auto-unblock (24E)** — `403`/session/capability blocks auto-clear on
  broker-health recovery (`AUTO_UNBLOCKED`); no order is ever replayed. PERMANENT
  (in-flight UNKNOWN / recon mismatch) blocks stay manual.
- **PAPER** — byte-identical; PAPER trades carry `execution_id=NULL`.
- **DB schema** — additive columns + one new append-only table + indexes, all
  idempotent (mirrors the `_ADDITIVE_COLUMNS` pattern). No existing column/row
  semantics change.
