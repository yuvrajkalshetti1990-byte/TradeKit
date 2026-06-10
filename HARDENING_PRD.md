# PRD — Trading Engine Hardening (Phase 0 Audit Output)

> Mission: Pine parity certification + capture/replay harness + production-readiness audit.
> Status: **PHASE 0 — awaiting Yuvi sign-off. No code written.**
> Date: 2026-06-10 | Branch: `claude/trading-engine-hardening-706c1i`

---

## 1. Problem

Three gaps stand between the current system and provable production confidence:

1. **Parity is measured but not classified.** Diff tools exist and emit PASS/FAIL, but a FAIL caused by a documented intentional divergence (e.g. S2 ceDO, forced-entry bars) is indistinguishable from a real bug. There is no machine-readable divergence whitelist and no zero-UNCLASSIFIED workflow.
2. **Replay is diagnostic, not faithful.** `app/replay/` recomputes indicators in isolation; it does not capture raw broker responses nor feed them through the unmodified production pipeline. A bad trade cannot be replayed bit-for-bit.
3. **Production posture is unaudited as a whole.** Known issues (non-atomic writes, no endpoint auth, serial fetch latency, no correlation IDs) have never been ranked into a single backlog.

## 2. Repo Reality vs Brief — Contradictions Found (Phase 0 requirement)

The brief assumes greenfield builds; the repo is not greenfield. Per constraint #6 (inventory → reuse first), Phases 1–2 are **re-scoped as additive layers**, not rebuilds:

| # | Brief says | Repo reality | Consequence |
|---|-----------|--------------|-------------|
| C1 | Build `reference_pine.py`, `parity_diff.py`, `restart_parity_test.py` | All exist: `parity/reference_pine.py` (688-line pure-Python Pine reference), `parity/parity_diff.py` (12 indicator fields, per-field tolerances), `parity/tv_parity_diff.py` (TV export vs engine incl. REGIME/T.MODE/T.TYPE/LEAD), `parity/test_restart_parity.py` (375-bar state round-trip), plus `candle_align.py`, `ohlc_audit.py`, `timestamp_audit.py`, 4 golden scenarios, `FINAL_PARITY_REPORT.md` | Phase 1 = registry + classifier + signal diff + JSON report **on top of** existing tools. Rewriting would violate Architecture Law #2 (no dual pipelines). |
| C2 | `reference_pine.py` "loads exported Pine values (CSV)" | Existing `reference_pine.py` is the pure-math reference; the CSV-loader role already lives in `tv_parity_diff.py` (alias table at `tv_parity_diff.py:114-154`) | Keep existing names/roles. No renames. |
| C3 | Build a replay harness | `app/replay/` exists (preflight, fetch_compare, replay_runner, signal_parity; hard safety flags at `app/replay/__init__.py:24-26`) — but it is a **read-only diagnostic lab** that recomputes indicators; it does not substitute the Fyers client or drive `strategy_runner` | Phase 2 gaps are: raw capture layer, `REPLAY_DATE` substitution mode, determinism fixes, live-vs-replay certification. The adapter seam needed for substitution **already exists** (`app/adapters/interfaces.py`, 6 contracts). |
| C4 | `restart_parity_test.py` "kills and restarts the engine mid-session" | Existing test is a JSON serialize/restore round-trip of `RecursiveState` (restart at bar 200/375, tol 1e-10) — no process kill. Separate root scripts (`verify_lifecycle.py`, `audit_rehydration.py`) cover DB rehydration | Open question Q6: literal process-kill test, or extend round-trip + rehydration coverage? |
| C5 | Seed whitelist with "Supertrend ATR/hl2", "S2 ceDO", "9:15 ignore", "ignore_logic" | All four are real and documented — but **none of the parity tools know about them**. DIV catalog lives in prose in `.claude/agents/shared-context.md` (DIV-001…DIV-014); `ignore_logic`/forced-entry exists in `entry_engine.py`, `strategy_runner.py`, `config.py` (163 occurrences) and would show as raw signal FAILs in a diff | Exactly the Phase 1 gap. Registry seeds enumerated in §4.1. |
| C6 | — | **Stale docs found**: (a) `parity/ohlc_audit.py:12-24` documents the body-vs-wick straddle H/L "KNOWN BUG" — fixed Session 15; `data_engine.py:265-266` now uses the 4-candidate Pine formula. (b) `shared-context.md` DIV-001 lists the old body-only formula as "Confirmed Correct". (c) `shared-context.md` says `indicator_model.py` is DELETED — it exists and is imported by `app/strategy/indicators.py:14`. (d) `shared-context.md` lists long `ignore_logic` as "not implemented" — CLAUDE.md Session 12 documents the implemented forced-entry path. (e) `reference_pine.py:109-112` EMA-seeding divergence note may be stale post-Session-15 EMA seed fix — needs re-verification in Phase 1 | Q7: approve doc corrections. Ruling assumed: **CLAUDE.md (Session 19, 2026-05-28) supersedes shared-context.md (2026-05-16) where they conflict.** |
| C7 | "IV / VolSurge overlays must NEVER influence regime/entries" | No VolSurge overlay exists. IV is computed only in the display path (`api_routes.py:471-473` → `indicator_model.calc_implied_volatility`); nothing in `app/strategy/` calls it | Invariant currently holds trivially. Each phase gate re-verifies no new coupling (grep + import check). |
| C8 | Repo called "tradingUi-main 2" | Repo is `TradeKit` (CLAUDE.md still titles it tradingUi-main 2) | Cosmetic only. |

