# Independent LONG/SHORT — Architecture Design (Phase 0, v2)

Status: **DESIGN ONLY — no code, no schema, no migrations, no PR.** v3 (APPROVED) — operator final decisions applied: (1) duplicate selections REJECTED explicitly, no auto-move; (2) `forced_entry_used` stays singular, no StrikeState redesign in Project A; (3) new Architecture Law — unbroken identity chain Runner → Direction → Selected Strike → Trade; (4) Project A resequenced to six phases (A1–A6); (5) mandatory operator review after every phase, hard-gated at A3 and A4.
Prior: v2 (DISJOINT-SCOPE → NON-IDENTICAL-SELECTION + field-complete interference audit); v1 (initial). Method: every claim traced to current `main` (file:line inline).

---

## 1. Executive summary

LONG and SHORT become independent strategies with independently selected strikes. The design rests on three proven facts: per-side config/signal/MOE independence already exists; the only mutual exclusion in the system is **per-strike** and is frozen Pine parity (`entry_engine.py:63-65,122-124`) — which acts as a runtime mutex guaranteeing a strike hosts at most one live logical trade at a time; and reconciliation (the only side-blind layer) binds in LIVE only, never PAPER. The business invariant — *the two sides' currently-selected strikes must not be identical* — is enforced dynamically at selection time and backstopped at entry time by that existing frozen mutex. **No permanent strike-range ownership is introduced (proven unnecessary in §3.2), no StrikeState redesign is required (proven field-by-field in §4), and no DB change is needed for Project A.**

**Go/No-Go: GO for Project A (PAPER-scoped, phases A1–A6, operator review after every phase) · HOLD Project B (side-aware reconciliation) until A is PAPER-validated · NO-GO on LIVE enablement of independent both-side trading before Project B completes.**

---

## 2. Current architecture (traced — unchanged from v1, condensed)

- **Execution ownership**: `ExecutionService` per runner is the single boundary; PAPER → `paper_execution_adapter.open_strategy_trade` directly (`execution_service.py:193`, zero reconciliation references in `paper_adapter.py`); LIVE → `_live_two_leg` with one `straddle_group_id` per entry (`:520,579`). Recon gate binds only in LIVE (`live_lifecycle_runtime.py:309-310`, `live_preparation.py:375-376`).
- **StrategyRunner lifecycle**: one runner per index; candle loop owns indicators/signals; tick loop owns SL/TGT/TSL/time-exit and delegates market-open entries to MarketOpenEntryService — which is already fully per-side (`market_open_entry_service.py:150-175`). Time-exit lifecycle lock is already per-direction (`self._time_exit_fired: set[str]` holding `"SHORT"|"LONG"`, `strategy_runner.py:264`, cleared in day_reset).
- **StrikeState lifecycle**: per-strike; split by side for position flags/entry prices/counters; single-slot for live-trade execution-control fields (§4).
- **Trade lifecycle**: `Trade.direction` persisted (`db/models.py:80-166`); `TradeState.active_trades` is a **list** (`trade_state.py:119-166`); exits are per-trade; P&L is direction-aware (`strategy_runner.py:1691-1693`).
- **Reconciliation ownership**: detection per broker order + per broker position (symbol-netted); verdict + LIVE gate at account level (`{broker}:{account}` row, `live_models.py:689`; fail-closed truth table `live_reconciliation.py:480-502`). No side identity in `live_orders`/`broker_fills`/recon state.
- **Restart/rehydration**: CLEAN_START seeds P&L/banked; CRASH_RECOVERY restores positions from same-day trade rows, which carry `direction` + `strike_label` — attribution is already two-keyed.

---

## 3. The invariant: NON-IDENTICAL-SELECTION (replaces v1 DISJOINT-SCOPE)

### 3.1 Definition
Each side independently selects its strike(s) — manually or via the Strike Selection Master. The **only** cross-side rule:

