# Project A — Closure Report

Status: **COMPLETE & APPROVED.** Engineering handoff / baseline for Project B. Concise by
intent — this is not an implementation document; see the Evidence Index for detail.

---

## 1. Objective

Make **LONG and SHORT independent strategies** — each with its own start time, ignore-logic,
entry logic, and strike selection — such that both can operate concurrently, while
preserving **every** existing TradeKit safety guarantee. Project A delivers this for **PAPER**
and installs a **fail-closed LIVE guardrail** so independent both-side execution cannot reach
LIVE until side-aware reconciliation (Project B) exists.

---

## 2. Architecture decisions (the load-bearing choices)

- **Disjoint restricted scopes as the ownership model.** When both legs are enabled they must
  have explicit, non-empty, **disjoint** restricted strike scopes (validated at config save,
  reject-explicitly, no auto-correct). Chosen over static range-ownership: it's dynamic
  (re-validated per save) and rides on the frozen per-strike mutex, which already guarantees
  no strike is ever traded by both sides. (A1)
- **Identity Chain law** — every active trade keeps an unbroken `Runner → Direction → Selected
  Strike → Trade` identity; and **Config-Immutability** — an open trade's direction/strike come
  only from its persisted row, never live config. (§3.3/§3.4 of the design doc)
- **`_execute_entry` is atomic-or-rolled-back.** The region the coordinator owns (StrikeState
  mutation + metadata calc, before the adapter ownership-transfer line) is guarded; any
  exception resets the strike to flat via the *same* rollback used for adapter rejection, then
  re-raises. The adapter call sits **outside** the guard — after it commits
  (`record_trade_entry`: `active_trades.append` + `save_trade`), rollback can never run. (A3)
- **Per-dispatch isolation** — the live bar-processor dispatches SHORT then LONG in fixed
  `STRIKE_ORDER`, each `call / log / continue`, so one dispatch failure can't suppress the
  others. No parallelism, no reordering. (A3)
- **Single mutable identity for the guardrail.** A6 adds one fail-closed blocker
  (`SIDE_AWARE_RECON_REQUIRED`) on the LIVE submit gate; PAPER never reaches it. (A6)
- **Verify-then-certify cadence.** Behavioral change only where necessary; every behavioral
  phase was followed by certification (byte-identical replay, restart parity) rather than more
  features.

---

## 3. Certified guarantees

1. Invalid LONG/SHORT ownership cannot be configured. *(A1 — reject-explicit disjoint validation)*
2. LONG and SHORT decisions are independent. *(A2 — mutex is the only cross-side coupling)*
3. Entry execution is atomic. *(A3 — `_execute_entry` atomic-or-rolled-back)*
4. Dispatch failures cannot suppress unrelated dispatches. *(A3 — per-dispatch isolation)*
5. Replay remains byte-identical. *(A4 — all 4 goldens post-A3 ≡ pre-A3)*
6. Restart remains deterministic. *(A4 — restart parity PASSED)*
7. Existing single-side behavior is preserved. *(A4 — single-side goldens unchanged; A6 single-side LIVE unaffected)*
8. Independent LONG/SHORT execution is confined to PAPER until side-aware reconciliation exists. *(A6)*
9. LIVE cannot accidentally bypass that requirement. *(A6 — fail-closed on the submit gate; both-sides or unreadable config → block)*

---

## 4. Explicit non-goals (deferred to Project B)

Project A does **not** implement, and must not be assumed to contain:

- Side-aware reconciliation (per-side verdict, per-side gate).
- A side ownership model in the execution/broker layer (`strategy_side` on live orders/fills).
- Reconciliation schema changes / migration.
- Adoption / recovery logic (side attribution of orphans).
- Broker-side identity (order tag / client-order-id carrying side).
- LIVE certification for independent LONG/SHORT.

A6 is the temporary fence that Project B's B3 removes. Project A never owns a reconciliation
responsibility — it only refuses to go LIVE without one.

Also logged for Project B / hardening (pre-existing, out of Project A scope): `can_enter_long`
compares against possibly-None `ema/vwma/vwap` unconditionally (guarded-None fix recommended).

---

## 5. Evidence index

Design & rationale
- `PLAN-independent-long-short-architecture.md` — full Phase 0 architecture (v3-final): disjoint
  selection, Identity-Chain + Config-Immutability laws, per-phase specs, A3 dispatch contract
  (§5b) + `_execute_entry` exception-safety audit (§5b.1).

Certification
- `pythonbackend/docs/A4-certification-report.md` — executed evidence: all 4 golden scenarios
  post-A3 ≡ pre-A3 byte-identical (incl. the adapter-rejection rollback path), restart parity
  PASSED, full suite green; baseline-correction note (FINAL_PARITY_REPORT 2026-05-17 is stale;
  valid check is vs parent `bb4d0b5`); dual-entry item closed on existing proof.
- `trading-ui/docs/A5-ui-verification-and-A6-note.md` — UI verification (per-strike/per-trade,
  no defect, no code change; browser smoke pending reviewer) + the A6 guardrail design note.

Regression suite (backend)
- `tests/test_independent_sides_validation.py` — A1 disjoint config validation (+ single-side).
- `tests/test_independent_decision_evaluation.py` — A2 per-side decision independence.
- `tests/test_execute_entry_exception_safety.py` — A3 atomic rollback + adapter-boundary.
- `tests/test_a6_side_aware_recon_guardrail.py` — A6 fail-closed LIVE guardrail.
- Parity tools: `python -m parity.test_restart_parity` (restart) and `scripts/certify_parity.py`
  (golden replay hashes).

Merged PRs
- A1 config validation — #116 (`bbac8ec`)
- A2 decision independence — #117 (`933cef6`)
- A3 concurrent dispatch + exception-safety — #118 (`50083d4`, parent `bb4d0b5`)
- A4 certification — #119 (`eb9af26`)
- A5 UI verification + A6 guardrail note (docs) and A6 guardrail (`SIDE_AWARE_RECON_REQUIRED`) —
  final PRs (see handoffs; A6 = `feature/proj-a6-side-aware-recon-guardrail`).

---

## 6. Verdict

**Project A: COMPLETE.** Independent LONG/SHORT runs and is fully validatable in PAPER; LIVE
both-side is fail-closed behind the A6 guardrail. The Project A / Project B boundary is clean:
Project A = safe independent execution in PAPER + LIVE guardrail; Project B = side-aware
reconciliation for LIVE. **Project B is not started and requires separate approval.**
