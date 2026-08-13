# LIVE Operational Runbook (Zerodha)

> Scope: operating the gated LIVE execution path. **LIVE is currently BLOCKED** by
> three independent backstops — capability flag `False`, kill switch engaged,
> readiness NO-GO. Nothing in this runbook enables LIVE; it documents the human
> procedures required *before* and *around* a supervised first order.
>
> Status: LIVE-7C complete (position reconciliation + fail-closed gate + M2
> lifecycle proof). Prerequisites in §0 are still open and are operational, not code.
> Last updated: 2026-06-24.

---

## 00. Deployment certification (runs before §0, on every deployment)

Deploy the backend with the official pipeline — never a bare `pm2 restart`:

```bash
ssh root@72.60.202.180
bash /root/TradeKit/deploy/deploy.sh        # add --no-pull to redeploy the current commit
```

It restarts the backend, waits for `GET /` to return HTTP 200, then runs
`pythonbackend/scripts/pre_live_readiness.py` and **fails the deployment** if the
report is not `Overall PASS`. Every run leaves a timestamped artifact:

> **Market-hours guard.** The pipeline refuses to restart between 09:15 and 15:30 IST
> Mon–Fri — a mid-session restart drops the tick + candle loops and forces rehydration
> (RCA 2026-07-16: stop/restart churn → orphaned trades + a naked leg). Deploy after
> 15:30 IST, or override with `--force-market-hours` only after confirming there are no
> open positions and no working orders. The read-only gate itself is always safe to run
> standalone, including mid-session.
>
> **First deployment after this lands:** `deploy.sh` performs the pull, so it cannot pull
> itself onto the server. One time only — `git pull` manually, then
> `bash deploy/deploy.sh --no-pull`. Every deployment after that is the plain form above.

```
deployment_logs/pre_live_readiness_YYYYMMDD_HHMMSS.log
```

The report certifies five sections — `RUNTIME`, `SCHEMA` (the `strategy_side`
column on `live_orders` / `broker_fills` / `live_reconciliation_state`),
`MIGRATION`, `RECONCILIATION` (per-side `ZERODHA:DEFAULT:SHORT` + `:LONG` rows),
and `BROKER`. It is **fail-closed**: `UNKNOWN` in a gating section is `FAIL`, because
unproven readiness is not a GO.

Run it standalone at any time (it is read-only — safe during market hours):

```bash
cd /root/TradeKit/pythonbackend
python3 scripts/pre_live_readiness.py            # human report
python3 scripts/pre_live_readiness.py --ci       # KEY=VALUE lines for CI/CD
python3 scripts/pre_live_readiness.py --json     # full structured facts
```

`--ci` emits a stable, greppable contract (exit `0` = PASS, `1` = anything else):

```
PRE_LIVE_READINESS=PASS
RUNTIME=PASS
SCHEMA=PASS
MIGRATION=PASS
RECONCILIATION=PASS
BROKER=PASS
OVERALL=PASS
```

On failure the same keys are emitted with `FAIL`/`UNKNOWN` values, followed by one
`REASON=` line per blocking section.

> **Scope boundary — do not erode this.** The script is a *deployment certification*
> tool. It is not imported by `main.py`, backend startup does not depend on it, and it
> must **not** be attached to a pm2 post-start hook, a systemd `ExecStartPost`, or any
> pre-trade path. Deployment certification and runtime trading are separate concerns;
> keeping them separate is why the engine has no diagnostic dependencies.
>
> **Overall PASS certifies the deployment, not the trading session.** It does not
> replace §0 — in particular P5/P6/P7 and the capability/kill-switch gates below still
> apply before any supervised LIVE order.

---

## 0. Pre-LIVE prerequisites (must all be GREEN before §1)

| # | Prerequisite | Check | Owner |
|---|---|---|---|
| P1 | Zerodha instruments master present | `data/zerodha/instruments.csv` exists; `resolver_readiness()` = READY | Ops |
| P2 | Broker registry auth/session | `/auth/status` `connected=true`, `broker=ZERODHA`; registry strategyExecution account has stored token | Ops |
| P3 | Static egress IP whitelisted | `python3 scripts/m2_preflight.py --write-proof` → `staticIpv4Ok=true` (expects `72.60.202.180`) | Ops |
| P4 | Risk limits configured | dailyMtm / dailyLoss / maxLots / maxOpenOrders all non-null in readiness | Ops |
| P5 | M2 read-only broker proof FRESH | `python3 -c "from app.services.m2_proof import proof_status; print(proof_status())"` → `state=FRESH` | Ops |
| P6 | M2 lifecycle proof PASS | `python3 scripts/m2_lifecycle_proof.py` → `result=PASS` (artifact `data/m2_lifecycle_proof.json`) | Eng |
| P7 | Position reconciliation CLEAN this session | `python3 scripts/live_reconcile.py --positions` (see §6) → overallStatus OK, then `--persist` | Ops+Eng |