> At any moment, SHORT's currently-selected strike and LONG's currently-selected strike must not be identical.

Enforcement at three layers, none of which partitions the strike table permanently:

1. **Selection time** (config save / auto-selection commit) — **REJECT EXPLICITLY (operator decision v3):** a selection that would make the two sides' current selections identical is rejected with a blocking UI error + API validation error. The system **does NOT auto-move, shift, or alter the other side's selector** — neither side's selection is silently mutated. The operator resolves the collision by explicitly changing one side. This applies equally to manual selection and to the Strike Selection Master auto-selection commit: if auto-selection would collide with the other side's current selection, the commit is rejected and surfaced, not silently reconciled.
2. **Entry time** (backstop, already exists — frozen): even if selections drifted, `can_enter_short` on a strike with `lSigLong != 0` returns `long_active_blocks_short`, and vice versa (`entry_engine.py:63-65,122-124`). A strike physically cannot host both sides simultaneously. This is Pine parity, frozen, and requires **zero modification**.
3. **Rehydration time**: if a persisted open trade's strike equals the *other* side's current selection, restart proceeds (the position is truth) but the colliding *selection* is flagged as a blocking config error to resolve — positions are never adopted ambiguously, selections are never auto-rewritten.

### 3.2 Why permanent strike-range ownership is NOT required (proof)
The v1 DISJOINT-SCOPE proposal made strike→side ownership static. The operator challenged it; the challenge is correct. Evidence that static ownership adds nothing:

- **Simultaneity safety does not come from ownership — it comes from the frozen per-strike mutex** (layer 2). Two sides on one strike at the same time is unreachable regardless of how selections are configured. Static ownership would duplicate a guarantee the frozen engine already provides.
- **Sequential reuse is already today's behavior.** Both sides can trade the same strike sequentially today (short exits, long enters later — same StrikeState). §4 audits every singular field under exactly this pattern and finds current semantics preserved (one caveat, §4.4). Static ownership would *remove* an existing capability without buying safety.
- **Attribution does not need ownership.** Restart/history attribution is `trades.direction × strike_label` per trade row — correct even when a strike serves different sides at different times, because each trade row carries its own direction.
- The only thing static ownership would simplify is Project B's broker-position attribution (symbol→side by ownership). But Project B already needs order/fill-level attribution (`strategy_side` + broker tag) for manual/orphan orders, and that mechanism covers position attribution too (§7). Ownership is therefore not required there either.

Conclusion: the frozen per-strike mutex alone *satisfies the safety requirement* (no strike is ever traded by both sides) with zero config-time rule — this is proven, not asserted (§4, and `bar_processor.py:259,360` + `entry_engine.py:64-65,123-124`).

**Operator election (final, overrides the "less architecture" framing above for Project A):** despite the mutex making it unnecessary for *safety*, the operator has elected to enforce **explicit, disjoint, non-empty restricted scopes** as a deliberate Project A assumption (see A1 rules in §5) — for config-time explicitness of each side's ownership and to anchor later side-attribution. This is *dynamic* ownership (re-validated per save, freely changeable day-to-day), NOT the permanent static range-ownership rejected earlier. The two positions are consistent: safety does not require disjoint scopes (mutex), and the architecture nonetheless adopts disjoint restricted scopes by choice as the explicit selection model.

### 3.3 New Architecture Law (operator decision v3) — the Identity Chain

> **ARCHITECTURE LAW (Independent Sides): every active trade MUST maintain an unbroken identity chain of `Runner → Direction → Selected Strike → Trade` throughout its entire lifecycle** — from signal generation, through entry order, fill, position, exit, restart/rehydration, reconciliation, and history.

Meaning and enforcement (all four links already exist as data; the Law makes their continuity non-negotiable and adds no new abstraction):

