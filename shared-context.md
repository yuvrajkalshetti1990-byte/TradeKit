# Mission Shared Context — Trading Engine Hardening

> Running state document. Updated at every phase gate.
> Mission brief: Phase 1 Parity Diff Engine / Phase 2 Capture & Replay / Phase 3 Production-Readiness Audit.

## Status

| Phase | State | Gate |
|-------|-------|------|
| 0 — PRD & Repo Audit | SIGNED OFF (Yuvi, 2026-06-10) | done |
| 1 — Parity Diff Engine (gap-fill) | CODE COMPLETE + **1B INTERNAL CERTIFICATION PASS** (TV external cert DEFERRED) | 2026-06-10 |
| 2 — Capture & Replay | Design APPROVED (D1–D6). **Stage 2A CODE COMPLETE — awaiting review before production enable.** 2B/2C blocked until 2A captures ≥1 full session. | 2026-06-10 |
| 3 — Prod-Readiness Audit | not started | blocked |

## Decisions made

- 2026-06-10: Phase 0 conducted read-only, inline (no agents), per repo CLAUDE.md routing. BlastContext graph refreshed (234 files: 195 backend, 39 frontend).
- Reuse-first ruling: existing `parity/` suite and `app/replay/` package are the foundation. No rewrites; Phase 1 work = gap-fill only (divergence registry + mismatch classification).
- Phase 0 sign-off (Yuvi): Q1 gap-fill only · Q2 overlays forward-looking, no code · Q3 replay option B AFTER Phase 1, Class C design gate, sandbox DB/fake broker, no StrategyRunner changes in Phase 1 · Q4 tick capture design-approved, implementation deferred to P2 · Q5 Zerodha audit-only (LIVE-6B is a separate active stream — do not mix) · Q6 seed list approved EXCEPT S2 ceDO (stays UNCLASSIFIED until semantics proven).

## Phase 1 deliverables (2026-06-10)

- `pythonbackend/parity/divergence_registry.yaml` — 11 entries (DIV-001…DIV-011). S2 ceDO = DIV-002, UNCLASSIFIED, doc-only per sign-off. Schema supports field/status/tool/time-window/config-condition matching; doc-only entries (`match: null`) never auto-absorb.
- `pythonbackend/parity/parity_classify.py` — post-processor wrapping the UNMODIFIED certified tools (`run_tv_parity_diff`, `run_parity_diff`). Classifies every mismatch BUG/WHITELISTED/UNCLASSIFIED; JSON + human report; exit 0 = clean, 1 = BUG, 2 = UNCLASSIFIED.
- `pythonbackend/tests/test_parity_classifier.py` — 29 tests, all pass. Guard test: signal-path fields (rsi/roc/ema/dmi/adx/chop/vwap/vwma/regime) can never be silently whitelisted by the seed registry.
- Existing parity tools NOT modified. Engine/StrategyRunner/Zerodha/capture NOT touched.

## Phase 1 findings

- Full-day TV run BLOCKED: no TradingView export CSV exists in the repo. Needs Yuvi to provide one (with Pine indicator columns).
- Internal demo run (375-bar golden trending_day, constant volume): 1471 mismatches → 92 WHITELISTED (DIV-001 supertrend), 1379 UNCLASSIFIED. Root cause (all 1379): `parity_diff._run_live_engine` cold-start harness design, NOT engine drift. (a) RSI/DI/ADX/EMA: RMA convergence tail vs SMA-seeded reference, deltas decay to exactly ~1e-6 then stop (last fails bars 153–272); (b) VWAP all 375 bars: harness skips bar 0, cumulative VWAP permanently offset — verified arithmetically: delta(374)=0.662=(22251.10−22002.8)/375; (c) roc bar 14 + vwma bar 35-boundary: single-bar warmup edges. tv_parity_diff is immune (bootstrap_from_series includes bar 0, has --skip).
- PROPOSED, NOT ADDED (needs Yuvi approval): DIV-012 whitelisting internal-tool cold-start warmup artifacts (tools:[internal], possibly bar-range-bound) and/or adding --skip to parity_diff.py (would modify an existing certified tool — explicitly out of Phase 1 scope).
- Pre-existing test failures (3 failed + 64 errors) are ALL in Zerodha/LIVE test files belonging to the in-flight LIVE-6B stream on `local-300` — unrelated to Phase 1 files.

