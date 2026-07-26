# AI Market Intelligence Engine — Execution Plan (Implementation Blueprint)

**Project:** TradeKit
**Baseline:** `docs/AI_MARKET_INTELLIGENCE_ENGINE_DESIGN.md` v1.1 (APPROVED — architecture is frozen; this document does not redesign it)
**Status:** PLANNING ONLY — no code, no PRs, no schema changes, no repository modifications
**Version:** 1.0
**Date:** 2026-07-26

**Purpose:** allow a fresh AI coding session to implement the engine with zero repository re-discovery. Every reused component is named with its exact path (and line anchors where they matter); every new file has a decided location; every PR has acceptance criteria. Read this document plus the design doc, then start at PR-1.

---

## 1. Executive Summary

### 1.1 Implementation strategy

- **Backend-first, dark-launch.** Milestones M0–M2 are pure backend, shipped with the AI master switch **OFF at first deploy** (deployment-safety override of the design doc's ON default — the operator flips it ON after post-deploy verification, §10). The UI lands in M3 against already-proven APIs.
- **Everything is additive.** The entire engine is new files. Exactly **six existing files are modified**, each minimally: `pythonbackend/main.py` (2 insertions), `pythonbackend/requirements.txt` (1 line), `pythonbackend/app/config.py` (1 env var), `trading-ui/app/page.tsx` (tab union + button + render block), `trading-ui/components/TradingSettingsModal.tsx` (1 tab), `.claude/agents/shared-context.md` (docs note). Nothing else existing changes.
- **Frozen/high-risk files are never touched:** `app/strategy/entry_engine.py`, `db/models.py`, `db/database.py` (frozen per `.claude/agents/shared-context.md`); `app/strategy/strategy_runner.py`, `indicator_model.py`, `incremental_engine.py`, `regime_engine.py`, `trade_state.py` (high-risk) are imported read-only, never edited.
- **13 small PRs**, each independently testable and mergeable (§3). Vertical order: schema → settings → skeleton/safety → features → pack builder → scheduler+evaluation → rules → LLM → Phase 1 → read APIs+UI → settings UI → Phase 2 → timeline+scoreboard.
- **Reuse by pattern, not by edit.** Three existing modules are used as *templates* (copied structure, new file): `db/live_models.py` → `db/ai_models.py`; `app/services/automation_settings.py` → `app/services/ai_settings.py`; `app/services/auto_schedule.py` → `app/ai_intel/scheduler.py`. This preserves house style without destabilizing working code.

### 1.2 Assumptions

1. Design doc v1.1 is the approved baseline; any conflict resolves in its favor except the deployment-safety override noted above.
2. An Anthropic API key is available and set as `ANTHROPIC_API_KEY` in `pythonbackend/.env` (never committed).
3. Python backend runs as today: FastAPI + uvicorn, single process, SQLite `pythonbackend/strategy_data.db` (WAL), timezone-aware IST logic already present.
4. NIFTY-only through M4. Multi-index (M5) and learning loop (M6) are out of scope for this plan's PR list (outlined only).
5. Tests run with the existing `pythonbackend/tests/` pytest conventions (see `tests/test_automation_settings.py`, `tests/test_strike_selection_master.py` for style).
6. The Fyers token/session management (`data/fyers-token.json`, `app/models/fyers_model.py`) works as-is; the AI engine piggybacks on it and never manages broker auth.

### 1.3 Top implementation risks (beyond design-doc R1–R13)

| Risk | Mitigation baked into this plan |
|---|---|
| `db/database.py` is FROZEN, but `apply_live_schema` is called from inside it (line 173) — the AI schema **cannot** follow that exact wiring | `apply_ai_schema()` is invoked from `main.py` lifespan immediately after `await init_db()` (line 48), using its own `get_db_connection()`; PR-1 documents this deliberate divergence |
| Strike-math helpers live as private functions in a routes module (`app/routes/auto_strike_routes.py::_nearest_step_half_up` L76, `_ladder_offsets` L93) | Import read-only and wrap in `rules/strike_rules.py`; do **not** refactor/move them (no churn in reviewed code) |
| Pre-open NSE fetch is fragile (cookies) | New fetch lives in `ai_intel/features/preopen_source.py` reusing `market_model.get_nse_cookies` (L19); `market_model.py` itself is not modified; `late_open_mode` fallback per design §4.2 |
| New `anthropic` dependency in a pinned, minimal requirements file | Single pinned line; LLM client isolates the import so ECONOMY/rules-only mode works if the package or key is absent (mirrors the guarded-import style of `app/ai_analysis/mcp_client.py`) |
| Legacy AI surfaces confuse reviewers (`/ai-analysis` page, `ai_analysis_router` at main.py L168, mock chats) | Namespaced separately: package `ai_intel`, routes `/api/v1/ai-intel/*`; legacy untouched until M6 |

### 1.4 Recommended implementation order

PR-1 → PR-2 → PR-3 (M0) → PR-4 → PR-5 → PR-6 (M1) → PR-7 → PR-8 → PR-9 (M2) → PR-10 → PR-11 (M3) → PR-12 → PR-13 (M4). Strictly sequential except: PR-2 ∥ PR-3 (both depend only on PR-1), PR-7 ∥ PR-8 (both depend on PR-6), PR-10 ∥ PR-11 (both depend on PR-9). Do not reorder otherwise — later PRs consume earlier artifacts.

---

## 2. Repository Reuse Analysis

All paths relative to `tradingUi-main 2/`. **Legend:** U = keep unchanged, T = used as template (new file copies its structure), X = minimal extension (edited).

### 2.1 Backend — data & persistence

| Component | Path | Used by | Mode | Why / extension |
|---|---|---|---|---|
| Connection manager | `pythonbackend/db/database.py::get_db_connection` (L415) | all AI DAOs | U (FROZEN) | Only sanctioned way to touch SQLite; AI adds no pragmas, no init changes |
| Live-schema module | `pythonbackend/db/live_models.py` (`apply_live_schema` L270, `is_valid_live_order_transition` L235) | PR-1 | T | The approved precedent for "own schema module + transition validator"; `db/ai_models.py` mirrors it 1:1 in structure |
| Trade DAOs | `pythonbackend/db/models.py` (`load_active_trades` L170, trade loaders) | Stage E trade-linking (PR-13) | U (FROZEN) | Read trades via existing loaders; **no new functions added to this file** — AI DAOs live in `db/ai_models.py` |
| Manual trades | `pythonbackend/db/manual_models.py` (`manual_trades` table, L66) | Stage E trade-linking | U | Read-only SELECTs from AI DAO layer |
| Tables: `candles`, `trades`, `daily_pnl`, `strike_selection_master`, `manual_trades` | created in `db/database.py` / `manual_models.py` | features, evaluator, agreement strip | U | Read-only; see §6 |

### 2.2 Backend — market data & analytics (all read-only imports)

| Component | Path (anchor) | Used by | Mode | Why |
|---|---|---|---|---|
| Option chain fetch | `app/models/fyers_model.py::fetch_fyers_option_chain` (L186, 30 s cache) | `chain_features` | U | Existing cached, rate-limit-safe chain source |
| Candle history | `fyers_model.fetch_symbol_history` (L292, serialized + 429 retry) | `price_features`, evaluator | U | Already serialized; AI calls queue behind runner calls by construction |
| Quotes | `fyers_model.fetch_quotes` (L431) | Phase 1/2 snapshots | U | — |
| NSE chain fallback + cookies | `app/models/market_model.py` (`fetch_nifty_chain` L77, `get_nse_cookies` L19) | `chain_features`, `preopen_source` | U | Cookie plumbing reused; pre-open fetch is a **new** function in the AI package, not added here |
| IV / Greeks | `app/models/indicator_model.py` (`calc_implied_volatility` L735, `calc_delta` L715, `bs_call_price` L725) | `chain_features` | U (high-risk file) | Only pure-function imports |
| Regime classifiers | `app/strategy/regime_engine.py` (`classify_price_regime` L16, `classify_indicator_regime` L45, `classify_trade_type` L82) | `regime_features` | U (high-risk file) | Pure functions over series; exactly what design §2.1 sanctions |
| Session/market-hours | `app/models/market_session.py::compute_session_state` (L90), `app/models/nse_holidays.py`, `app/strategy/constants.py` (L116–119) | AI scheduler | U | Same gating the existing scheduler uses — guarantees holiday parity |
| Strike ladder math | `app/routes/auto_strike_routes.py` (`_nearest_step_half_up` L76, `_ladder_offsets` L93) | `rules/strike_rules.py` | U | Guarantees AI strike roles match Strike Master conventions (ITM2…OTM2 → S1–S5) |
| Strike Master read | `app/services/strike_selection_master.py::get_current` (L56) | `/today` agreement payload | U | Source of truth for "what TradeKit actually selected" |

### 2.3 Backend — services & wiring

| Component | Path (anchor) | Used by | Mode | Why / extension |
|---|---|---|---|---|
| App entry + lifespan | `pythonbackend/main.py` (init_db L48, start_scheduler L99–100, poller L111, routers L165–186) | PR-1, PR-2, PR-6 | **X** | Insert `apply_ai_schema()` after L48; `include_router(ai_intel_router)` after L186; `start_ai_scheduler()` after L111 (last — AI never delays trading startup) |
| Settings service pattern | `app/services/automation_settings.py` (defaults L32–40, JSON at `data/automation_settings.json`) | PR-2 | T | `app/services/ai_settings.py` copies load/validate/save structure; file `data/ai_settings.json` |
| Settings routes pattern | `app/routes/automation_routes.py` (GET `/settings` L24, PUT L29) | PR-2 | T | Same GET/PUT shape under `/api/v1/ai-intel/settings` |
| Scheduler pattern | `app/services/auto_schedule.py` (`_TICK_SECONDS=20` L36, `_fire_prepare` L100, `_fire_select` L195, `_reconstruct_fired` L214) | PR-6 | T | 20 s tick, IST, idempotent-per-date, restart-safe reconstruction — copied structure, AI events |
| API auth | `app/middleware/api_auth.py` (`ApiAuthMiddleware`, mounted main.py L154) | all AI routes | U | New routes are covered automatically once mounted under the app |
| Env config | `app/config.py` (`load_dotenv`, existing key handling) | PR-8 | **X** | Add `ANTHROPIC_API_KEY = os.getenv(...)` — one line, same style as `FYERS_*` |
| Manual strike apply | `POST /api/v1/automation/strike-master/manual` (see `tests/test_strike_selection_master.py` L182 for payload shape) | UI "Use AI strikes" | U | The **only** action pathway, human-triggered, per design §3 |
| Guarded-import style | `app/ai_analysis/mcp_client.py` (degrades to `{"status":"disabled"}`) | `llm/client.py` | reference | Established pattern for optional dependencies |

### 2.4 Frontend

| Component | Path (anchor) | Used by | Mode | Why / extension |
|---|---|---|---|---|
| Trade tab page | `trading-ui/app/page.tsx` (tab union L86, `navTabs` L626–665, tab render L962–1037) | PR-10 | **X** | Add `'ai'` to union, one nav button, one conditional render of `<AiIntelView/>` — total diff ≈ 10 lines |
| Settings modal | `trading-ui/components/TradingSettingsModal.tsx` (tab list `'broker'|'routing'|…`) | PR-11 | **X** | Add `'ai'` tab rendering `<AiSettingsPanel/>` |
| Polling hook | `trading-ui/hooks/usePolling.ts` | all AI components | U | The only shared hook; house standard |
| Backend proxy | `trading-ui/next.config.ts` rewrite `/api/v1/:path*` → `127.0.0.1:8000` | all AI fetches | U | **Zero new Next route handlers needed**; AI UI must use relative `/api/v1/ai-intel/...` (explicitly *not* the hardcoded-localhost mistake of the legacy `/ai-analysis` page) |
| Dirty-guard save pattern | `app/page.tsx` L168–233 (`accountTopCfg` + `dirtyAccountRef`) | `AiSettingsPanel` | reference | Poll-hydrated config with SAVE/RESET, never overwrites unsaved edits |
| Design tokens & table CSS | `app/globals.css` (`--tk-*`, `--bull/--bear/--amber/--accent`, `.tk-table-wrap/.tk-th/.tk-td`, `.btn-save/.btn-reset`, `.seg-dark`) | all AI components | U | Visual parity; no component library exists — hand-rolled controls |
| Charting lib | `lightweight-charts` (already in `package.json`, used by `components/TradingChart.tsx`) | `AiConfidenceChart` | U | Confidence-vs-price chart without a new dependency |
| Mode/status pill styling | `components/layout/Navbar.tsx` (pill L88–102) | ADVISORY pill | reference | Match look of PAPER/LIVE pill |

**Explicitly NOT reused:** `components/TradingPanel.tsx` (dead code), `app/settings.tsx` (orphan), the sidebar mock AI chat + `AITradingChat.tsx` (mock), `app/ai-analysis/*` and `app/api/market/*` route handlers (legacy patterns AI must not copy). `app/ai_analysis/` backend package stays untouched (M6 decides its fate).

---

## 3. PR Breakdown

All PRs: base branch `main`; each carries its own tests; none may touch frozen/high-risk files (CI-checked from PR-3 onward). "AC" = acceptance criteria; "RF" = expected review focus.

### PR-1 (M0) — AI schema + lifecycle validator + DAOs
- **Goal:** all 8 `ai_*` tables, the prediction state machine, and typed DAO functions exist and are idempotently applied.
- **Scope:** design §6.2 tables verbatim; `is_valid_ai_prediction_transition` per design §6.5; DAOs: pack save/load, prediction insert/transition/supersede (recomputing `is_latest` in-txn), outcome insert, trade-link insert, timeline append, run-log write, iv-history append.
- **New files:** `pythonbackend/db/ai_models.py`; `pythonbackend/tests/test_ai_models.py`.
- **Modified:** `pythonbackend/main.py` (insert `from db.ai_models import apply_ai_schema` + `await apply_ai_schema()` in lifespan directly after `await init_db()` L48).
- **Dependencies:** none.
- **Risks:** schema drift vs design doc → test asserts exact table/column list against design §6.2.
- **AC:** double-apply on a *copy* of `strategy_data.db` is a no-op; validator rejects every illegal transition in a parameterized test (full matrix); `db/database.py` and `db/models.py` diffs are empty; app boots with tables present.
- **RF:** transition matrix correctness; `is_latest` transactional integrity; zero writes to existing tables.

### PR-2 (M0) — AI settings service + settings API
- **Goal:** persisted, validated AI configuration with GET/PUT API.
- **Scope:** defaults per design §8.1-B (with `master_enabled: false` initial-deploy override, §10); validation (enums, ranges); file `data/ai_settings.json` auto-created.
- **New files:** `app/services/ai_settings.py`; `app/routes/ai_intel_routes.py` (router `prefix="/api/v1/ai-intel"`, initially settings-only); `tests/test_ai_settings.py`.
- **Modified:** `main.py` (`include_router(ai_intel_router)` after L186).
- **Dependencies:** PR-1 (repo convention only; no hard import).
- **Risks:** settings key sprawl → keys locked to design §8.1-B table.
- **AC:** GET returns defaults on first run; PUT round-trips and rejects invalid values (mirror `tests/test_automation_settings.py` structure); endpoints require `X-API-Key` like every other route.
- **RF:** default values vs design table; validation completeness.

### PR-3 (M0) — Package skeleton, safety module, import-boundary guard
- **Goal:** the isolation contract becomes mechanically enforced before any logic exists.
- **Scope:** package layout per design §2.1; `safety.py` (kill-switch check reading ai_settings, circuit-breaker counter, `assert_advisory_boundary()`); AST-based boundary test forbidding imports from `app/services/execution_service`, `app/services/live_*`, `app/adapters/*`, and any `POST`-capable strategy/runner mutation module inside `app/ai_intel/`.
- **New files:** `app/ai_intel/__init__.py`, `app/ai_intel/safety.py`, `app/ai_intel/features/__init__.py`, `app/ai_intel/rules/__init__.py`, `app/ai_intel/llm/__init__.py`, `app/ai_intel/llm/prompts/.gitkeep`; `tests/test_ai_import_boundary.py`.
- **Modified:** none.
- **Dependencies:** PR-1.
- **Risks:** boundary list too narrow → test scans recursively and asserts against an allowlist (only `db/ai_models`, market-data models, pure `app/strategy` functions, stdlib/3p).
- **AC:** planting a forbidden import in a scratch file under `ai_intel/` fails the test; removing it passes.
- **RF:** completeness of the forbidden/allowed lists.

### PR-4 (M1) — Feature layer + ATM window (static default, shadow EM)
- **Goal:** every deterministic number the packs need, plus both window rules.
- **Scope:** `chain_features` (per-strike OI/ΔOI, PCR OI+volume, full-chain Max Pain scalar, ATM IV via `calc_implied_volatility`, delta); `price_features` (prev OHLC, gap history 20d, prev VWAP, POC/VAH/VAL from stored 3-min `candles`, ATR context); `regime_features` (wrap `regime_engine` classifiers); `window.py` (STATIC ±10/±15-VIX-percentile + expiry expansion; shadow EM per design §4.5 with coverage-metric computation).
- **New files:** `app/ai_intel/features/chain_features.py`, `price_features.py`, `regime_features.py`, `app/ai_intel/window.py`; `tests/test_ai_features.py`, `tests/test_ai_window.py`; `tests/fixtures/ai/` (synthetic chain + candle JSON fixtures).
- **Modified:** none.
- **Dependencies:** PR-3.
- **Risks:** Max Pain/PCR math errors → hand-computed fixture expectations; VIX percentile source unavailable → feature returns tagged `None`, pack marks proxy status.
- **AC:** all features reproduce hand-computed values on fixtures; window unit tests cover normal/high-VIX/expiry/missing-straddle paths; no network in tests (fixtures only).
- **RF:** numerical correctness; Pine-parity respect (no reimplementation of runner indicators — only reuse or new *non-overlapping* math).

### PR-5 (M1) — Context Pack builder + IV history
- **Goal:** Phase 0's artifact: versioned, checksummed pack ≤ ~15 KB per index.
- **Scope:** orchestrate features → pack JSON (schema `pack@1`); self-performance + TradeKit-performance sections (empty-safe before Stage E history exists); `ai_iv_history` daily append; revision bump on re-run; both windows + coverage metrics logged.
- **New files:** `app/ai_intel/context_builder.py`; `tests/test_context_builder.py`.
- **Modified:** none.
- **Dependencies:** PR-4.
- **Risks:** pack size creep → test asserts serialized size budget; missing chain at build time → `status=PARTIAL` pack, never a crash.
- **AC:** pack builds from fixtures < 60 s budget (measured with mocked I/O), deterministic checksum, idempotent same-day rebuild bumps `revision` only.
- **RF:** pack schema completeness vs design §4.1 list; failure-path statuses.

### PR-6 (M1) — AI scheduler (post-close job) + Stage E core evaluator
- **Goal:** the daily loop exists: evaluate yesterday, prepare tomorrow.
- **Scope:** `scheduler.py` per §9 (tick loop, IST, holiday-aware via `compute_session_state`, `_reconstruct_fired`-style recovery from `ai_run_log`, 15:45 job + conditional 17:30 refinement); `evaluator.py` (score predictions vs `candles`: open/day direction, magnitudes, MFE/MAE, Brier; write outcomes; transition rows → EVALUATED; **no trade-links yet**).
- **New files:** `app/ai_intel/scheduler.py`, `app/ai_intel/evaluator.py`; `tests/test_ai_scheduler.py` (frozen-clock), `tests/test_ai_evaluator.py` (synthetic days).
- **Modified:** `main.py` (start AI scheduler in lifespan **after** live poller L111; guarded so failure logs but never blocks startup).
- **Dependencies:** PR-5 (+ PR-1 evaluator DAOs).
- **Risks:** double-fire after restart → reconstruction test; runner interference → job runs off-hours by definition.
- **AC:** frozen-clock tests fire each event exactly once per date incl. restart mid-day; kill switch (PR-2 settings) suppresses jobs within one tick; evaluator reproduces hand-scored outcomes on 5 synthetic days (design M1 criterion); `auto_schedule.py` diff empty.
- **RF:** idempotency/restart logic; lifespan ordering; evaluator scoring math.

### PR-7 (M2) — Decision Rules Engine
- **Goal:** the deterministic decision-maker per design §2.2 — a complete recommendation with no LLM.
- **Scope:** `direction_rules` (weighted feature score → UP/DOWN/FLAT/NO_TRADE + raw probability); `strategy_matrix` (regime × direction × IV-state → posture aligned to `StrategyConfig` semantics); `strike_rules` (top-3 candidates via ladder roles, wrapping `_nearest_step_half_up`/`_ladder_offsets`); entry window + invalidation levels; params in versioned `data/ai_rule_params.json` (`rules@1`).
- **New files:** `app/ai_intel/rules/direction_rules.py`, `strategy_matrix.py`, `strike_rules.py`; `data/ai_rule_params.json`; `tests/test_ai_rules.py` (table-driven scenario matrix).
- **Modified:** none.
- **Dependencies:** PR-6.
- **Risks:** design-doc R13 (miscalibration) → params versioned + changelog header inside the JSON; every prediction stamps the params version.
- **AC:** rules-only output validates against the full prediction contract (design §4.2 table); deterministic across runs; scenario matrix covers each strategy-matrix cell at least once.
- **RF:** economic sanity of the matrices; NO_TRADE conservatism; parameter versioning.

### PR-8 (M2) — LLM review layer
- **Goal:** bounded-authority Claude client per design §2.2/§12.
- **Scope:** `client.py` (guarded `anthropic` import; temp 0; 20 s timeout; one trimmed retry; token/latency capture); `schemas.py` (Pydantic response contract incl. `evidence`; bounded-edit validator: may lower confidence ≤ 1 band / veto to NO_TRADE / re-rank given candidates — anything else → reject → rules-only publish); `prompts/p1_v1.md`, `prompts/p0_v1.md` (versioned files with changelog headers); template-text fallback generator; evidence claims cross-checked against pack values.
- **New files:** `app/ai_intel/llm/client.py`, `llm/schemas.py`, `llm/prompts/p0_v1.md`, `llm/prompts/p1_v1.md`; `tests/test_ai_llm_contract.py` (mocked API: valid / out-of-bounds / timeout / garbage-JSON cases).
- **Modified:** `requirements.txt` (add pinned `anthropic`); `app/config.py` (add `ANTHROPIC_API_KEY`).
- **Dependencies:** PR-7.
- **Risks:** SDK absence in prod → guarded import degrades to rules-only mode (mirrors `mcp_client.py` pattern); cost drift → per-call token log to `ai_run_log`.
- **AC:** all mocked failure modes end in a publishable rules-only prediction flagged `degraded`; out-of-bounds edit (e.g., direction flip) is rejected and logged `llm_disagreement=1` without publishing the edit; no test performs a real API call.
- **RF:** the bounded-edit validator (this is the safety-critical review); prompt wording vs design §12.2 doctrine.

### PR-9 (M2) — Phase 1 pre-open pipeline
- **Goal:** the 09:08:15 → 09:11:00 slice end-to-end.
- **Scope:** `phases.py::run_phase1` (pack read → pre-open snapshot → rules → LLM review → merge → calibrate(passthrough+UNCALIBRATED tag until PR-13) → persist READY); `preopen_source.py` (NSE pre-open fetch reusing `get_nse_cookies`; Fyers quote fallback; `late_open_mode` re-arm at 09:15:30); scheduler additions: 09:05 cookie pre-warm, 09:08:15 job, 09:11 watchdog; `POST /run/phase1` manual re-run (rate-limited 1/min) + `GET /status` in `ai_intel_routes.py`.
- **New files:** `app/ai_intel/phases.py`, `app/ai_intel/features/preopen_source.py`; `tests/test_ai_phase1.py`.
- **Modified:** `app/ai_intel/scheduler.py`, `app/routes/ai_intel_routes.py` (both AI-owned).
- **Dependencies:** PR-8.
- **Risks:** deadline breach → watchdog test with artificial 25 s LLM delay must yield degraded READY by 09:11 (simulated clock); NSE fetch failure → fallback-chain test.
- **AC:** design M2 criteria — 10-session dry-run script (mocked data) produces a READY prediction by 09:11 every session incl. one forced-failure session; rules-only mode (LLM disabled in settings) yields a complete recommendation; **zero imports from execution modules** (boundary test still green); existing `_fire_select` untouched.
- **RF:** timing/deadline handling; fallback chain; run-log completeness.

### PR-10 (M3) — Read APIs + Trade-tab AI view
- **Goal:** the operator can see today's intelligence and history.
- **Scope:** backend — `GET /today`, `GET /predictions` (paged history + outcomes join); `/today` embeds Strike-Master agreement payload via `strike_selection_master.get_current` (L56). Frontend — `'ai'` tab in `page.tsx`; container `AiIntelView` owning all AI-view state (usePolling 5 s `/today` during session, 60 s off-session); `AiTodayCard` (direction/confidence + UNCALIBRATED badge, entry window, risk, expandable reasoning + evidence chips, ADVISORY pill), `AiAgreementStrip` (per-slot ✓/✗ + guarded "Use AI strikes" → confirm dialog → existing `POST /api/v1/automation/strike-master/manual`), `AiHistoryTable` (lifecycle chips per §6.5), `AiRunStatus` (last runs, degraded banner, manual re-run buttons).
- **New files:** `trading-ui/components/ai-intel/AiIntelView.tsx`, `AiTodayCard.tsx`, `AiAgreementStrip.tsx`, `AiHistoryTable.tsx`, `AiRunStatus.tsx`.
- **Modified:** `app/routes/ai_intel_routes.py` (AI-owned); `trading-ui/app/page.tsx` (≈10-line diff).
- **Dependencies:** PR-9.
- **Risks:** page.tsx is 1,340 lines and hand-edited often → keep the diff to union + button + render block only; all logic lives in `AiIntelView`.
- **AC:** view renders every lifecycle/degraded state from seeded DB rows; relative-path fetches only (rewrite proxy); "Use AI strikes" posts the exact payload shape from `tests/test_strike_selection_master.py` L182 and is PAPER-agnostic (it's the human MANUAL path).
- **RF:** page.tsx diff minimality; no hardcoded URLs; agreement-strip correctness.

### PR-11 (M3) — Settings UI
- **Goal:** design §8.1-B panel in the existing settings modal.
- **Scope:** `'ai'` tab in `TradingSettingsModal.tsx`; `AiSettingsPanel` with dirtyRef + SAVE/RESET pattern (reference page.tsx L168–233), hand-rolled `● ON/○ OFF` toggles + `.seg-dark` segments to match house style; kill switch prominent.
- **New files:** `trading-ui/components/ai-intel/AiSettingsPanel.tsx`.
- **Modified:** `trading-ui/components/TradingSettingsModal.tsx` (one tab entry + render).
- **Dependencies:** PR-2 (API), PR-10 (component dir conventions).
- **AC:** round-trip against PUT with validation errors surfaced inline; polling never clobbers dirty edits; disabling master switch visibly halts scheduled runs (status reflects within one tick).
- **RF:** dirty-guard correctness; settings keys match design §8.1-B exactly.

### PR-12 (M4) — Phase 2 + event triggers + supersession
- **Goal:** early-session intelligence with self-correction.
- **Scope:** `phases.py::run_phase2` (baseline 09:18:15 default / 09:21 configurable; rules re-decision with live evidence; LLM verdict CONFIRMED/REVISED/WITHDRAWN; supersession transitions incl. Phase-1 row per §6.5); `event_triggers.py` (VWAP cross, ±0.35% range break, regime flip, ΔOI shock; debounce ≥10 min, ≤3/day, armed baseline→11:00); 09:15 ΔOI baseline snapshot capture.
- **New files:** `app/ai_intel/event_triggers.py`; `tests/test_ai_phase2.py`, `tests/test_ai_event_triggers.py` (replayed stored candle sequences).
- **Modified:** `app/ai_intel/phases.py`, `scheduler.py`, `ai_intel_routes.py` (`POST /run/phase2`) — all AI-owned.
- **Dependencies:** PR-9.
- **AC:** design M4 trigger criterion — each trigger fires (and debounces) correctly on replayed historical sequences; supersession leaves exactly one `is_latest` per phase; verdict REVISED/WITHDRAWN transitions the Phase-1 row with `reason=PHASE2_VERDICT`.
- **RF:** trigger thresholds/debounce; transactional supersession.

### PR-13 (M4) — Timeline, calibration, scoreboard, trade links, reports
- **Goal:** the credibility loop closes (design M4 exit).
- **Scope:** `timeline.py` (15-min deterministic re-scores 09:18–15:15 → `ai_session_timeline`; event/verdict marks); `calibration.py` (5-bin reliability n≥30, isotonic n≥60, Brier; UNCALIBRATED tagging); evaluator extension: trade-link classification (FOLLOWED/DIVERGED/UNRELATED per design §4.0 rules) + lead/lag stats + window adoption-gate report; APIs `GET /timeline`, `GET /scoreboard`; UI `AiConfidenceChart` (lightweight-charts, confidence vs price with markers), `AiScoreboard` (hit rates, Brier, calibration bar, rules-only vs published, followed/diverged P&L, 09:18-vs-09:21 segmentation); docs note in `.claude/agents/shared-context.md` (new advisory subsystem, boundary rule, run times).
- **New files:** `app/ai_intel/timeline.py`, `app/ai_intel/calibration.py`; `trading-ui/components/ai-intel/AiConfidenceChart.tsx`, `AiScoreboard.tsx`; `tests/test_ai_calibration.py`, `tests/test_ai_trade_links.py`.
- **Modified:** `evaluator.py`, `scheduler.py`, `ai_intel_routes.py` (AI-owned); `AiIntelView.tsx`; `.claude/agents/shared-context.md`.
- **Dependencies:** PR-12.
- **AC:** design M4 criteria — calibration activates at n≥30 with badge transitions; followed/diverged P&L matches a hand audit on 10 seeded sessions; timeline rows are advisory-only (no code path from timeline to any run); adoption-gate report renders from shadow-window metrics.
- **RF:** trade-link classification rules; calibration math; chart data mapping.

### PR-14+ (M5/M6 — outlined only, not scheduled)
M5: multi-index enablement (settings array, per-index params incl. BANKNIFTY step 100, BSE symbols/holidays via `exchange_holidays.py`), breadth/advance-decline features, optional GIFT-Nifty source. M6: stratified few-shot injection, golden-set prompt regression harness, optional ML hybrid, reconcile/retire legacy `/ai-analysis` + mock chats. Each will get its own PR breakdown after M4 review — deliberately not blueprinted now (design §13 gates them on accumulated data).

---

## 4. Milestone Breakdown

| | M0 Foundations | M1 Phase 0 + Stage E | M2 Phase 1 | M3 UI v1 | M4 Phase 2 + Evaluation |
|---|---|---|---|---|---|
| **PRs** | 1, 2, 3 | 4, 5, 6 | 7, 8, 9 | 10, 11 | 12, 13 |
| **Scope** | Schema, lifecycle, settings, skeleton, boundary | Features, window (static+shadow), pack, post-close job, core evaluator | Rules engine, LLM review, pre-open pipeline | Read APIs, Trade-tab AI view, settings panel | Early-session phase, triggers, timeline, calibration, scoreboard, trade links |
| **Prerequisites** | none | M0 | M1; `ANTHROPIC_API_KEY` in `.env` | M2 | M3 |
| **Deliverables** | 8 tables + validator; settings API; enforced boundary | Daily pack per index; IV history accumulating; outcomes scored | READY prediction by 09:11 daily; rules-only mode; manual re-run | Operator-visible intelligence + config | Full loop: predict → refine → track → score → display |
| **Dependencies (ext.)** | none | Fyers chain/candles; NSE fallback | Anthropic API; NSE pre-open | none | none |
| **Risks** | schema drift; boundary gaps | data-source fragility; math errors | deadline; LLM contract | page.tsx churn | trigger tuning; calibration math |
| **Exit criteria** | PR-1..3 ACs green; app boots unchanged with AI OFF | PR-4..6 ACs; pack < 60 s; runner metrics unchanged (compare `ai_run_log` days vs prior baseline) | PR-7..9 ACs; 10-session mocked dry-run clean; `_fire_select` log-verified unaffected | PR-10..11 ACs; operator can run a full manual cycle from UI | PR-12..13 ACs; scoreboard live; supersession + timeline audited on seeded data |

M5/M6 exit criteria live in design §13 and get blueprinted post-M4.

---

## 5. File-Level Implementation Plan

**New backend files** (all under `pythonbackend/`; location rationale: `db/` = schema-module precedent; `app/ai_intel/` = design §2.1 layout; `app/routes/` + `app/services/` = where every router/service in the codebase lives; `data/` = where every JSON config lives; `tests/` = existing pytest home):

| File | Purpose | PR | Complexity |
|---|---|---|---|
| `db/ai_models.py` | `apply_ai_schema()`, transition validator, all AI DAOs | 1 | M |
| `app/services/ai_settings.py` | Load/validate/persist `data/ai_settings.json` | 2 | S |
| `app/routes/ai_intel_routes.py` | All `/api/v1/ai-intel/*` endpoints (grows PR-2→13) | 2+ | M |
| `app/ai_intel/__init__.py` + subpackage inits | Package skeleton | 3 | S |
| `app/ai_intel/safety.py` | Kill switch, circuit breaker, boundary assertion | 3 | S |
| `app/ai_intel/features/chain_features.py` | OI/ΔOI/PCR/MaxPain/IV/Greeks | 4 | M |
| `app/ai_intel/features/price_features.py` | Gaps, VWAP, volume profile, ATR | 4 | M |
| `app/ai_intel/features/regime_features.py` | Wrap `regime_engine` classifiers | 4 | S |
| `app/ai_intel/window.py` | Static window + shadow EM + coverage metrics | 4 | S |
| `app/ai_intel/context_builder.py` | Assemble/checksum/persist Context Pack | 5 | M |
| `app/ai_intel/scheduler.py` | AI job loop (post-close → pre-open → phase 2 → re-scores) | 6+ | M |
| `app/ai_intel/evaluator.py` | Stage E scoring; PR-13 adds trade links + lead/lag | 6, 13 | M→L |
| `app/ai_intel/rules/direction_rules.py` | Weighted direction score | 7 | M |
| `app/ai_intel/rules/strategy_matrix.py` | Posture matrix | 7 | S |
| `app/ai_intel/rules/strike_rules.py` | Candidates via existing ladder math | 7 | S |
| `data/ai_rule_params.json` | Versioned rule parameters (`rules@1`) | 7 | S |
| `app/ai_intel/llm/client.py` | Guarded Claude client (timeout/retry/tokens) | 8 | M |
| `app/ai_intel/llm/schemas.py` | Response contract + bounded-edit validator | 8 | M |
| `app/ai_intel/llm/prompts/p0_v1.md`, `p1_v1.md` (+`p2_v1.md` in PR-12) | Versioned prompts | 8, 12 | S |
| `app/ai_intel/phases.py` | Phase 1 (PR-9) + Phase 2 (PR-12) orchestration | 9, 12 | L |
| `app/ai_intel/features/preopen_source.py` | NSE pre-open fetch + fallbacks | 9 | S |
| `app/ai_intel/event_triggers.py` | Debounced trigger detection | 12 | M |
| `app/ai_intel/timeline.py` | 15-min re-scores + timeline writes | 13 | S |
| `app/ai_intel/calibration.py` | Binned/isotonic calibration + Brier | 13 | M |
| `tests/test_ai_*.py` (10 files), `tests/fixtures/ai/` | Per-PR test suites + fixtures | 1–13 | M total |

**New frontend files** (under `trading-ui/components/ai-intel/` — new dir mirroring the existing `components/ai-analysis/` convention for feature grouping):

| File | Purpose | PR | Complexity |
|---|---|---|---|
| `AiIntelView.tsx` | Container; owns polling + all AI-view state | 10 | M |
| `AiTodayCard.tsx` | Latest per-phase recommendation card | 10 | M |
| `AiAgreementStrip.tsx` | AI vs Strike Master + guarded apply action | 10 | S |
| `AiHistoryTable.tsx` | History with lifecycle chips (`.tk-table-*`) | 10 | M |
| `AiRunStatus.tsx` | Run/status line + manual re-runs | 10 | S |
| `AiSettingsPanel.tsx` | Settings tab body (dirtyRef pattern) | 11 | M |
| `AiConfidenceChart.tsx` | lightweight-charts confidence vs price | 13 | M |
| `AiScoreboard.tsx` | Accuracy/calibration/P&L panels | 13 | M |

**Modified files (exhaustive list — nothing else):**

| File | Change | PR | Complexity |
|---|---|---|---|
| `pythonbackend/main.py` | +`apply_ai_schema()` after L48; +`include_router` after L186; +`start_ai_scheduler()` after L111 (guarded) | 1, 2, 6 | S |
| `pythonbackend/requirements.txt` | +1 pinned `anthropic` line | 8 | S |
| `pythonbackend/app/config.py` | +`ANTHROPIC_API_KEY` env read | 8 | S |
| `trading-ui/app/page.tsx` | `'ai'` in union (L86), nav button (L626–665 block), render block (after L1037 pattern) | 10 | S |
| `trading-ui/components/TradingSettingsModal.tsx` | +`'ai'` tab | 11 | S |
| `.claude/agents/shared-context.md` | Document the advisory subsystem + boundary | 13 | S |

---

## 6. Database Plan

**Engine:** existing SQLite `pythonbackend/strategy_data.db`, WAL — unchanged. **No ORM, no migration framework** (none exists); schema application is idempotent `CREATE TABLE IF NOT EXISTS` in `db/ai_models.py::apply_ai_schema()`, invoked from `main.py` lifespan after `init_db()` — deliberately *not* from `db/database.py` L173 like `apply_live_schema`, because `db/database.py` is FROZEN. This is the one sanctioned divergence from the live-schema precedent and must be commented in code.

**New tables (8) — definitions verbatim from design §6.2:** `ai_context_packs`, `ai_iv_history`, `ai_predictions`, `ai_prediction_outcomes`, `ai_trade_links`, `ai_prediction_transitions`, `ai_session_timeline`, `ai_run_log`.

**New indexes:** `idx_ai_packs_date_index` on `ai_context_packs(trading_date, index_name)`; `idx_ai_pred_date_index` on `ai_predictions(trading_date, index_name)`; partial `idx_ai_pred_latest` on `ai_predictions(index_name, phase) WHERE is_latest = 1` (hot `/today` read); `idx_ai_timeline_date` on `ai_session_timeline(trading_date, index_name)`; `idx_ai_runlog_date` on `ai_run_log(run_date, job)`.

**Existing tables reused (read-only SELECTs from AI DAOs):** `candles` (evaluation + volume profile + VWAP), `trades` + `manual_trades` (trade linking), `daily_pnl` (TradeKit-performance pack section), `strike_selection_master` (agreement payload). Why: these are the systems of record; duplicating them would violate the reuse mandate and risk divergence.

**Intentionally untouched:** every other existing table; **zero `ALTER TABLE` on any existing table** (design guarantee "no existing table gains a column"); the stray DB files (`trading.db`, `trading_strategy.db`, `db/strategy_data.db`, `data/trading.db`) are ignored — the active path is `PB/strategy_data.db` per `db/database.py` L19. `market_data` KV is not used (typed tables beat KV for queryable history).

---

## 7. API Plan

All new endpoints live in `app/routes/ai_intel_routes.py`, router `prefix="/api/v1/ai-intel"`, registered in `main.py` after L186. **Security:** automatically behind `ApiAuthMiddleware` (`X-API-Key`, fail-closed — `app/middleware/api_auth.py`); CORS unchanged (`app/config.py` `CORS_ORIGINS`); no endpoint has execution side effects; the manual-run POST is rate-limited (1/min/phase, in-module timestamp) and kill-switch-gated.

| Endpoint | Method | Request | Response (shape) | New/Reused | PR |
|---|---|---|---|---|---|
| `/api/v1/ai-intel/settings` | GET | — | full settings object (design §8.1-B keys) | New | 2 |
| `/api/v1/ai-intel/settings` | PUT | partial/full settings JSON | validated saved object or 422 detail | New | 2 |
| `/api/v1/ai-intel/status` | GET | — | engine on/off, circuit-breaker state, last N `ai_run_log` rows, prompt/rules/model versions | New | 9 |
| `/api/v1/ai-intel/today` | GET | `?index=NIFTY` | latest READY per phase (full contract incl. reasoning/evidence/degraded), agreement payload (AI strikes vs `strike_selection_master.get_current`), pack meta | New | 10 |
| `/api/v1/ai-intel/predictions` | GET | `?index=&from=&to=&phase=&page=&page_size=` | paged predictions joined with outcomes + lifecycle status | New | 10 |
| `/api/v1/ai-intel/run/{phase}` | POST | path `phase∈{phase0,phase1,phase2}`, body `{index}` | run accepted/rejected + run_log id | New | 9, 12 |
| `/api/v1/ai-intel/timeline` | GET | `?date=&index=` | ordered timeline rows for the chart | New | 13 |
| `/api/v1/ai-intel/scoreboard` | GET | `?index=&window=7\|30\|90` | hit rates, Brier, calibration bins, rules-vs-published, followed/diverged P&L, adoption-gate report | New | 13 |
| `/api/v1/automation/strike-master/manual` | POST | existing payload (see `tests/test_strike_selection_master.py` L182) | existing | **Reused unchanged** (UI-only caller) | 10 |
| `/api/v1/live/execution-mode` | GET | existing | existing | Reused unchanged (Navbar already polls; AI view reads nothing new) | — |

Frontend transport: relative paths through the existing `next.config.ts` rewrite `/api/v1/:path*` → `http://127.0.0.1:8000`. **No new Next.js route handlers. No hardcoded `localhost:8000`** (the legacy `/ai-analysis` page's mistake — explicitly not repeated).

---

## 8. UI Plan

**Reused:** `usePolling` hook; `MainLayout`/`Navbar` (untouched — the AI view is an in-page tab, not a route); globals.css tokens + `.tk-table-wrap/.tk-th/.tk-td` + `.btn-save/.btn-reset` + `.seg-dark`; `lightweight-charts`; the Navbar pill styling as the ADVISORY-pill reference; the dirtyRef save pattern.

**New components & hierarchy (state ownership in brackets):**

```
app/page.tsx  [adds only: activeTab 'ai'; no AI state here]
└── components/ai-intel/AiIntelView.tsx   [owns: todaySnapshot, historyPage, scoreboard,
    │                                      timeline, runStatus; all polling lives here]
    ├── AiTodayCard.tsx        (per phase; props-only)
    ├── AiAgreementStrip.tsx   (props + one POST action w/ confirm dialog)
    ├── AiConfidenceChart.tsx  (props-only; lightweight-charts)      [PR-13]
    ├── AiScoreboard.tsx       (props-only)                          [PR-13]
    ├── AiHistoryTable.tsx     (props + page-change callback)
    └── AiRunStatus.tsx        (props + re-run POST callbacks)

components/TradingSettingsModal.tsx  [adds 'ai' tab]
└── components/ai-intel/AiSettingsPanel.tsx  [owns: settings draft + dirtyRef;
                                              GET on open, PUT on SAVE]
```

**API integration & polling** (house style: per-component `fetch` + `usePolling`, no state library, no websockets):

| Data | Endpoint | Cadence |
|---|---|---|
| Today snapshot + agreement + run status | `/today`, `/status` | 5 s during 09:00–15:30 IST, 60 s otherwise (session check client-side by clock, matching existing patterns) |
| Scoreboard | `/scoreboard` | 30 s while tab visible (matches `ValidationDashboard` cadence) |
| Timeline | `/timeline` | 60 s while tab visible |
| History | `/predictions` | on tab open + pagination, no polling |
| Settings | `/settings` | on modal open; PUT on SAVE; dirtyRef guards |

State rules: `page.tsx` gains **zero** AI state (its 1,340 lines are churn-prone); everything is inside `AiIntelView`. All statuses (degraded, UNCALIBRATED, lifecycle chips, circuit-breaker banner) render from server fields — the client computes nothing the backend already knows (matches the "backend-authoritative" mode-pill rule in `Navbar.tsx`).

---

## 9. Scheduler Plan

**Reused:** the *pattern* of `app/services/auto_schedule.py` — 20 s asyncio tick, IST wall-clock minute checks, per-trading-date idempotency, holiday gating via `compute_session_state` (`app/models/market_session.py` L90), restart-safe fired-state reconstruction (its `_reconstruct_fired`, L214, reimplemented against `ai_run_log`). **`auto_schedule.py` itself is never edited** (design §7.1 — it starts the trading engine; coupling is forbidden).

**New scheduler responsibilities** (`app/ai_intel/scheduler.py`, single asyncio task):

| IST time / condition | Job |
|---|---|
| 15:45 (trading days) | Post-close job: Stage E → Phase 0 pack build |
| 17:30 (conditional) | Phase 0 refinement if 15:45 fetch failed/PARTIAL |
| 09:05 | NSE cookie pre-warm |
| 09:08:15 | Phase 1 (hard watchdog 09:11:00 → degraded publish) |
| 09:15:30 (conditional) | Phase 1 `late_open_mode` re-arm if pre-open price was unavailable |
| 09:18:15 (or 09:21:15 per settings) | Phase 2 baseline |
| baseline→11:00 | Event-trigger monitor (debounced, ≤3 re-runs) |
| 09:18–15:15 every 15 min | Deterministic timeline re-scores (no LLM) |

Missed-window policy on restart: Phase 1 fires only if now ≤ 09:14 (else skipped, logged `SKIPPED_LATE`); Phase 2 baseline fires if now ≤ 11:00; post-close job fires any time ≥ 15:45 same day if not yet fired.

**Startup order** (in `main.py` lifespan): `init_db()` (L48) → **`apply_ai_schema()`** (PR-1) → existing `start_scheduler()` (L100) → existing live-order poller (L111) → **`start_ai_scheduler()`** last. Rationale: trading-critical services first; the AI start is wrapped so any exception logs to `ai_run_log`/stderr and the app boots normally — the AI can never block trading startup.

**Failure handling:** every job in try/except → `ai_run_log` row (status/error/duration); LLM circuit breaker (3 consecutive failures → rules-only mode + banner via `/status`); kill switch checked at each tick (halts within ≤ 20 s, design invariant); scheduler task itself has a supervisor restart-on-crash guard (log + recreate, max 3/day).

**Restart behavior:** on boot, reconstruct today's fired-set from `ai_run_log` (idempotent, same as auto_schedule's date-key approach); packs re-build bumps `revision`; predictions are append-only so a restart can never duplicate `is_latest` (transactional supersession from PR-1).

---

## 10. Deployment Plan

**Order (single VPS, Docker per `DEPLOYMENT.md` / `pythonbackend/Dockerfile`):**

1. **Pre-deploy:** snapshot backup `cp strategy_data.db strategy_data.db.bak-<date>` (file-level, WAL checkpointed) outside market hours (after 15:45 job window or before 09:00).
2. Deploy backend (M0–M2 merged) with `ANTHROPIC_API_KEY` in `.env`; `data/ai_settings.json` auto-creates with `master_enabled: false` — the engine is fully dark.
3. **Verify** (below), then deploy frontend (M3+).
4. Operator enables the engine: Settings ▸ AI ▸ master ON (or PUT `/settings`), initially with Phase 1+0 only if desired; observe one full daily cycle; then enable Phase 2.

**Configuration changes:** `.env` + `ANTHROPIC_API_KEY` (backend only, never committed); `requirements.txt` + pinned `anthropic`; new `data/ai_settings.json`, `data/ai_rule_params.json` (auto-created with defaults if absent — same behavior as `automation_settings.json`). No nginx, no `next.config.ts`, no CORS, no Docker-compose changes (same process, same port).

**Database migration order:** none in the classical sense — `apply_ai_schema()` runs idempotently at startup, additive-only (`CREATE TABLE/INDEX IF NOT EXISTS`). Rollback = stop app, restore `.bak` file (or simply ignore the `ai_*` tables — they are invisible to all existing code paths).

**Verification steps (post-backend-deploy, engine dark):**
1. `sqlite3 strategy_data.db ".tables"` lists all 8 `ai_*` tables; existing table schemas unchanged (diff against pre-deploy `.schema` dump).
2. `GET /api/v1/ai-intel/status` (with `X-API-Key`) → engine off, no runs.
3. `GET /api/v1/strategy/table-snapshot?index=NIFTY` and runner logs identical to pre-deploy behavior through one full session (AI OFF baseline).
4. Boundary test + full pytest suite green in CI.

**Smoke tests (after operator enables, PAPER mode):**
1. `POST /run/phase0` (manual) off-hours → pack row, `ai_run_log` OK, duration < 60 s.
2. Next trading morning: `ai_run_log` shows 09:05 pre-warm, 09:08:15 Phase 1, READY prediction by 09:11 in `/today`.
3. Force a failure (temporarily unset `ANTHROPIC_API_KEY` → restart): Phase 1 still publishes rules-only `degraded: true`; circuit breaker escalates after 3; UI banner shows.
4. `_fire_select` timestamps in existing logs match pre-AI baseline to the second across 3 sessions.
5. UI: full manual cycle — re-run buttons, agreement strip, "Use AI strikes" lands as `source=MANUAL` in `strike_selection_master`.
6. Day+1 15:45: outcomes scored, scoreboard populates, timeline chart renders.

**Production readiness checklist:**
- [ ] All PR ACs green; boundary test in CI; frozen-file diffs empty across the whole branch history
- [ ] DB backup + restore rehearsed once
- [ ] `.env` has API key; key absent ⇒ verified rules-only degradation
- [ ] Master switch OFF default confirmed on fresh deploy
- [ ] One full dark session with zero runner-metric drift
- [ ] One full enabled PAPER session incl. post-close evaluation
- [ ] Circuit breaker + kill switch behavior demonstrated
- [ ] Cost telemetry visible in `ai_run_log` (tokens/day within budget)
- [ ] `.claude/agents/shared-context.md` updated (PR-13) so future agents know the boundary rules
- [ ] Design doc §12 safety invariants each mapped to a passing test or a logged verification above

---

*End of execution plan. Planning artifact only — no code, schema, or configuration was created or modified. Implementation begins at PR-1 in a new session with this document + the v1.1 design doc as the complete context.*