- **Runner** — the per-index StrategyRunner that owns the trade (one runner per index today).
- **Direction** — `trades.direction` (SHORT | LONG), persisted and immutable in practice (`db/models.py:80-166`). This is the `strategy_side` identity of §4.1 (v1); the Law elevates "direction must never be lost or reassigned" to an invariant.
- **Selected Strike** — `trades.strike_label` (S1..S5) + `strike_price`, persisted per trade row. Because selection is dynamic (§3.1), the strike a trade was opened on is captured **on the trade row at entry** and is authoritative for that trade's whole life — a later re-selection of strikes never rewrites an open trade's strike.
- **Trade** — `trade_id`, immutable, threaded through `live_orders.trade_id` / `broker_fills.trade_id` / audit events.

Practical consequences this Law imposes on Project A (and, later, Project B):
1. **Rehydration must reconstruct the full chain or fail closed.** If a persisted open trade cannot be re-associated to its `(runner, direction, strike_label)` — e.g. its strike is no longer that direction's current selection — restart flags a blocking invariant rather than adopting the trade under an ambiguous identity (§3.1 layer 3, §4.4-adjacent). The FROZEN position-rehydration block is not modified; this is an additive pre-check.
2. **No lifecycle stage may derive direction/strike from live runtime selection instead of the trade row.** Exit, MTM, P&L, and history must read a trade's own `direction`/`strike_label`, never "the side's currently-selected strike" (which can differ from where the trade actually opened). Audit target for A2/A5.
3. **Project B inherits the chain into the execution/broker layer**: `strategy_side` on `live_orders`/`broker_fills` + the broker tag are exactly the mechanism that keeps the chain unbroken across the broker boundary and through reconciliation/adoption. The Law is the reason `strategy_side` (not `execution_channel`) is the correct identity — it is the same token as `Direction` in the chain.

This Law is the single most important safety addition of v3: it converts "we believe attribution is correct" into an enforced, checkable invariant at every stage, and it is what makes independent sides auditable after a restart.

### 3.4 Architecture Law (operator decision v3-final) — Execution state is immutable w.r.t. configuration

> **ARCHITECTURE LAW (Config Immutability of Execution State): once a trade is created, its direction and strike are derived EXCLUSIVELY from the persisted trade record — never from the operator's current selections or live configuration.**

This is the enforcement teeth for §3.3 consequence 2, stated as an absolute. A trade's `direction` and `strike_label`/`strike_price` are captured on the trade row at creation and are the sole authority for that trade's entire lifecycle — exit logic, SL/TGT/TSL, MTM, P&L, squareoff, restart/rehydration, reconciliation and history all read the trade row, never "which strike the side currently has selected." Consequently: an operator changing SHORT's or LONG's strike selection mid-session has **zero effect on any already-open trade** — the new selection governs only *future* entries. This directly preserves the LIVE-25 immutability invariant family (day-open confirmation must not mutate an open trade) and extends it to configuration: config is an input to entry decisions, never a mutator of live execution state. Any code path that would resolve an open trade's direction/strike from config is an invariant breach and must fail closed. This is a review criterion at A2 (decision logic), A4 (restart parity — a mid-session re-selection followed by restart must reconstruct trades from rows, unaffected by the new selection), and A5 (UI must label trades by their own row, not by current selection).

---

## 4. StrikeState / runtime interference audit — proof that no redesign is required

Scope of the claim: **two concurrent logical trades (one SHORT, one LONG) on two different strikes cannot interfere**, and sequential same-strike reuse preserves today's semantics. Every runtime field examined, grouped by isolation class, each with its safety *mechanism* (not assertion).

### 4.1 Class 1 — per-strike AND per-side fields (safe by structure)
Two sides on two strikes touch two different `StrikeState` objects; and even within one object these fields are side-split:

| Field(s) (`strike_state.py:49-69`) | Mechanism |
|---|---|
| `lSig` / `lSigLong` | separate flags per side; the frozen engine reads only its own side's flag for position state and the *other* side's flag only as the mutex |
| `ep` / `epLong` | separate entry prices per side |
| `cnt_short` / `cnt_long` | separate daily counters; each side's max-trades check reads only its own counter (`entry_engine.py:63,122`) |