## Key repo facts established in Phase 0

- Parity suite EXISTS: `pythonbackend/parity/{reference_pine.py, parity_diff.py, tv_parity_diff.py, test_restart_parity.py, candle_align.py, ohlc_audit.py, timestamp_audit.py}`. Covers RSI, ROC, EMA, DMI/ADX, CHOP, ATR, VWAP, VWMA(35), Supertrend (value + direction exact), regime, T.MODE, T.TYPE, IND.REG, LEAD, OHLCV. Per-field tolerances documented in-file (`_FIELD_TOL` in tv_parity_diff.py:175, `FIELD_TOLERANCES` in parity_diff.py:86).
- Replay system EXISTS: `pythonbackend/app/replay/` ("Phase 5.2" internal numbering) + `scripts/run_replay.py`, `replay_preflight.py`, `replay_fetch_compare.py`. Hard isolation: no StrategyRunner, no DB writes, audit_logs opened sqlite `mode=ro`, `trade_simulation_trusted=False`. Replays by RE-FETCHING Fyers history, not from captured raw responses.
- NO raw-capture layer exists. Candles persist transformed via `save_candle_snapshot` (db/models.py:497). Tick quotes (`fetch_quotes`, 1 Hz tick loop) are NOT persisted at all.
- NO divergence whitelist / BUG-vs-WHITELISTED classification exists in either parity tool (PASS/WARN/FAIL only).
- NO `divergence_registry.yaml`, no `shared-context.md` prior to this file.
- NO IV/VolSurge overlay code exists anywhere in repo (backend or frontend) — brief constraint #3 references something absent.
- Broker abstraction ALREADY BUILT beyond brief's "audit only": `app/adapters/{fyers_adapter, paper_adapter, zerodha_live_adapter, zerodha_dry_run, live_order_ownership}.py`, `zerodha_model.py`, `data/broker_registry.json`, LIVE-6B manual Zerodha submit path (commit 10b0748, f65ef16). Uncommitted Zerodha/risk-control work is in flight on branch `local-300`.
- Pine baseline `docs/pinescript_row.pine`: 1207 lines, intact, title "Yuvi-N-Short/long (MasterV6)-Final" (matches brief). Header has a stale "text was truncated" comment — file is NOT truncated.
- `ignore_logic` flags exist (`app/strategy/config.py:80,108`). S2 ceDO bug referenced only inside the Pine file; no Python-side documentation of its semantics.
- Golden scenarios exist: `data/golden_scenarios/` (4 datasets, SHA-256 certified per CLAUDE.md).

## Open threads (need Yuvi)

1. Provide a TradingView export CSV (full day, Pine indicator columns) — external TV certification remains DEFERRED until then.
2. DIV-012 / parity_diff `--skip`: REJECTED by Yuvi (Phase 1B sign-off) — do not re-propose.
3. S2 ceDO semantics: still needs Pine+Python evidence before any reclassification (DIV-002).
4. **Phase 2 design gate: decisions D1–D6 in `PHASE2_REPLAY_DESIGN.md`** — capture hook placement in fyers_model (D1), time-virtualization approach + 60× speed cap (D2), one CANDLE_CLOSE_CHECKSUM log line in _process_bar (D3, runner touch), WS capture volume (D4), sandbox via entrypoint DB_PATH override vs frozen-file env support (D5), 10-session capture retention (D6).

## Phase 2 design facts (audited seams, 2026-06-10)