## 3. Constraints (inherited, all phases)

- Pine baseline locked; additive changes only; Pine never changes to fit Python.
- Single data path; frontend computes nothing.
- Shadow Validation freeze + §16 frozen boundaries: `entry_engine.py`, `db/models.py`, `db/database.py`, rehydration position block. High-risk files (`strategy_runner.py` etc.) require blast-radius analysis before any edit (BlastContext is broken — `tree_sitter` missing — so manual blast analysis per CLAUDE.md Session 10 note).
- Phase gates: STOP and wait for explicit "proceed". Diffs shown, never silent overwrites.
- Execution guards stand: trades blocked outside session (`strategy_runner.py:2901-2908`); signals always generate.

## 4. Workstream 1 — Parity Diff Engine (P0)

**Exists** (reuse): everything in §2-C1. Tolerances already documented per indicator (`parity_diff.py:80-98`: 1e-6 default, 1e-4 VWAP/ST-value for cumulative-sum rounding, exact for ST direction; `tv_parity_diff.py:172-194`: deliberately loose 0.5/0.1/1.0 for RMA seed-drift vs TV).

**Gaps → scope**:
1. `divergence_registry.yaml` — single registry file; schema: id, description, affected fields, affected bars predicate (e.g. forced-entry window), evidence link, status (CONFIRMED/PENDING-YUVI), signal-path-impact assertion.
2. Classification layer — post-processor consuming existing diff outputs; every mismatch → `BUG` / `WHITELISTED` (registry match) / `UNCLASSIFIED`. Zero-UNCLASSIFIED gate with root-cause writeup per item.
3. Entry/exit **signal** diff — today only regime/T.MODE/T.TYPE are compared; `signal`/`decision` exist in `audit_logs` but are never diffed. Add signal comparison (audit_logs vs Pine-expected, registry-aware for ignore_logic/9:15 bars).
4. JSON report emitter alongside existing CSVs + human summary.

**Registry seed candidates** (each requires Yuvi confirmation — Q2):
(a) DIV-014 S2 ceDO Pine bug (Python intentionally correct); (b) Supertrend ATR source — Pine spot-ATR vs Python straddle-ATR, hl2, display-only (assert no signal-path read); (c) 9:15 ignore checkbox bars; (d) short/long `ignore_logic` forced entries (incl. TIMED_ENTRY_WINDOW_SECONDS=7 semantics); (e) calcMode=Auto static-True resolution; (f) EMA seeding window (verify staleness first); (g) ADX warmup seeding (`reference_pine.py:282-284`); (h) synthetic CE+PE volume vs Pine chart volume (CLAUDE.md §9 OPEN item); (i) DIV-009 ST band ratchet; (j) DIV-010 day_open multi-day; (k) DIV-011 candle-close buffer timing.

**Non-scope**: modifying any indicator math, `reference_pine.py`, or engine files. Pure additive tooling.