> Capability flip (`LIVE_SEND_CAPABILITY_IMPLEMENTED`) and kill-switch disengage are
> **out of scope of this runbook** and require a separate, explicitly-approved change.

### 0a. Instrument master bootstrap (satisfies P1)

P1 (`data/zerodha/instruments.csv` present, `resolver_readiness()` = READY) cannot be
satisfied in isolation: refreshing the master needs a valid Zerodha session, and the
session is configured through the same Broker Routing UI as P2. Order matters — run
this sequence (it resolves the circular dependency P2 → master → P1):

1. **Configure the Zerodha account** in Trading Settings → Broker Routing (api_key +
   secret on the `strategyExecution` account).
2. **Login via Kite OAuth** from that account card → the access token is stored in the
   broker registry (`data/broker_registry.json`).
3. **Refresh the master** using the stored token:
   ```bash
   cd pythonbackend && python3 scripts/refresh_zerodha_instruments.py --refresh
   ```
   (downloads → validates → atomic-writes `data/zerodha/instruments.csv`).
4. **Verify READY** (read-only, no network mutation):
   ```bash
   cd pythonbackend && python3 scripts/refresh_zerodha_instruments.py --status
   ```
   Expect `resolver_readiness()` = READY (master fresh < 25h, NIFTY CE probe resolves,
   expected lot sizes NIFTY=65 / BANKNIFTY=30). BLOCKED/UNKNOWN → P1 stays RED.

> The master is stale after ~25h (`STALE_THRESHOLD_HOURS`). Tokens expire daily ~6am
> IST, so steps 2–4 are a **daily** operational task before §1.

---

## 1. First LIVE order checklist (supervised)

1. Confirm all §0 prerequisites GREEN. If any is RED → **STOP**.
2. Confirm market is open and within the strategy's configured entry window.
3. Run a session-start reconciliation (§6) and `--persist`. Verify the persisted
   state is `CLEAN` and dated **today (IST)** — the hardened gate (LIVE-7C) blocks
   any submit unless a fresh CLEAN verdict exists for the current IST session.
4. Two humans present (operator + engineer). Keep the Zerodha web/mobile terminal
   open on the execution account for independent confirmation.
5. Capability/kill-switch enablement is a separate approved step — perform it only
   per that approval, then immediately watch the first order.
6. On the first signal: confirm in logs `LIVE_EXEC_ALL_GATES_PASSED` →
   `ACKNOWLEDGED`, and that the broker terminal shows the **two legs** (CE + PE).
7. Confirm `live_orders` rows show `ACKNOWLEDGED` then `FILLED` (via order-status
   sync), and the broker tradebook shows matching fills.
8. If anything is ambiguous → engage the kill switch (§5) and reconcile (§3/§4).

---

## 2. Restart recovery procedure

The FastAPI lifespan runs a **DB-read-only** startup scan (`startup_recovery_scan`);
it blocks new submits if any in-flight / UNKNOWN / reconciliation-required
`live_orders` row exists. It does **not** auto-flatten.

1. On restart, check logs for `LIVE_RECOVERY_SCAN_CLEAN` (nothing to do) or
   `LIVE_RECOVERY_IN_FLIGHT` / `LIVE_RECOVERY_BLOCK_NEW_SUBMIT`.
2. If in-flight orders are listed:
   - `python3 scripts/live_reconcile.py --restart-recovery` (report only).
   - Resolve each via broker-confirmed status sync:
     `python3 scripts/live_reconcile.py --restart-recovery --apply`.
3. Run a position reconciliation (§6) and `--persist`. The gate stays BLOCKED until
   a fresh CLEAN verdict is recorded.
4. Do **not** place new orders until both the order scan and position reconciliation
   are CLEAN. Never auto-close a position to "clear" a block — investigate first.

