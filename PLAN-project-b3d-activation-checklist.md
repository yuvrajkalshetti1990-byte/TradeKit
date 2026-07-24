# Project B3D — Activation Checklist (review BEFORE any code)

Status: **CHECKLIST FOR REVIEW. No B3D code written.** B3D is the single irreversible
step of the whole program: it removes the A6 fence and switches the production submit gate
to the per-side reconciliation verdict, enabling independent **both-side real-money LIVE**
execution. This document is the go/no-go gate. B3D begins only after this is approved.

B3D scope is EXACTLY four items (nothing else):
1. switch the production submit gate to the side-aware reconciliation verdict,
2. remove the A6 `SIDE_AWARE_RECON_REQUIRED` guardrail,
3. execute the complete LIVE certification matrix,
4. stop for final approval before merge.

---

## 1. What B3D changes (precise surface, for reviewer orientation)

**Two distinct gates exist today — B3D touches both, and only these:**

| Gate | Location (today) | Today | B3D |
|------|------------------|-------|-----|
| A6 config fence | `execution_service._readiness_ok` (lines ~272-283) + `_LIVE_BLOCK_REASON["SIDE_AWARE_RECON_REQUIRED"]` (~118) | both-legs-enabled → append `SIDE_AWARE_RECON_REQUIRED`, `allowed=False` | **remove** the `_both_sides` block + the reason entry |
| Reconciliation submit gate | `is_new_live_submit_blocked` (`live_lifecycle_runtime.py:275`) → `is_live_entry_blocked_by_reconciliation(broker, account)` (line 310, **no side**) | account-level verdict | thread the entry's `strategy_side` → per-side verdict |

**Gate callers that pass the side in B3D** (the side is already known at each):
- `live_execution_service.py:112` — `is_new_live_submit_blocked(...)` per leg; the leg already carries `strategy_side` (B1). Thread it.
- `guarded_mutation.py:60` — same call; thread the side from the mutation's order.

**Deliberately unchanged in B3D:**
- `live_preparation._check_reconciliation` (account-level readiness) and `live_reconciliation_routes.py:43` (read-only status) — the dashboard aggregate stays account-level; per-side evidence is already surfaced (B3C). (Any per-side dashboard rendering is a separate UI task, not in B3D.)
- Every other LIVE safety gate (see §4).
- PAPER path, replay/restart parity, B1/B2/B3-foundation/A/B/C.

**Test change:** `test_a6_side_aware_recon_guardrail.py` (3 tests) is retired/replaced by a per-side production-gate test asserting the new truth table at the real submit boundary.

---

## 2. Prerequisites (all must be TRUE before flipping)

Code / merge state
- [ ] B1, B2, B3-foundation (resolver), B3A, B3B, B3C all merged to `main`.
- [ ] Full backend suite green on `main` (reconciliation, readiness, adoption, recovery, forced-entry, parity).

Runtime data state (verify in the target environment, current IST session)
- [ ] Reconciliation runtime is enabled (`LIVE_LIFECYCLE_RUNTIME_ENABLED=true`) and a real read-only broker pass has run this session.
- [ ] For EACH side to be enabled LIVE: a fresh **per-side** `live_reconciliation_state` row exists (`{broker}:{account}:{SIDE}`) with `status=CLEAN`, `checked_at` in the current IST session. (If only the account-level row exists, the per-side gate fail-closed-blocks — B2 migration rule. This is the #1 pre-flight trap.)
- [ ] No unresolved orphans / `RECONCILIATION_REQUIRED` on either side.
- [ ] A1 disjoint restricted strike scopes validated for both sides (no shared final strike).

Broker / safety state
- [ ] Static IP allowlisted (M2 proof fresh); broker session valid; trading capability OK; risk config present; kill switch armed and reachable.
- [ ] Daily Fyers/Zerodha token valid for the session.

Operational
- [ ] Supervised window agreed (operator watching); square-off procedure rehearsed.
- [ ] Go/No-Go sign-off recorded.

---

## 3. LIVE certification matrix (must all pass before merge)

Automated (offline, in the B3D PR)
1. **Single-side SHORT LIVE** — per-side gate verdict == prior account-level verdict (byte-identical allow/block). 
2. **Single-side LONG LIVE** — symmetric.
3. **Both-side, both fresh CLEAN** — both sides ALLOWED (the capability A6 previously blocked).
4. **Both-side, SHORT blocked / LONG clean** — SHORT blocked, LONG allowed (independence; the core new guarantee).
5. **Legacy account-only verdict** — both sides BLOCKED until first per-side write (migration, fail-closed).
6. **A6 removed** — both-legs-enabled config no longer auto-appends `SIDE_AWARE_RECON_REQUIRED`; the per-side gate is the sole reconciliation authority.
7. **Other LIVE safety gates still fire** — kill switch / static IP / broker session / capability / risk / market-data freshness / per-strike mutex each independently block (regression).
8. **PAPER + replay + restart parity unchanged** — golden replay byte-identical; restart parity passes; PAPER never reaches the gate.

Supervised LIVE (operator, cannot run in-sandbox — no live broker/market)
9. Both sides enabled, one small-size straddle per side at market open, verify: two independent per-side verdicts, real fills recorded with correct `strategy_side`, per-side P&L correct, exits clean, restart reconciles both sides independently.

---

## 4. Safety gates that REMAIN after A6 is removed (defense-in-depth)

A6 was a *temporary* fence, not the safety system. After removal these still gate every LIVE entry, both sides:
- Per-side reconciliation verdict (the new gate) — fail-closed, IST-session-scoped.
- Kill switch (account MTM day halt).
- Static IP allowlist (M2 proof).
- Broker session validity + trading capability.
- Risk limits; market-data freshness (tick-age); per-strike Pine mutex (`lSig`/`lSigLong`) — no strike ever traded by both sides.
- Disjoint restricted scopes (A1); forced-entry one-shot; immutability invariants.

---

## 5. Rollback plan

The B3D **code** is fully revertable; the **capability** (real orders already placed on both sides) is not — so rollback has an operational half and a code half.

Immediate (operational, no deploy)
1. **Config single-side fallback** — disable the second side in config. The system instantly returns to the proven single-side path (A6 was only ever a both-side fence). This is the fastest, safest containment.
2. **Kill switch** — account MTM halt squares off all positions (both sides) and blocks new entries for the session.
3. If a side shows a bad per-side verdict, it fail-closed-blocks that side automatically — no action needed to STOP new entries on a broken side.

Code (deploy)
4. **Revert the B3D PR.** This re-adds the A6 fence and reverts the submit gate to account-level. Safe because:
   - Per-side verdict rows (B2) and `strategy_side` columns (B1) are additive — they remain, harmless, read by nothing after revert.
   - No schema migration to undo.
   - B3A/B/C stay merged (they're independently safe and gated).
5. After revert, both-side LIVE is fenced again; single-side LIVE is unaffected throughout.

Rollback triggers (pre-agreed)
- Any per-side verdict disagreeing with broker truth in the supervised run.
- A naked/mismatched leg, wrong-side attribution, or P&L divergence.
- Any LIVE safety gate failing to fire in cert scenario 7.

---

## 6. Go / No-Go

Proceed to implement B3D only when: §2 all checked, §1 surface confirmed with the reviewer,
and the rollback plan (§5) is accepted. B3D then lands as ONE PR, runs the §3 automated
matrix, and **stops for final approval before merge** — the supervised LIVE run (scenario 9)
happens under operator control, not in-sandbox.