### 4.2 Class 2 — per-strike single-slot live-trade fields (safe by the frozen mutex)
These fields track **the one live trade currently on this strike**: `current_trade_id`, `et`, `xt`, `ll` (short TSL), `hh` (long TSL), `sl_safe`, `trailing_sl_active`, `is_long`, `trig`, `banked`, `tick_high`/`tick_low` (`strike_state.py:55-66,86-88`).

- **Concurrent interference: unreachable.** For these to be contended, both sides would need live trades on the *same* strike simultaneously — blocked by the frozen entry mutex (layer 2 above) before any of these fields is written. The mutex is runtime enforcement in a frozen, parity-certified file — not a config convention that can drift.
- **Cross-strike interference: none by construction.** Each strike's exit engine (tick loop) reads/writes only that strike's fields; `is_long`/`ll`/`hh` on strike A are never consulted for strike B's trade.
- **Sequential same-strike reuse: identical to today.** On exit, the position-clear path resets `ep/epLong/ll/hh/current_trade_id/trailing state` (`strike_state.py:209-224`); a later opposite-side trade starts from a clean slot — exactly the short-then-long-same-strike sequence the system supports today. No new state transition is introduced.
- `banked`/`pnlPoints`: per-strike realized points, **already direction-agnostic today** (a strike's banked mixes its short and long trades' points now); rehydration seeds it per strike from same-day closed rows regardless of direction (Session 17 fix). Independent sides change nothing about these semantics.
- `tick_high/tick_low`: bar-scoped (reset every candle), consumed by whichever single live trade the strike holds — single-slot by the same mutex.

### 4.3 Class 3 — runner-level / global state (audited individually)

| State | Location | Verdict + mechanism |
|---|---|---|
| `DirectionalEngine` | `strategy_runner.py:158`, `directional_state.py` | **Shared market input, by design — not coupling.** It classifies market regime (DI/ADX/RSI bull/bear) from candles; it holds no position state and both sides consuming one market truth is Pine behavior, same as sharing RSI. No change. |
| `_time_exit_fired` | `strategy_runner.py:264-266` | **Already per-direction** — a `set` holding `"SHORT"`/`"LONG"`; blocks re-entry only for the fired direction; cleared in day_reset. Independent by construction. |
| Time-exit entry block | `_entry_blocked_by_time_exit(direction, now)` (`:1189-1192`) | Direction-parameterized — evaluates each side against its own config. |
| MTM ACCOUNT scope | `_mtm_halted["account"]` (`:259`) | Blocks ALL entries both sides — **intentional** (day kill switch, Session 18 semantics). Documented shared coupling, unchanged. |
| MTM STRATEGY scope | `_evaluate_mtm` / `_mtm_squareoff_scope` | Operates over the **set** of active SIGNAL trades (list-based; returns per-trade counts; `_has_active` uses `any()`). Two concurrent trades are natively in-model. A2/A4 test plan verifies squareoff closes both and floating P&L sums both. |
| Session/day reset | `daily_reset()` per strike + runner day_reset | Clears both sides' fields on every strike + `_time_exit_fired` — side-symmetric by inspection. |
| Notifications/audit | `record_trade_event`, `save_operational_event` | Append-only per `trade_id`; no cross-trade state. (Pre-existing `save_operational_event` kwargs bug noted in CLAUDE.md — untouched.) |
| ExecutionService | per-call | Stateless per entry; each entry gets its own `straddle_group_id`; PAPER adapter opens trades independently. |
| Candle/tick pipeline, caches | `_ltp_cache` etc. | Market data keyed by symbol — read-only inputs to both sides. |
| `forced_entry_used` | `strike_state.py:62-63` | **The one identified interference — sequential-reuse only.** See §4.4. |