- Adapter ABCs already exist (`app/adapters/interfaces.py`): MarketDataAdapter, HistoricalDataAdapter, SymbolResolverAdapter, ExecutionAdapter.
- Runner WS already routes through `self._market_data_adapter.subscribe()` (strategy_runner.py:1295-1299, lazy import :215); data_engine history through FyersHistoricalDataAdapter (data_engine.py:157); execution through PaperExecutionAdapter (:222).
- Residual direct fyers_model calls needing module-attribute injection: tick-loop `fetch_quotes` (runner:1605) and `fetch_symbol_history` (runner:2823).
- `db/database.py:19` DB_PATH is a module constant read at call time → sandbox override possible from replay entrypoint WITHOUT editing the frozen file.
- Existing replay guard flags reused: app/replay/__init__.py `assert_replay_safe()`.
- Time virtualization is mandatory (~40 wall-clock call sites in runner; session/grid/7s-forced-entry windows are IST-clock-gated).

## Phase 1B — Internal certification (2026-06-10)

- **INTERNAL CERTIFICATION PASS** — external TV certification DEFERRED (no TV export; not claimed).
- All 4 golden scenarios (375 bars each) through `parity_classify` internal mode + real NIFTY config: **0 BUG** everywhere; WHITELISTED 92–144/scenario (all DIV-001 supertrend); UNCLASSIFIED 1379–1479/scenario.
- All 5,760 UNCLASSIFIED mechanically verified as `parity_diff` cold-start harness artifacts, zero residual: RMA convergence tail (last-fail delta ≤10× tol, ≤0.1% of max, all later bars pass) · VWAP bar-0 offset proven per-bar via (hlc3₀−eng)/(n+1), 374/374 bars · bar-0 no-snapshot LIVE_NA ·  ROC bar-14 edge · VWMA bar-34 window edge. `tv_parity_diff` immune to all five.
- Registry/classifier/certified tools UNMODIFIED in 1B. No DIV-012 added — cold-start artifacts explained at report layer, not whitelisted.
- Restart parity: PASS (375-bar round-trip, all RecursiveState fields exact).
- Reports: `pythonbackend/parity/reports/` — `PHASE1B_INTERNAL_CERTIFICATION.md`, `phase1b_internal_certification.json`, 4 per-scenario classified JSONs.
- Phase 2 design gate (Class C) is the next step — no Phase 2 code exists.

## Stage 2A — capture layer (2026-06-10, code complete)

- New: `app/services/raw_capture.py` (flag-gated RAW_CAPTURE=1, default OFF; bounded queue + single writer thread; self-disables on any internal error; global seq across streams; 10-session retention at startup; `wrap_ws_on_message` returns cb unchanged when off) + `tests/test_raw_capture.py` (16 tests).
- Hooks: `fyers_model.py` — quotes (+latency), history (per attempt, captures 429 responses raw), spot; `fyers_adapter.py` — WS on_message wrap at `create_ws_socket` call; `market_data_health_routes.py` — read-only `rawCapture` status in /health.
- D3: `CANDLE_CLOSE_CHECKSUM` log line in `_process_bar` after the candle-authority `candle_snap` build (sha256 over ts+OHLC+ce/pe close per strike, sort_keys; log-only) + `hashlib`/`json` imports. Verified deterministic.
- Validation: 16/16 new tests; full suite 374 passed (baseline 358 + 16), pre-existing 3 fail + 64 errors identical (LIVE-6B files only); restart parity PASS post-edit; all touched modules import clean; enabled-capture smoke wrote correct JSONL then artifacts removed.
- NOT enabled in production. Next: Yuvi review → set RAW_CAPTURE=1 on server → capture ≥1 full session → Stage 2B.

## Completed checkpoints

- [x] Phase 0 repo inventory (parity, replay, capture, adapters, overlays, Pine baseline)
- [x] PRD delivered to Yuvi
- [x] Phase 0 sign-off (2026-06-10, gap-fill scope)
- [x] Phase 1 code: registry + classifier + 29 tests (all pass)
- [x] Phase 1 demo run (internal mode, golden scenario) + root-cause writeup of all UNCLASSIFIED
- [ ] Full-day TV parity run (blocked: no TV export in repo)
- [ ] Phase 1 sign-off
