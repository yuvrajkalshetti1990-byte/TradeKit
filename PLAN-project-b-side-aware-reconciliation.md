# Project B — Side-aware Reconciliation (Phase 0 Architecture)

Status: **DESIGN ONLY — no code, no schema, no migration, no reconciliation implemented.**
Awaiting review. Expands §7 of `PLAN-independent-long-short-architecture.md`.
Boundary: **Project A behavior is not modified.** The A6 guardrail (`SIDE_AWARE_RECON_REQUIRED`)
stays fail-closed until this project's B3 removes it.

---

## 1. Objective

Make reconciliation **side-aware** so that independent LONG and SHORT positions can be
reconciled, gated, adopted, and restarted **independently**, and thereby lift the A6 fence to
allow LIVE independent both-side execution — without weakening any existing LIVE safety
guarantee (fail-closed defaults, no auto-adopt, broker-truth authority, IST session scoping).

Project A proved (PAPER) that LONG/SHORT can decide, dispatch, and persist independently.
Project B is the LIVE prerequisite: today reconciliation cannot tell which logical side owns a
broker order or position, so a mismatch on one side blocks the other and an orphan cannot be
attributed. Project B closes that.

---

## 2. Current state (traced, current `main`)

- **Detection is two-grained:** per **broker order** (`reconcile_live_state` indexes by
  `broker_order_id`) and per **broker position** (signed net qty per `broker_symbol`,
  `db_net_by_symbol`). `live_reconciliation.py`.
- **Verdict + gate are account-level.** One `live_reconciliation_state` row keyed
  `{broker}:{execution_account_id|DEFAULT}` (`db/live_models.py`); the entry gate
  `is_live_entry_blocked_by_reconciliation(broker, execution_account_id)` is account-scoped
  (fail-closed: no row / stale / non-CLEAN → BLOCK; only fresh same-IST-session CLEAN allows).
- **No side identity in the execution/broker layer.** `live_orders` and `broker_fills` have
  `trade_id`, `broker_order_id`, `broker_symbol`, `order_side`/`side` (BUY/SELL), `execution_id`,
  `straddle_group_id` — but **no `strategy_side`** (SHORT/LONG). `db/live_schema.py`.
- **`trades.direction` (SHORT/LONG) is persisted** and is the logical-side authority for a
  trade's lifecycle (Project A's Identity-Chain).
- **`strategy_side` already exists — but only at the request/cert layer:** a parameter on the
  book-trade/cert path (`strategy_routes.py:1452 → strategySide`, `zerodha_strategy_cert.py:191`).
  It is **not** written to `live_orders`/`broker_fills` and **not** read by reconciliation. So
  the identity concept is not wholly new; it simply never reached the reconciliation layer.
- **Adoption is side-blind.** `operator_adopt_broker_order(broker_order_id, index)`
  (`live_lifecycle_runtime.py:890`) adopts a broker order with no side attribution.
- **Project A inheritance:** when both legs are enabled they use **disjoint restricted strike
  scopes** (A1), so the two sides' strategy **symbols are disjoint** — a broker position's
  symbol maps to exactly one side's scope.

### Why account-level is insufficient for independent sides
1. **Symbol-net collapse:** if the two sides ever share a `broker_symbol` with opposite BUY/SELL,
   `db_net_by_symbol` nets them and hides both. (Disjoint scopes prevent this for strategy
   trades, but manual/orphan orders can still collide.)
2. **Verdict coupling:** one account-level verdict means a SHORT-side mismatch blocks LONG-side
   LIVE entries, with no way to scope the block — and an orphan cannot be attributed to a side.

---

## 3. Target architecture

### 3.1 Reconciliation identity — `strategy_side ∈ {SHORT, LONG}`
The single identity threaded signal → trade → order → fill → position → exit → restart →
reconciliation → history. Reuse the existing `trades.direction` as the logical authority;
**extend it into the execution/broker layer** (which is the missing link) rather than inventing
a parallel concept. This is the same token Project A's Identity-Chain law already mandates.

### 3.2 Ownership model — per-(broker, account, side) verdict
Re-key the reconciliation verdict + gate from `(broker, account)` to
**`(broker, account, strategy_side)`** — two independently fail-closed verdict rows (SHORT and
LONG). The reconciliation **engine** still fetches the shared broker book once, but partitions
**DB-side** truth by `strategy_side` and emits a per-side report. Broker truth is attributed to a
side via the DB linkage `broker_order_id → live_orders.strategy_side`; for orphans, via a
broker-visible tag (§3.5).

### 3.3 Restart / rehydration (independent per side)
Startup reconciliation runs **per side**: each side's fills-derived net (partitioned by
`strategy_side`) is compared against the broker book (attributed via tag/DB linkage), producing
two independent verdicts. A side with no exposure reconciles CLEAN independently. No change to
Project A's Identity-Chain rehydration; this adds per-side reconciliation on top of it.

### 3.4 Adoption / recovery (side-attributed, still operator-gated)
`operator_adopt_broker_order` gains side attribution: read the side from the broker order's tag
(§3.5). If present → adopt into that side and clear **only that side's** verdict. If absent or
ambiguous (a genuinely manual order placed outside TradeKit) → stays BLOCKING and requires an
**explicit operator side selection** — never guessed. Preserves "never auto-adopt, never force a
block open," now side-scoped.