### 4.4 The one honest caveat: `forced_entry_used` under sequential same-strike reuse
The flag is one-shot **per strike per session**, not per side (LIVE-21). Reachable edge: SHORT forced-enters strike A at its start_time and exits; LONG (later start_time) then *selects* strike A; LONG's forced entry on A is blocked by the already-consumed flag. Not reachable concurrently (mutex), not reachable when selections differ (the normal case) — only via intraday re-selection onto the other side's used strike.

Assessment: **fail-safe direction** (it can only *suppress* an entry, never duplicate one, never corrupt state) and MOE already emits a terminal decision record, so the outcome is loud, not silent.

**DECISION (operator, v3): `forced_entry_used` stays SINGULAR. `StrikeState` is NOT redesigned in Project A.** Required documentation deliverable (design/comments only, part of A2): the flag's exact semantics — one-shot per strike per session, side-agnostic — and the sequential-reuse edge above, surfaced in the MOE decision reason so any suppressed forced entry after an intraday re-selection is explainable from the single decision line. A per-side split is explicitly OUT of scope for Project A and is revisited only if a concrete need for forced-entry-after-reselection arises (a one-field change scoped to MOE/StrikeState, deferred by choice, not necessity). This is the only field in the entire audit whose semantics are even touched by independence, and only in an already-rare reuse pattern that is fail-safe.

### 4.5 Why no StrikeState redesign is required — exact statement
Because the three properties that a redesign would exist to provide are already provided elsewhere: (1) **single-occupancy per strike** is enforced by the frozen Pine mutex, so the single-slot fields are never contended; (2) **cross-strike isolation** is structural — every execution-control field lives on the strike's own object and is never read across strikes; (3) **side attribution** for persistence/restart rides on `trades.direction × strike_label`, not on StrikeState. A dual-slot StrikeState would therefore defend against states the engine makes unreachable, at the cost of touching frozen parity-adjacent code (`ll`/`hh`/`is_long` feed the exit engine) and re-certifying replay for zero behavioral gain. The audit found exactly one semantic wrinkle (§4.4), and it is fail-safe and deferred by choice, not necessity.

---

## 5. Project A — Independent Strategy Execution (PAPER-scoped), six phases (v3)

Each phase = its own PR. **Mandatory operator review after EVERY phase before the next begins** (operator decision v3) — with hard review gates called out at A3 and A4. Frozen files are not modified in any phase; if a test proves one must change → STOP and report (§16 rules). The Identity-Chain Law (§3.3) is a review criterion at every phase.

- **A1 — Configuration validation.** Enforce the **Project A assumption** at config-save: reject-explicitly with a blocking API validation error + UI error; **nothing auto-corrected/auto-moved/auto-selected** (§3.1 layer 1).
  - **PROJECT A ASSUMPTION (operator decision, final):** independent LONG/SHORT execution *requires* explicit, disjoint, non-empty **restricted** strike scopes for both sides. Each strategy owns only the strikes selected in its Restrict Scope config. This is enforced by validation and relied upon by the execution architecture. It is dynamic (re-validated every save), not permanent ownership. NB: the runtime per-strike mutex already prevents a shared strike (§3.2) — this assumption is *elected* to make each side's ownership **explicit at config time**, not because safety requires it.
  - **The five A1 validation rules (enforced only when BOTH legs are enabled — the domain of independent both-side operation):**
    1. `restrict_scope` must be enabled for BOTH SHORT and LONG → else `RESTRICT_SCOPE_REQUIRED`.
    2. Each side must select ≥ 1 strike (non-empty effective scope) → else `EMPTY_STRIKE_SELECTION`.
    3. The two sides' strike sets must be disjoint; any shared strike → `SIDE_STRIKE_OVERLAP` (lists the overlapping strikes).
    4. Existing overlapping configs LOAD unchanged (no startup block, engine keeps running) but CANNOT be saved until corrected.
    5. No auto-correct / auto-move / auto-select — the operator resolves it; the read surfaces a non-blocking warning carrying the same code.
  - Single-leg-enabled (or neither) → assumption N/A (no cross-side collision possible). Also includes the rehydration collision flag (§3.1 layer 3) and the Identity-Chain rehydration pre-check (§3.3 consequence 1). No behavior change for valid configs. *Validation: all five rules unit-tested (done — truth table green); save rejection surfaces code+message+overlap list; read surfaces the warning for a pre-existing violating config; single-leg unaffected; restart chain pre-check fires on an un-reassociable open trade.*