> Note: the crash-recovery path (`_reconcile_paper_active_trades_on_recovery`) is
> separate from the LIVE order scan above and runs on any `CRASH_RECOVERY` startup.
>
> **STOP-2 advisory — CLOSED (C6 Phase 2, 2026-08-11).** The legacy Fyers reconciliation
> block in `StrategyRunner.start()` has been **deleted**. Two corrections to the previous
> wording of this note, both found by the C6 Phase 2 audit:
>
> * It understated the fault. The block read positions from the MARKET-DATA broker, where
>   no strategy order is ever placed, so it saw an empty book for every strategy symbol
>   and could reset `lSig` on **any** startup — not only "transiently, out of hours".
> * The claim that the crash-recovery path was "separate and unaffected" was wrong at the
>   shipped config. That path's only call site was the `else` of
>   `if self.config.trading_mode == "live"`, and `tradingMode` **is** `"live"` in
>   `strategy_config_nifty.json` (it is the DATA mode, orthogonal to `executionMode`). The
>   Fyers block ran in its place, so the crash-recovery reconciler never executed in
>   production. It is now hoisted and guarded on `CRASH_RECOVERY` alone.
>
> LIVE broker reconciliation is now owned solely by Chain B (Zerodha:
> `run_position_reconciliation` → `reconcile_live_state` → `live_reconciliation_state`
> → `is_new_live_submit_blocked`), which is the chain this runbook already documents.

---

## 3. Unknown-order recovery

An `UNKNOWN` live order = an ambiguous submit (we do not know if the broker accepted
it). It **always** blocks new submits (group-agnostic) and is never auto-resolved.

1. Identify: `python3 scripts/live_reconcile.py` lists UNKNOWN / recon-required rows.
2. Query the broker for the order's true state:
   `python3 scripts/live_reconcile.py --sync-order <live_order_id>`
   (or `--poll <id> --attempts N` to poll to a terminal state).
3. The sync transitions the DB row to the broker-confirmed status (FILLED / REJECTED
   / CANCELLED) and records any fill — read-only GET, no mutation.
4. If the broker shows a **fill**, treat the position as real: reconcile (§6),
   and if you must exit, do so **manually via the broker terminal** (§5/§6) — the
   system's LIVE square-off is intentionally rejected.
5. Re-run reconciliation (§6) and `--persist`. Only proceed when CLEAN.

---

## 4. Reconciliation-required recovery

`RECONCILIATION_REQUIRED` / `BLOCKING_MISMATCH` means DB truth and broker state
disagree (qty/sign/fill/position mismatch). New LIVE submits are BLOCKED.

1. Inspect the report: `python3 scripts/live_reconcile.py` (read-only). Note each
   `mismatch.type` and `recommendedAction`.
2. Mismatch types and meaning:
   - `POSITION_SIGN_MISMATCH` (BLOCKING) — local and broker net positions have
     opposite sign. **Most dangerous.** Manual review mandatory.
   - `POSITION_LOCAL_ORPHAN` (BLOCKING) — local fills imply a position the broker
     does not show. Confirm via broker; do **not** auto-close.
   - `BROKER_POSITION_DB_MISSING` (BLOCKING) — broker holds a position with no DB
     ownership. Adopt into DB or flatten manually.
   - `POSITION_QTY_MISMATCH` (WARN) — same sign, magnitude differs. Operator ack.
   - `POSITION_BROKER_ORPHAN` (WARN) — broker shows a position; local nets flat.
   - `QTY_MISMATCH` / `FILL_MISMATCH` / `PRICE_MISMATCH` (BLOCKING) — order-level.
3. Resolve the underlying discrepancy at the broker (manual square-off / position
   adoption) until the broker and DB agree.
4. Re-run the reconciliation; once `overallStatus=OK`, record it:
   `python3 scripts/live_reconcile.py --positions --persist`.
5. If you have manually confirmed the system is consistent but the report cannot be
   made OK automatically, an operator may force-clear with **explicit sign-off**:
   `python3 scripts/live_reconcile.py --mark-clean` (refused while the live report is
   RECONCILIATION_REQUIRED — resolve first).

---

## 5. Kill-switch procedure

The kill switch is the master block on all broker mutations (place/cancel/modify).
It is engaged by default.

- **Engage immediately** if: any order looks wrong, positions diverge, a naked leg is
  suspected, the feed is degraded, or anyone is unsure. When in doubt, engage.
- Mechanism: the kill switch is controlled via `app/adapters/live_kill_switch.py`
  (env `KILL_SWITCH_*`). Engaging it makes every `submit_live_order` / `cancel` return
  `KILL_SWITCH:<reason>` before any broker call — confirmed by the gate chain.
- Engaging the kill switch does **not** flatten existing positions. After engaging:
  1. Square off any open positions **manually via the Zerodha terminal** (§6).
  2. Run reconciliation (§6) and confirm DB ↔ broker agree.
  3. Do not disengage until the cause is understood and reconciliation is CLEAN.
- Disengaging the kill switch is a deliberate, approved action — never casual.

---

## 6. Manual broker reconciliation procedure

The authoritative cross-check between system state and the broker.

