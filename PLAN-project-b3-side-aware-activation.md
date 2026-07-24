# Project B3 — Side-aware Activation (adoption, recovery, gate switch, A6 removal, UI, LIVE cert)

Status: **Foundation landed (precedence hierarchy + authoritative resolver, certified).
Remaining operational-activation items are PLANNED and awaiting explicit approval — the
A6 fence removal + production gate switch are the irreversible step and are NOT started.**

Boundary preserved: B1 wrote side identity (no behavior change); B2 produced independent
per-side verdicts (no production behavior change); B3 *activates* them. B3 does not
revisit the B1/B2 architecture.

---

## 1. Reconciliation precedence hierarchy (the precondition)

The **single** authority for attributing a piece of broker truth (an order / fill /
position surfaced as a reconciliation mismatch, or a broker order presented for adoption)
to a strategy side is `resolve_strategy_side()` in `app/adapters/live_reconciliation.py`.
Precedence, highest → lowest:

| # | Source | Rule | Why this rank |
|---|--------|------|---------------|
| 1 | `DB_ORDER_LINKAGE` | `broker_order_id` → `live_orders.strategy_side` | Strongest: a concrete order **we** placed, side stamped at creation (B1). One order has exactly one side. |
| 2 | `PERSISTED_FILL_SIDE` | `broker_order_id` → `broker_fills.strategy_side` (B1) | Used when no `live_orders` row links the id but the fill row itself carries the side we stamped. |
| 3 | `SYMBOL_OWNERSHIP` | `broker_symbol` → owning side, **only when a single side owns it** | Weakest positive evidence. An ambiguous symbol (owned by both — reachable only via manual overlap) is **not** attributed by symbol; it falls through. |
| 4 | `ORPHAN_FAILCLOSED` | no evidence at any level | → **BOTH** sides `{SHORT, LONG}`. Fail-closed: an unattributable orphan blocks both. |

### Non-override guarantee (structural, not conventional)

`resolve_strategy_side` evaluates the sources **in precedence order and returns at the
first source that yields any attribution**. A lower-precedence source is consulted *only*
when every higher source is empty. Therefore a lower-precedence source can never override,
narrow, or contradict a higher-precedence attribution — the guarantee is enforced by
control flow (return-at-first-hit), and every result is tagged with the source that
produced it for auditability.

This is proven in `tests/test_b3_side_resolver_precedence.py`:
order-linkage beats a conflicting fill-side **and** a conflicting symbol owner;
fill-side beats a conflicting symbol owner; a single-owner symbol attributes; an
ambiguous (both-owner) symbol and a no-evidence case both fail closed to both sides;
NULL-side rows never manufacture attribution.

The B2 engine attribution (`reconcile_live_state`) and — in the steps below — B3 adoption
and recovery all route through this one resolver, so they cannot diverge.

---

## 2. Landed in this step (certified, behavior-preserving)

- `build_side_attribution_index()` + `resolve_strategy_side()` — the authoritative
  resolver, with the precedence + non-override guarantee above.
- `reconcile_live_state` refactored to attribute via the resolver (replaces B2's inline
  logic). Behavior-preserving: all B2 + reconciliation regression tests pass unchanged.
- `tests/test_b3_side_resolver_precedence.py` — 6 tests pinning precedence + non-override.

No production gate, adoption, recovery, UI, or A6 behavior changed in this step.

---

## 3. Remaining B3 — sequenced execution plan (NOT yet implemented)

Each is its own PR + review + certification, in this order. The **reversibility gate**
sits before step D.

- **B3-A — Side-aware recovery (reversible; env-gated OFF). ✅ LANDED.**
  `execution_truth_recovery` builds the attribution index from today's DB and stamps
  `strategy_side` on the recovery `live_orders` row via `resolve_strategy_side` ONLY when
  one definite side results; ambiguous/unattributable → NULL (never guessed). Still behind
  `LIVE_TRUTH_RECOVERY_ENABLED` (default off). Certified: attribution + NULL-when-ambiguous;
  existing recovery tests unchanged. Tests: `test_b3a_side_aware_recovery.py`.

- **B3-B — Side-aware adoption (reversible; operator-gated). ✅ LANDED.**
  `operator_adopt_broker_order` stamps `strategy_side` (the mapped trade's `direction` —
  DB-linkage side, precedence #1) on the adopted order + fills; if the direction is UNKNOWN
  it **requires an explicit operator `strategy_side`** (`ADOPT_SIDE_REQUIRED`, never
  guessed). The re-reconciliation then clears the correct side's verdict. Certified:
  stamps trade side; refuses on UNKNOWN; uses operator side. Tests:
  `test_b3b_side_aware_adoption.py`.

- **B3-C — Per-side readiness evidence (reversible; additive). ✅ LANDED.**
  `live_preparation.assess()` adds `reconciliation_per_side` from the fail-closed per-side
  gate — surfaced ALONGSIDE, NOT part of the technical-steps decision, so single-side
  readiness is unchanged. Backend evidence only (no UI). Tests:
  `test_b3c_per_side_readiness_evidence.py`.

- **── REVERSIBILITY GATE — explicit "proceed" required before D & E ──**

- **B3-D — Switch the production submit gate to per-side + remove A6 (IRREVERSIBLE fence
  removal).** Thread `strategy_side` into `is_new_live_submit_blocked` /
  `check_live_submit_gate` and `live_preparation`, consulting the current side's verdict;
  then remove the A6 `SIDE_AWARE_RECON_REQUIRED` blocker so both-side LIVE is permitted.
  **This is the point of no return: it enables independent both-side real-money LIVE
  execution.** Every other LIVE safety gate (kill switch, static IP, broker session,
  capability, risk, market-data freshness, per-strike mutex) remains. *Certify:* per-side
  gate truth table at the real submit boundary; single-side unchanged; A6 test replaced by
  a per-side-gate test.

- **B3-E — UI + end-to-end LIVE certification.** Reconcile & Recover / Adopt /
  SystemDiagnostics render per-side; two independent side verdicts shown. Full LIVE
  readiness certification with both sides enabled. *Certify:* end-to-end two-verdict LIVE
  readiness; adoption side-scoping in UI.

---

## 4. Reversibility note

Steps B3-A/B/C are reversible (env-gated, operator-gated, or additive-evidence) and can
land and be certified without enabling both-side LIVE. **Step B3-D removes the A6 fence and
is the single irreversible action of the whole project** — after it, an independent
LONG+SHORT configuration can place real broker orders on both sides. It must not be
executed until: (1) A–C are merged and certified, and (2) the operator gives an explicit
"proceed" with this plan in view. B3-E (LIVE certification) cannot be fully executed
in-sandbox (no live broker / market); it delivers the harness + readiness proof, with the
live run performed by the operator under supervision.