- **A2 — Independent decision evaluation.** Verify-and-test (mostly existing behavior): per-side start_time / ignore_logic / days / entry / exit evaluated independently on each side's selected strikes; per-direction time-exit; MOE both-sides-armed; the `forced_entry_used` semantics documented and surfaced in the MOE decision reason (§4.4 decision). Enforce §3.3 consequence 2 (every stage reads the trade's own direction/strike, never live selection). *Validation: PAPER matrix — SHORT-only, LONG-only, staggered start times, one side time-exited while the other continues.*
- **A3 — Concurrent dispatch.** **[HARD REVIEW GATE]** When both sides trigger on the same event, dispatch both entries in the same event with deterministic ordering (SHORT then LONG — documented), mirroring the existing two-leg straddle dispatch. Exits already independent per trade. *Validation: same-bar dual entry in PAPER; the A4 certification suite is the acceptance bar for this phase.*
- **A4 — Replay certification, restart parity, and PAPER validation.** **[HARD REVIEW GATE]** Dedicated validation phase: run all 4 golden scenarios (SHA-256 identical to `FINAL_PARITY_REPORT.md`) — single-side scenarios must be byte-identical to pre-change; add a new golden scenario for same-bar dual entry; `python -m parity.test_restart_parity` on 375 bars including a both-sides-active restart; full PAPER soak validating the Identity-Chain across entry→exit→restart. This phase gates whether A3's concurrency is parity-safe; a FAIL here stops the project. *Validation: all certs green; dual-entry determinism proven; restart reconstructs SHORT-only / LONG-only / both without ambiguity (§4 + §3.3).*
- **A5 — UI verification.** Audit-and-fix display only: strike table, AccountSummary / PinePnLTable, MTM strategy-scope panel, table-snapshot fields with two concurrent SIGNAL trades. Fix only defects found; no ownership moves. *Validation: desktop + mobile smoke with both sides active.*
- **A6 — Fail-closed `SIDE_AWARE_RECON_REQUIRED` LIVE blocker.** Additive readiness blocker whenever LIVE routing is selected with both legs enabled — enforcing PAPER-only independent trading until Project B. Removed by B3. *Validation: LIVE readiness shows the blocker; PAPER unaffected; single-leg LIVE unaffected.*

**Project A DB changes: none. API changes: additive validation errors only.**

---

## 5b. A3 Dispatch Contract (design — precedes A3 code; awaiting sign-off)

Grounded in the current flow: the entry loop is `for label in STRIKE_ORDER` (`bar_processor.py:112`, order fixed `[S1,S2,S3,S4,S5]` per `types.py:65`); per strike the order is short-exit → short-entry → long-exit → long-entry, each `await`-ed sequentially; dispatch = the `_execute_entry(...)` call (`:297` short, `~:397` long). Under the A1 disjoint-scope assumption each strike hosts at most one side; the per-strike mutex (`lSig`/`lSigLong`) is the only same-strike coupling.

**1. Decision completion before dispatch.** An entry is dispatched ONLY after its full decision resolves `allowed=True` — every gate in `can_enter_short/long` plus session/day/scope/time-exit/stale-tick/account-MTM-halt/frozen checks. Decision inputs are per-strike, read from the bar's candle-authority OHLC + that strike's state. The ONLY intra-bar cross-decision dependency is the same-strike mutex (short entering sets `lSig=-1`, blocking long on that strike) — frozen Pine behavior, moot under disjoint scopes. There is NO cross-STRIKE decision dependency: dispatching on S2 never changes S4's decision inputs.