**Read-only report (safe, anytime):**
```bash
cd pythonbackend
python3 scripts/live_reconcile.py               # orderbook + tradebook report
python3 scripts/live_reconcile.py --positions   # + net position book (LIVE-7C)
```
The runtime reconciler (`run_position_reconciliation` in `live_lifecycle_runtime.py`)
fetches orderbook + tradebook + **net positions** (GET only), derives local net per
symbol from `broker_fills` (BUY=+qty, SELL=−qty), compares, and classifies per §4.

**Record the verdict (so the gate can act on it):**
```bash
python3 scripts/live_reconcile.py --positions --persist   # persist CLEAN / REQUIRED
```
- A persisted `CLEAN` dated **today (IST)** is the *only* thing that unblocks LIVE
  submits (LIVE-7C session-based freshness). A prior-session CLEAN does **not** count.
- Any fetch failure or missing creds persists `MANUAL_INTERVENTION_REQUIRED`
  (fail-closed) — the gate stays BLOCKED.

**Manual square-off:** the system intentionally does **not** auto-square-off LIVE
positions. To flatten: place the closing order **yourself in the Zerodha terminal**,
then re-run reconciliation (§6) so DB and broker agree and the verdict is re-recorded.

---

## 7. `EXIT_SHAPE_UNKNOWN` — a LIVE exit was refused (C6 Phase 3A)

**What it means.** The engine could not PROVE which legs the position holds, so it
refused to build exit orders rather than guess.

An exit's leg set is derived from that trade's own ENTRY rows in `live_orders`
(broker-fill truth — the same source the exit quantity has always used). If those are
absent it falls back to `trades.option_type`. `EXIT_SHAPE_UNKNOWN` means **neither**
resolved, i.e. nothing on record shows this trade ever opened anything.

**Why it is not a trap.** Any genuinely open leg has entry rows in `live_orders` and
resolves normally. This code fires only when there is nothing demonstrably open to
close. The behaviour it replaced was worse: an unresolvable shape defaulted to a
CE+PE straddle, and the leg that was never opened got sized from config and sent as a
marketable LIMIT — opening a brand-new position (a **naked short** when exiting a
long) that the engine could not see, exit or MTM, while its fill silently inflated
`trades.exit_price`.

**Log lines.** `LIVE_EXIT_SHAPE_UNRESOLVED` (resolution failed, in `_live_exit`) then
`LIVE_EXIT_SHAPE_UNKNOWN` (the refusal, in `_live_two_leg`, after the readiness gate).
No order is constructed or sent.

**Operator procedure:**
1. Do **not** retry the exit — it will refuse again, deterministically.
2. Establish whether a real position exists: `python3 scripts/live_reconcile.py --positions`.
   A genuine holding shows up as `BROKER_POSITION_DB_MISSING` or a shape mismatch (§6).
3. If the broker **is** flat, the engine's runtime state is stale. Reconcile and record
   the verdict (§6); no broker action is needed.
4. If the broker **is** holding a position, square it off **manually via the broker
   terminal** (§5/§6) and then reconcile. Never hand-craft an exit to "clear" this —
   the whole point is that the correct leg set is unknown.
5. Record what the entry-order gap was. A LIVE position with no `live_orders` entry
   rows is itself a defect worth an RCA.

**Related codes on the same path:** `LIVE_EXIT_SHAPE_DISAGREEMENT` (entry orders and
the trade record disagree — the broker's legs win, exit proceeds, investigate after)
and `LIVE_EXIT_LEGS_FROM_TRADE_ROW` (no entry rows; the leg set came from the trade
record — exit proceeds, and the quantity is a config recompute rather than fill truth).
Both are warnings, not refusals.

---

## Quick reference — what blocks a LIVE submit

A submit reaches the broker only if ALL pass (any one blocks, fail-closed):

1. Kill switch disengaged (default: engaged → block)
2. Capability flag `LIVE_SEND_CAPABILITY_IMPLEMENTED=True` (default: False → block)
3. Rate limiter has budget
4. **Submit gate**: no in-flight/UNKNOWN/recon-required order **and** a fresh CLEAN
   reconciliation verdict for the current IST session (LIVE-7C). No row / stale /
   REQUIRED / MANUAL / MISMATCH → block. Read error → block.
5. No duplicate (per correlation/instrument)
6. Valid order shape + correlation id
7. Send adapter itself enabled (hard-disabled today)

**EXITS additionally require a provable leg set** (C6 Phase 3A, §7): entry orders on
record, or a resolvable `trades.option_type`. Exits are otherwise deliberately NOT
gated by reconciliation or entry-grade readiness — an open position must always be
flattenable.