### 3.5 Broker-side identity (the orphan carrier)
Persist `strategy_side` on `live_orders`/`broker_fills` (DB linkage) AND encode side in a
**broker-visible tag** (Zerodha order `tag` / `client_order_id`), e.g. a deterministic
`TK-<ist-date>-<S|L>-<group>`. The tag is what lets an orphan broker order with no DB row be
re-attributed to SHORT/LONG from the broker's own orderbook. `straddle_group_id` already groups a
straddle's legs; extend the convention to encode side.

### 3.6 LIVE gate (per side) — and A6 removal
`is_live_entry_blocked_by_reconciliation` gains a `strategy_side` argument; the submit gate
consults the **current side's** verdict. The readiness "Reconciliation" evidence becomes per-side.
Only when the side-aware gate is in place and certified does **B3 remove the A6
`SIDE_AWARE_RECON_REQUIRED` guardrail** — the fence comes down last, not first.

### 3.7 Symbol-disjointness assumption (inherited from Project A)
Because A1 enforces disjoint restricted scopes, strategy symbols are side-disjoint, so
broker-position attribution by `symbol → scope → side` is deterministic for strategy trades.
Order/fill-level attribution via tag covers manual/orphan cases. **Design invariant:** any
same-symbol overlap (only reachable via manual orders) must reconcile at order/fill level
(side-attributable), never by netted broker position alone.

---

## 4. Database impact (additive; NOT implemented in Phase 0)

| Change | Table | Nature |
|---|---|---|
| add `strategy_side TEXT` | `live_orders` | additive column (ALTER-when-missing, existing `_ADDITIVE_COLUMNS` pattern) |
| add `strategy_side TEXT` | `broker_fills` | additive column (lets `db_net_by_symbol` partition by side) |
| verdict key `{broker}:{account}` → `{broker}:{account}:{side}` (+ `strategy_side` column) | `live_reconciliation_state` | id-convention change + one-time migration |
| (none) | `trades.direction` | already the logical side — reused, no change |

**Migration strategy (fail-closed):** a legacy account-level verdict row has no side. Rule: a
legacy row **blocks BOTH sides** until the first per-side verdict is written for that
(broker, account) — never treated as CLEAN-for-either. No backfill of `strategy_side` onto
historical `live_orders`/`broker_fills` is required for correctness (only forward-written rows
need it); historical rows without it are treated as unattributed → blocking until reconciled.

---

## 5. Risks & assumptions

Assumptions:
- Project A's disjoint-scope invariant holds whenever both sides are LIVE (A1 enforces it) →
  strategy symbols are side-disjoint.
- `trades.direction` is immutable per trade (Project A Config-Immutability) → a reliable side
  source for DB linkage.
- Zerodha order `tag`/`client_order_id` can carry a deterministic side token within broker
  length/format limits (**must be verified in B1**).

Risks:
- **Verdict-row migration** — mapping one account-level row to two side rows; mitigated by the
  fail-closed rule (legacy blocks both).
- **Tag fidelity** — broker tag length/format constraints, and manual orders with no tag;
  mitigated by operator-gated explicit side selection on adoption.
- **Attribution ambiguity for shared symbols** — only via manual orders; mitigated by the §3.7
  invariant (order/fill-level attribution, never netted-position alone).
- **Test surface** — every reconciliation/adoption/restart/session-scope test is re-keyed by
  side (`test_live_reconciliation`, adopt-loop, phantom-exit, session-scoping, LIVE-7C position).
- **Boundary risk** — Project B must not alter Project A behavior; the A6 fence is removed only
  at B3 after per-side certification. A regression here re-opens the exact hazard A6 guards.

Explicit non-goals (Phase 0): no code, no schema, no migration, no reconciliation logic, no
change to Project A, no LIVE enablement.

---

## 6. Phased roadmap (each its own PR + review; certification between behavioral phases)

- **B1 — Write-path identity (no behavior change).** Additive `strategy_side` columns on
  `live_orders`/`broker_fills`; set it at order/fill creation from the trade's `direction`; add
  the broker-visible side tag on order placement (verify Zerodha tag constraints). Verdict stays
  account-level — reconciliation reads nothing new yet → **no behavior change; existing recon
  cert unchanged.** *Certify:* replay/restart unaffected; new columns/tag populated.
- **B2 — Per-side verdict, gate, migration.** Partition DB truth by `strategy_side`; re-key
  `live_reconciliation_state` to per-side; `is_live_entry_blocked_by_reconciliation(..., side)`;
  the fail-closed legacy-row migration rule. Readiness "Reconciliation" becomes per-side.
  *Certify:* per-side fail-closed truth table; migration blocks-both until first per-side write;
  single-side behavior unchanged.
- **B3 — Side-aware adoption + UI + fence removal + LIVE certification.** Side-attributed
  `operator_adopt_broker_order` (tag → side; else explicit operator side); Reconcile & Recover /
  Adopt / SystemDiagnostics become side-aware; **remove the A6 `SIDE_AWARE_RECON_REQUIRED`
  guardrail**; full LIVE certification for independent LONG/SHORT. *Certify:* end-to-end LIVE
  readiness with two independent side verdicts; adoption side-scoping; A6 removal reviewed.

---

## 7. Boundary & verdict

Project A remains untouched: no schema, no reconciliation, no behavior change in this document.
The A6 guardrail stays fail-closed until B3 removes it after per-side certification. Project B is
the LIVE-scoped reconciliation project that makes independent both-side LIVE safe.

**Phase 0 stops here for review. No B1 work begins until this architecture is explicitly approved.**