**2. Deterministic dispatch ordering.** Strikes iterated in fixed `STRIKE_ORDER`; within a strike short-entry precedes long-entry (existing). Dispatch is strictly **sequential `await`** — NO async parallelism / `gather`; one dispatch fully completes before the next begins. A3 does NOT reorder to side-major and does NOT parallelize — this exact order is what preserves replay determinism.

**3. Independent success/failure handling.** A dispatch failure (exception, or a leg/broker rejection) on one strike/side MUST NOT abort or alter dispatch of any other strike/side on the same bar. **Current gap (A3's sole behavioral change):** the `STRIKE_ORDER` loop body has no exception isolation, so a raised error in one `_execute_entry` aborts the remaining strikes' entries. A3 isolates each dispatch so remaining entries still dispatch; isolation is fail-safe (a failed entry leaves that strike flat — no partial trade state, no inconsistent `forced_entry_used`, no effect on other strikes) and loud (never masks a failure as success). Exits are already independent per trade — unchanged.

**4. Logging expectations.** Each dispatched entry independently logs side + strike + trade_id + reason (existing `FORCED_ENTRY_USED` + trade-open events). A dispatch FAILURE emits one loud structured line (side, strike, error) at WARNING/ERROR — never swallowed. No change to existing decision/rejection logs.

**5. Replay invariants.** Single-side golden scenarios MUST be byte-identical (SHA-256) to pre-A3: the happy path (no exception) is unchanged — same order, same state writes, same parity-relevant logs. Dispatch order stays deterministic and fixed; no parallelism. The failure-isolation wrapper is INERT on the happy path (it changes behavior only when a dispatch raises — a path golden scenarios do not exercise). `forced_entry_used` and all per-strike state transitions are unchanged on the happy path. A NEW golden scenario for same-bar dual entry (SHORT on its strike, LONG on its disjoint strike) is added and certified in A4 (not A3).

**Scope fence:** A3 = concurrent dispatch only (the above). No replay/restart/reconciliation/UI work; those are A4/Project B. The one behavioral change (§3 failure isolation) touches the replay-critical entry loop and is validated by A4's certs — hence this contract is presented for sign-off before A3 code.

### 5b.1 `_execute_entry` exception-safety audit (pre-isolation gate)

Traced `EntryCoordinator._execute_entry` (`entry_coordinator.py:38-200`). Mutation timeline vs the first irreversible action:

| Step | Lines | Mutates? | Can raise? |
|---|---|---|---|
| Scope-valid / trading-session / label-scope guards | 60-96 | No (early `return`) | No |
| **StrikeState mutation** — `lSig/lSigLong, ep/epLong, et, trig, hh/ll, is_long, sl_safe, cnt_short/cnt_long` | 98-114 | **YES (in-memory, per-strike)** | No |
| Entry-metadata calc — `_calc_mode_str/_calc_regime_str/_calc_trade_type` | 116-131 | No (reads) | **YES** (e.g. `strike.indicators.chop` if `indicators is None`; arithmetic) |
| **First irreversible action** — `execution_service.execute_entry` (paper/live exec + DB trade create + `TradeState.active_trades` append happen INSIDE) | 139-151 | external | **YES** (may raise instead of returning `accepted=False`) |
| Rollback (reset strike → flat + persist) | 152-190 | reverses 98-114 | runs **only on `accepted==False`**, NOT on exception |
| Shadow dry-run | 196-200 | no | fully guarded (never raises out) |

**Finding — partial mutation IS possible.** `TradeState.active_trades` is mutated ONLY inside the adapter (the irreversible boundary), so a pre-adapter exception never leaves a half-appended trade — good. BUT `StrikeState` is mutated at 98-114 **before** the fallible metadata calc (116-131) and **before** the adapter (139). Two exception windows leave a phantom-occupied strike (`lSig=-1`/`lSigLong=2`, `ep`/`epLong` set, counter incremented) with **no trade and no rollback**: (1) a raise in the metadata calc; (2) a raise *inside* the adapter (the rollback is in the `accepted==False` branch, not an `except`).

**Why this matters for A3 same-bar isolation.** A bare `try/except: log; continue` at the dispatch site is INSUFFICIENT — the phantom `StrikeState` would (a) make that strike read as occupied, suppressing a legitimate later same-strike dispatch on the bar, and (b) persist beyond the bar and be snapshot by the candle loop → the exact 2026-07-14 phantom-position → crash-recovery phantom-time-exit class that the existing rejection rollback (169-190) was written to prevent. So an exception around dispatch CAN affect later dispatches and persistence unless the strike is reset.

**Required isolation design (revised, for sign-off).** A3 must make `_execute_entry` **atomic-or-rolled-back**: on ANY exception after the StrikeState mutation, run the existing rollback (reset strike → flat + best-effort persist, identical to the `accepted==False` path) before the exception propagates. Then the dispatch-site isolation is the simple `log + continue`. Both parts are happy-path-INERT (no exception → byte-identical; golden scenarios never raise) and are validated by A4 certs. This keeps rollback ownership inside the coordinator and touches the phantom-critical path minimally. Net A3 change = (i) an `except` in `_execute_entry` that reuses the existing rollback, (ii) per-dispatch `try/except` in the `bar_processor` loop. No reordering, no parallelism.

---

## 6. Project B — Side-aware Reconciliation (unchanged from v1, separate project)

Per-side verdict rows `(broker, account, strategy_side)`; `strategy_side` additive columns on `live_orders`/`broker_fills`; broker-visible side tag (`tag`/`client_order_id`); side-aware adoption (tag → side; no tag → operator explicit side selection, still fail-closed); per-side LIVE gate + startup reconciliation; fail-closed migration (legacy account-level row blocks both sides until first per-side write). One adjustment from v1: with dynamic selection instead of static ownership, broker-position attribution uses **order/fill-level `strategy_side`** (via `broker_order_id` linkage and tags) as the primary mechanism, with symbol→selection mapping only as a cross-check — ownership is not assumed. Phases B1 (write-path identity, no behavior change) → B2 (per-side verdict/gate/migration) → B3 (side-aware adoption + UI, remove the A6 `SIDE_AWARE_RECON_REQUIRED` blocker, LIVE enablement review).

## 7. PAPER-first and A⊥B (re-affirmed)
Project A is fully implementable and validatable in PAPER: the PAPER path never consults reconciliation (evidence §2). A is independent of B for implementation and PAPER validation; **B is a hard prerequisite for LIVE enablement** — enforced mechanically by A5, not by discipline.

## 8. Risks
Replay determinism under A3 concurrent dispatch (mitigated: deterministic order + new golden scenario + the dedicated A4 certification gate); hidden coupling not caught by the audit (mitigated: §4 is field-complete for StrikeState + runner-global state, and the A4 replay/restart certs gate the project); §4.4 forced-entry edge (documented, fail-safe); Identity-Chain breaks at restart (mitigated: §3.3 rehydration pre-check, fail-closed); UI single-trade display assumptions (A5 exists precisely for this); Project B migration (fail-closed rule). All existing LIVE safety guarantees preserved: nothing in A touches LIVE gates except the additive A6 blocker; B only narrows gate scope.

## 9. Go / No-Go
**GO Project A (A1→A6, PAPER, operator review after every phase; hard gates at A3 and A4) · HOLD Project B until A validated · NO-GO LIVE independent trading before B3.**

*Stop point: Phase 0 v3 deliverable (APPROVED pending final read). No implementation until this revised document is approved.*