**Success criteria**: one full trading day (needs Yuvi's TV export CSV — blocking input) diffed with 0 BUG and 0 UNCLASSIFIED on the signal path; all WHITELISTED entries individually confirmed.

## 5. Workstream 2 — Capture & Replay (P1)

**Exists** (reuse): `candles` table persistence (but `INSERT OR REPLACE`, off-grid-filtered — processed, not raw); `audit_logs` per-bar decisions; `drift_analysis` table; `app/replay/` lab; adapter interfaces; deterministic `incremental_engine` (pure functions, verified).

**Gaps → scope, in brief's mandated order**:
1. **Capture layer**: append-only JSONL per session (`data/capture/YYYY-MM-DD/`), raw responses as received, hooked at the `fyers_model` boundary (history, quotes, WS messages). Zero transformation, zero data-path logic change, negligible overhead (file append off the hot path).
2. **Replay mode**: `REPLAY_DATE=YYYY-MM-DD` substitutes the Fyers client via the existing adapter interfaces; everything downstream of `data_engine.py` unmodified. Pacing flag: real-time vs fast-forward.
3. **Determinism blockers found** (must be resolved or registered): ~25 `datetime.now()` sites in `strategy_runner.py` (e.g. :302, :476, :547), `time.time()` cache expiry in `fyers_model.py:293`, `random.uniform(0.2,0.3)` fetch jitter in `data_engine.py:329`. Fix = injectable clock — **touches a high-risk file under Shadow freeze** → Q5, explicit approval + manual blast analysis required.
4. **Certification**: live-vs-replay table-snapshot diff via Phase 1 classifier; per-candle close checksum logs for direct live/replay log diffing.

**Hard scoping question (Q3)**: SL/TGT/trailing/forced-entry are **tick-authority** (1Hz quote loop). Candle-only capture replays signals but not tick-driven exits. Faithful replay of a full trading day requires WS tick capture too. Recommend: in scope.

**Success criteria**: same-day replay produces identical table-snapshot output to live, certified by diff report; all nondeterminism found is either fixed or documented.

## 6. Workstream 3 — Production-Readiness Audit (P2, report only)

Inventory complete; audit will rank these (plus full sweep) as finding → severity → evidence → fix → effort:

- **Correctness**: trade INSERT and `strike_state` upsert are separate commits — crash between them leaves divergent state (no multi-statement transactions anywhere); timezone handling is consistently `ZoneInfo("Asia/Kolkata")` but session-boundary edge cases need a pass; VWAP day reset verified (DIV-003).
- **Resilience**: `Semaphore(1)` + 0.3s post-request sleep ⇒ 5 strikes × 2 legs ≥ 3.0s + API time per backfill cycle, 429 worst case +2s/symbol; partial-failure behavior; restart-during-open-position (rehydration block exists, frozen).
- **Execution safety**: LIVE is hard-blocked (`book_trade` LIVE guard `strategy_runner.py:3704-3713`; `LiveExecutionAdapter` returns `LIVE_REQUIRES_BROKER_EXECUTION` for all methods). Audit will enumerate all 5 trade-creating paths and attempt guard bypass via every endpoint/config flag.
- **Broker abstraction (Zerodha — audit only)**: interface contracts already defined (`app/adapters/interfaces.py`, 6 adapters); `ZerodhaAdapter` stub exists unconnected; Fyers leakage outside adapters: `build_fyers_symbol()` call sites in runner + data_engine, weekly/monthly symbol format logic (`data_engine.py:85-145`), candle schema, auth flow. Deliverable: contract gap list + Kite effort estimate. **No build.**
- **Observability**: no correlation IDs; entry/exit evidence logs and snapshot JSONs exist; gap analysis against "debug a bad trade in 10 minutes".
- **Security/config**: no auth on any FastAPI endpoint; CORS `allow_methods/headers="*"` with credentials; secrets via `.env`/`fyers-token.json` (no hardcoded keys found); production server exposure review.

**Success criteria**: ranked P0/P1/P2 findings list usable directly as sprint backlog. No fixes without sign-off.

## 7. Plan & Order

| Phase | Work | Gate |
|---|---|---|
| 0 | This PRD + inventory | **← YOU ARE HERE — awaiting sign-off** |
| 1 | Registry YAML (PENDING-YUVI entries) → classifier layer → signal diff → JSON report → full-day cert run (needs TV export) | 0 BUG / 0 UNCLASSIFIED day |
| 2 | Capture layer → replay substitution → determinism fixes (approval-gated) → live-vs-replay cert | Bit-identical same-day replay |
| 3 | Audit report only | Ranked backlog delivered |

## 8. Assumptions (flagging per brief)

1. CLAUDE.md (Session 19) supersedes `shared-context.md` (2026-05-16) on conflicts.
2. Reuse-first: no parity tool rewrites; all Phase 1 work is additive files. Existing tools' CLIs/outputs remain untouched (wrappers consume them).
3. Phase 1 success is **blocked on a TradingView full-day export CSV from Yuvi** — cannot be generated locally.
4. Capture layer may hook `fyers_model.py` / adapters (not frozen) but not `strategy_runner.py`; only the Phase 2 clock-injection touches a high-risk file, and only with explicit approval.
5. "Kill and restart" restart test = state round-trip + DB rehydration extension unless Yuvi wants a literal process-kill harness (Q6).
6. JSONL flat files (not the trading SQLite DB) for raw capture — keeps the trading DB schema frozen and capture append-only by construction.
7. No production-server deployment actions in this mission unless requested.
8. Phase 0 documentation (this PRD, shared-context update) does not count as "code".

## 9. Open Questions — need answers at this gate

- **Q1**: Approve re-scoped Phase 1 (wrap/extend existing parity tools, no rewrite)?
- **Q2**: Confirm/deny each of the 11 whitelist seed candidates in §4.1 (a)–(k).
- **Q3**: WS tick capture in Phase 2 scope? (Without it, replay cannot reproduce tick-authority exits/forced entries.)
- **Q4**: Capture store JSONL-per-session (recommended) vs SQLite table?
- **Q5**: Approve in principle an injectable-clock change to `strategy_runner.py` (high-risk, Shadow freeze) for replay determinism — or should replay tolerate wall-clock divergence in v1?
- **Q6**: Restart test: literal mid-session process kill, or extend existing round-trip + rehydration tests?
- **Q7**: Approve stale-doc corrections listed in C6?
- **Q8**: Confirm overlay-isolation constraint is satisfied by "IV exists only in display routes; re-verify no new coupling at each gate"?
