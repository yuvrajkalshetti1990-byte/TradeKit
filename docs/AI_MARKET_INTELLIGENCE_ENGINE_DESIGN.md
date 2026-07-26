# AI Market Intelligence Engine — Technical Design

**Project:** TradeKit
**Status:** DESIGN ONLY — no implementation, no schema changes, no code changes
**Version:** 1.2 — implementation-corrected during PR-1 (v1.1 design review logged in Appendix B; v1.2 §6 corrections in Appendix C)
**Date:** 2026-07-26
**Author:** Design review draft (for approval before any implementation)

---

## 1. Executive Summary

This document designs an **advisory-only AI Market Intelligence Engine** for TradeKit. The engine prepares market context after each close, produces an opening-direction and strategy recommendation in the 09:08–09:10 IST pre-open window, refines its view once early live data exists, records every prediction, and measures itself against both the actual market and TradeKit's executed trades.

**Core design decisions (with rationale in later sections):**

1. **Advisory only, enforced by construction.** The engine lives in a new backend package (`app/ai_intel/`) that is forbidden from importing `ExecutionService`, any live adapter, or any runner mutation API. It writes recommendations to its own tables and exposes them over a new read-only API namespace. Execution ownership stays exactly where it is today: `Runner → Direction → Strike Selection → Trade`.
2. **Four logical stages, not three phases.** The proposal's three phases are kept, but an explicit **Evaluation stage** (score yesterday's predictions against reality) is added and runs *before* Phase 0 preparation in the same post-close job. Without it, "continuous learning" and "prediction accuracy tracking" have no engine. Deployment shape: **two scheduled jobs + one market-open trigger** — no new scheduler infrastructure.
3. **Rules decide; the LLM reviews and explains.** A deterministic **Feature layer** computes every number and a deterministic **Decision Rules Engine** makes every decision — direction, strategy posture, candidate strikes, entry window, invalidation levels. The **LLM layer** (Claude API, temperature 0, strict JSON) has bounded authority only: it may lower confidence, veto to NO_TRADE, and re-rank strike candidates — never flip direction or introduce instruments — and it owns the human-readable reasoning. If the LLM fails, the rules output publishes as-is, flagged degraded (§2.2).
4. **Static ATM window first; adaptive only by evidence.** v1 ships the simple, predictable rule (ATM ±10; ±15 when India VIX exceeds its 60-day 80th percentile; expiry expansion). The expected-move-based adaptive rule is implemented as a **shadow computation** logged daily with coverage metrics, and becomes the default only after a ≥60-session adoption gate proves it (§4.5).
5. **Storage follows the existing `live_models.py` precedent:** a new `db/ai_models.py` module owning its own `apply_ai_schema()` against the same SQLite database. `db/database.py` is FROZEN per project governance and is not touched. Configuration follows the `automation_settings.json` pattern (`data/ai_settings.json`).
6. **UI: a fifth in-page view tab (`ai`) on the Trade tab** in `app/page.tsx`, plus an "AI" tab in `TradingSettingsModal`. The existing standalone `/ai-analysis` (TradingView MCP, isolated) page remains untouched as an experimental surface; this design supersedes it as the canonical AI surface and the roadmap includes a later reconciliation step.
7. **Cost and latency are small.** ~2–6 LLM calls per index per day (≈ US$5–10/month for NIFTY-only at current Claude pricing). Phase 1 fits the 09:08–09:10 window because Phase 0 has already precomputed everything heavy; the only pre-open work is a quote snapshot + one LLM call with a hard 09:11 timeout.
8. **Explicit prediction lifecycle.** Every prediction moves through a validated state machine — CREATED → READY → SUPERSEDED → EVALUATED → ARCHIVED (plus FAILED) — mirroring the `live_models.py` order-transition precedent, so "which call was standing at any moment" is always answerable (§6.5).
9. **Confidence evolution is a first-class record.** An append-only session timeline captures every stance change plus 15-minute deterministic re-scores (zero LLM cost), so the UI charts what the engine believed, when, against price — and Stage E scores whether confidence decay leads or lags reality (§4.6).

**What this engine explicitly does NOT do:** place orders, modify `StrategyConfig`, write to `strike_selection_master`, alter MTM/risk controls, or delay the existing 09:08 auto-selection. The only pathway from recommendation to action is a human clicking through TradeKit's *existing* manual strike-selection flow.

---

## 2. Proposed Architecture

### 2.1 Placement in the existing system

The backend is a single FastAPI process (`pythonbackend/main.py`) with hand-rolled asyncio background tasks (`auto_schedule.py`, `live_order_poller.py`). The AI engine is added as **one more in-process package with its own background job runner**, not a microservice. Rationale: the codebase has no message bus, no container orchestration between services, and an operational culture of one process + SQLite; a separate service would add deployment surface, IPC failure modes, and shared-DB locking questions for zero benefit at this scale (a handful of runs per day).

```
pythonbackend/
├── app/
│   ├── ai_intel/                    [NEW — the entire engine]
│   │   ├── context_builder.py       Phase 0: builds the AI Context Pack
│   │   ├── evaluator.py             Stage E: scores predictions vs reality vs trades
│   │   ├── features/                Deterministic feature computations
│   │   │   ├── chain_features.py    OI, ΔOI, PCR, Max Pain, IV, IV Rank (from stored history)
│   │   │   ├── price_features.py    Prev VWAP, volume profile, gaps, ranges
│   │   │   └── regime_features.py   Wraps existing regime_engine / indicators (read-only)
│   │   ├── rules/                   Deterministic decision engines — own ALL decisions
│   │   │   ├── direction_rules.py   Weighted feature score → direction call + raw probability
│   │   │   ├── strategy_matrix.py   regime × direction × IV-state → strategy posture
│   │   │   └── strike_rules.py      Candidate strikes from ladder roles vs expected move
│   │   ├── timeline.py              Session confidence timeline writer (§4.6)
│   │   ├── llm/
│   │   │   ├── client.py            Claude API wrapper: timeout, retry, JSON validation
│   │   │   ├── prompts/             Versioned prompt templates (p0/p1/p2)
│   │   │   └── schemas.py           Pydantic response contracts
│   │   ├── phases.py                Phase 0 / 1 / 2 orchestration
│   │   ├── scheduler.py             AI job loop (same pattern as auto_schedule.py)
│   │   ├── window.py                Adaptive ATM window logic
│   │   └── safety.py                Kill switch, circuit breaker, import guards
│   └── routes/
│       └── ai_intel_routes.py       [NEW] /api/v1/ai-intel/* (read + config + manual re-run)
├── db/
│   └── ai_models.py                 [NEW] apply_ai_schema() + DAOs (mirrors live_models.py)
└── data/
    └── ai_settings.json             [NEW] config (mirrors automation_settings.json)
```

**Hard boundary rule (enforceable by lint/CI):** nothing under `app/ai_intel/` may import from `app/services/execution_service.py`, `app/services/live_*`, `app/adapters/*`, or call any `POST`-side strategy/runner function. It may *read* via existing read-only DAOs (`db/models.py` loaders), the market-data models (`fyers_model.py`, `market_model.py`), and pure functions in `app/strategy/` (indicators, regime classification).

### 2.2 The three layers — rules decide, the LLM reviews and explains

| Layer | Technology | Responsibility | Failure behavior |
|---|---|---|---|
| **Feature layer** | Pure Python (numpy/pandas already in stack) | Every number: OI/ΔOI/PCR/Max Pain/IV/IV Rank, VWAP, volume profile, gap stats, regime labels, historical accuracy aggregates | Deterministic, unit-testable, always runs |
| **Decision Rules Engine** | Pure Python, versioned rule parameters | Every decision: direction call + raw probability (weighted feature score), strategy posture (explicit regime × direction × IV matrix), candidate strikes (ladder roles vs expected move), entry window, invalidation levels, position-caution flag | Deterministic; its output alone is a complete, publishable recommendation |
| **LLM layer** | Claude API (temp 0, strict JSON; see §12) | (a) Bounded review of the rules output; (b) human-readable reasoning citing pack numbers; (c) risk narrative | On timeout/error: the rules output publishes as-is with `degraded: true` and template-generated text |

**Bounded LLM authority (exhaustive list):** the LLM may (1) lower confidence by at most one band, (2) escalate to NO_TRADE (a conservative-only veto), (3) re-rank the rules engine's top-3 strike candidates. It may **not** flip direction, raise confidence, introduce strikes or strategies outside the candidate sets, or alter entry/invalidation levels. Every adjustment is persisted (`llm_adjustments_json`) and Stage E scores rules-only vs published output separately — so "does the LLM add value?" is answered with data, not opinion.

This inversion (v1.0 of this document had the LLM synthesizing the decision) shrinks the hallucination surface to narrative text, makes the fallback path the *same* path as the primary one (rules output, minus prose), and turns the LLM into a measurable, removable component. The LLM remains a *consumer of computed facts*, never a data source; outputs stay reproducible (temperature 0 + versioned prompt + stored context) and auditable (every claim traceable to an input).

### 2.3 Stage model

| Stage | Name | When (IST) | Trigger | Heavy? | LLM? |
|---|---|---|---|---|---|
| **E** | Evaluation | ~15:45 (post-close job, step 1) | Time | No | No |
| **0** | Preparation | ~15:50 (post-close job, step 2) | Time | **Yes — all of it** | Optional (1 summarization call) |
| **1** | Pre-Open Intelligence | 09:08:15 → hard stop 09:11:00 | Time | No | Yes (1 call) |
| **2** | Early-Session Intelligence | 09:18:15 baseline (configurable) + event-driven re-runs | Hybrid | No | Yes (1–3 calls) |

Stages E and 0 are one scheduled job ("post-close job"); Stage 1 is the pre-open job; Stage 2 is armed at 09:15 and fires on its baseline time or events. Details in §4 and §7.

---

## 3. Component Diagram

```
                         ┌──────────────────────────────────────────────────────┐
                         │                    EXISTING TRADEKIT                 │
                         │                                                      │
  Fyers REST/WS ────────▶│  fyers_model.py ──▶ data_engine.py ──▶ Runner        │
  NSE public API ───────▶│  market_model.py        │                │           │
  Zerodha (exec) ───────▶│  live adapters          ▼                ▼           │
                         │              strike_selection_master   Entry/Exit    │
                         │                     │                  engines       │
                         │   auto_schedule.py ─┘ (09:01 / 09:08)     │          │
                         │                                           ▼          │
                         │                                   ExecutionService   │
                         │                                           │          │
                         │                              SQLite (strategy_data.db)
                         └───────────────▲──────────────────────────┬───────────┘
                                READ ONLY│                          │ trades,
                          (quotes, chain,│                          │ candles,
                           candles,      │                          │ selections
                           indicators,   │                          ▼
                           trades)       │      ┌───────────────────────────────┐
                         ┌───────────────┴──────┤      AI INTEL (NEW)           │
                         │                      │                               │
                         │  ai_intel.scheduler ─┼─▶ Stage E  evaluator.py       │
                         │   (post-close job,   │      │  scores yesterday      │
                         │    pre-open job,     │      ▼                        │
                         │    session triggers) │   Phase 0  context_builder    │
                         │                      │      │  → ai_context_packs    │
                         │                      │      ▼                        │
                         │                      │   Phase 1  phases.py          │
                         │   Claude API ◀───────┼──── llm/client.py             │
                         │   (temp 0, JSON) ────┼───▶ validated prediction      │
                         │                      │      │  → ai_predictions      │
                         │                      │      ▼                        │
                         │                      │   Phase 2  (baseline + events)│
                         │                      │      │  → ai_predictions      │
                         │                      └──────┼────────────────────────┘
                         │                             ▼
                         │                 ai_intel_routes.py  /api/v1/ai-intel/*
                         │                             │
                         │                             ▼  (Next.js rewrite proxy)
                         │            Trade tab ▸ "AI" view  +  Settings ▸ AI tab
                         │            (poll 5s during session, on-demand otherwise)
                         └─── Human reads recommendation. Optional explicit click
                              "Use these strikes" → routes through EXISTING
                              /api/v1/automation/strike-master/manual (source=MANUAL)
```

The single dashed pathway from AI to anything actionable is the human clicking into the **existing** manual strike-selection endpoint — the same one the UI already exposes. The AI never calls it.

---

## 4. Phase-by-Phase Workflow

### 4.0 Stage E — Evaluation (post-close, step 1)

Runs first so that Phase 0's context pack can include *fresh* self-performance data.

1. Load yesterday's/today's `ai_predictions` where `outcome` not yet scored.
2. Compute actuals from stored candles (`candles` table + `fyers_model.fetch_symbol_history` for the index): actual open direction (09:15→09:45 move sign and magnitude), day direction (open→close), max favorable/adverse excursion vs the predicted direction, whether the recommended strike's straddle/leg premium moved as predicted.
3. Score: hit/miss per field, Brier score for calibrated confidence, absolute move error.
4. Link trades: join `trades` (and `manual_trades`) for the same trading date/index; classify each as `FOLLOWED` / `DIVERGED` / `UNRELATED` relative to the day's recommendation (matching on direction + strike ± 1 step + entry within recommended window). Record P&L of followed vs diverged.
5. Write `ai_prediction_outcomes` and `ai_trade_links`; update rolling aggregates (7/30/90-day hit rates, calibration bins).

No LLM involved. Pure arithmetic, fully testable.

### 4.1 Phase 0 — Market Close Preparation (post-close, step 2)

**Goal:** by end of job, a compact, versioned **AI Context Pack** exists so Phase 1 needs zero heavy work.

Steps:

1. **Snapshot the option chain** for each configured index via existing `fetch_fyers_option_chain` (fallback: NSE `fetch_nifty_chain`), restricted to the adaptive ATM window (§4.5).
2. **Compute chain features:** per-strike OI, ΔOI vs the pack stored the previous day, PCR (OI and volume), Max Pain (full-chain scan — cheap, done once here even if the stored pack is windowed), ATM IV via existing `calc_implied_volatility`, Greeks via existing `calc_delta` + extensions if available.
3. **IV Rank:** percentile of today's ATM IV within the trailing 252 stored values. **Cold-start reality:** this table starts empty. Until ≥ ~60 sessions accumulate, the pack substitutes India VIX percentile (VIX close available via NSE/Fyers) and flags `iv_rank_source: "VIX_PROXY"`. This must be honest in the UI.
4. **Price features:** previous-day OHLC, gap history (last 20 gaps and next-day behavior), previous VWAP (from existing intraday candles), day-range/ATR context, simple volume profile (POC/VAH/VAL from stored 3-min candles — the `candles` table already holds them).
5. **Regime features:** run existing `regime_engine` classifiers over the daily series (read-only reuse).
6. **Self-performance:** rolling accuracy aggregates from Stage E (hit rates by regime, calibration table, recent notable misses).
7. **TradeKit performance:** daily P&L aggregates from `daily_pnl` + trade stats for the same lookback.
8. **Assemble the Context Pack:** one JSON document ≤ ~15 KB per index (§6.2), checksummed, versioned, written to `ai_context_packs`.
9. **Optional LLM summarization call** (Phase 0's only LLM use): produce a 300-word "yesterday in review + overnight watch-list" narrative stored alongside the pack. Skippable; nothing downstream depends on it.

**Timing:** first run 15:45 IST (after the runner's own 15:31 post-market work). A **retry/refinement pass at 17:30** re-fetches the chain if the 15:45 fetch failed or returned a stale cache. Idempotent per (trading_date, index): re-runs overwrite the same pack with a bumped `revision`.

**Why not process the whole chain?** Evaluated in §4.5 and §11.

### 4.2 Phase 1 — Pre-Open Intelligence (09:08:15 → hard stop 09:11:00)

**Explicit non-goal:** predicting the opening price. NSE's pre-open auction (09:00–09:08 order entry, equilibrium price discovery ~09:08) *publishes* the indicative open. Phase 1 consumes it.

Inputs (all cheap):
- Context Pack from Phase 0 (one SQLite read).
- **Indicative open:** NSE pre-open value for the index (existing NSE-API plumbing in `market_model.py`; new endpoint wrapper needed). Fallback chain: NSE pre-open API → Fyers pre-market quote → *if both fail*, Phase 1 re-arms to run at 09:15:30 in "open-confirmation mode" using the first real ticks, flagged `late_open_mode: true`.
- Overnight context: previous US close direction/magnitude and GIFT Nifty gap **if a data source is configured** — this is a new external dependency; v1 ships with a manual/optional field and treats it as absent otherwise (§10, risk R6).
- Gap computation: indicative open vs yesterday's close, expressed in points, %, and ATR multiples; matched against Phase 0's gap-history stats.

Process:
1. Assemble features: Context Pack + open snapshot + gap stats (all deterministic numbers).
2. **Rules engine decides:** direction + raw probability, strategy posture, top-3 strike candidates, entry window, invalidation levels. This output is persisted first (`rules_output_json`) and is publishable on its own.
3. **One LLM review call** (temperature 0, strict JSON, 20 s timeout, one trimmed retry): bounded adjustments per §2.2 + reasoning + evidence + risk narrative. Absolute deadline 09:11:00; past it, the rules output publishes with template text, `degraded: true` (§12.8).
4. Merge bounded adjustments (the validator rejects out-of-bounds edits → treated as LLM failure), compute calibrated confidence (§12.7), persist to `ai_predictions`, transition CREATED → READY (§6.5).

Output contract (persisted and rendered):

| Field | Content |
|---|---|
| `opening_direction` | UP / DOWN / FLAT / NO_TRADE |
| `confidence_raw`, `confidence_calibrated` | 0–1 + calibration source tag |
| `expected_open_move` | probability distribution over move buckets for 09:15–09:45 |
| `strategy_rec` | one of TradeKit's actual strategy postures (e.g., short-straddle / directional CE / directional PE / stay-out), aligned to existing `StrategyConfig` semantics |
| `strike_recs` | ranked strikes with role labels matching the existing S1–S5 / ITM2..OTM2 ladder convention, each with rationale |
| `entry_window` | e.g., "09:15–09:25, or after first 3-min close confirms direction" |
| `risk` | invalidation level, event risks today (expiry, known announcements), position-size caution flag |
| `reasoning` | human-readable narrative that **must cite pack numbers** ("PCR 1.31 ↑ from 1.18; max pain 24,500 sits 0.4% above indicative open…") |
| `evidence` | machine-readable claim→input mappings for the UI's evidence chips |

*`strategy_rec` and `strike_recs` originate in the rules engine; the LLM may only re-rank or annotate them within its bounded authority (§2.2).*

**Coexistence with the existing 09:08 auto-selection:** `auto_schedule._fire_select` runs at 09:08 and must never wait on the AI. Phase 1 starts at 09:08:15 as an independent asyncio task. If the auto-selection's quote snapshot (`run_auto_strike_preview`) is cached, Phase 1 reuses it read-only. The AI's strike recommendation is *displayed next to* the Strike Selection Master's choice with an agreement/disagreement badge — it does not modify it.

### 4.3 Phase 2 — Early-Session Intelligence

**Baseline trigger — 09:18 vs 09:21 evaluated:**

| | 09:18:15 (one closed 3-min candle) | 09:21:15 (two closed candles) |
|---|---|---|
| Opening window remaining (to ~09:30) | ~12 min — serves the opening-trade objective | ~9 min — several opening entries already gone |
| Evidence available | First-candle OHLCV + 3-min opening range + live ΔOI + VWAP seed | Adds a follow-through candle; range confirmation |
| Noise risk | Higher — auction unwind can distort the first candle | Lower |
| Role fit | Confirmation of an existing Phase-1 thesis | Closer to a fresh assessment |

**Recommendation: 09:18:15 default, configurable {09:18, 09:21}.** The deciding argument is role fit: Phase 2 does not start from scratch — Phase 1 already staked a thesis at 09:08, and one closed candle plus live OI/VWAP is sufficient evidence to *confirm or deny* that thesis while the opening opportunity is still tradeable. The single-candle noise risk is mitigated twice: the rules engine caps Phase-2 confidence when first-candle range or volume is below threshold (forcing "wait for the next candle" as entry guidance), and the event-driven re-runs below self-correct a premature read. M4's Stage E segments accuracy by baseline timing (§13), so the default gets revisited with data rather than intuition. Anything earlier than one closed candle was rejected outright: with a 3-minute strategy grid, sub-candle reads are tick noise the rest of TradeKit deliberately ignores.

**Event-driven re-runs** (armed from the baseline run until 11:00, debounced, max 3/day, ≥ 10 min apart):
- Index crosses VWAP against the standing prediction.
- Move ≥ ±0.35% from open (≈ break of typical opening range) opposite to prediction.
- Regime flip reported by the existing `regime_engine` labels.
- ΔOI shift in the ATM window beyond a configurable threshold vs the 09:15 baseline.

Rationale for hybrid rather than pure event-driven: events depend on thresholds that need tuning data the system doesn't have yet; a guaranteed baseline run makes the feature predictable and testable, while events add responsiveness. Pure time-based (e.g., re-run every 30 min) was rejected as either too chatty or too slow — see §11.

Inputs: everything Phase 1 had, plus live windowed option chain snapshot (one REST call, 30 s cache already exists), live OI/ΔOI since yesterday's pack, premium movement of recommended strikes, live VWAP and volume vs profile, opening range (09:15 to baseline, H/L), first-candle trend metrics, and the Phase 1 prediction itself (the rules engine re-decides with the new evidence; the LLM is asked to *update* — confirm/revise/withdraw — not start fresh). Breadth and sector leadership are **deferred to M5** (§13): they require ~50 constituent quotes per index per run, a new data budget, and are the least-validated inputs; the schema reserves fields so they slot in without redesign.

Outputs: same contract as Phase 1 plus `bias_whole_day`, `trend_probability` (trend vs chop for the remainder of the day), `phase1_verdict` (CONFIRMED / REVISED / WITHDRAWN with reason), and updated strike/entry recommendations.

### 4.4 Intraday beyond Phase 2 — deliberately out of scope

A "Phase 3" (midday/afternoon reassessment) was considered and deferred: TradeKit's edge concentrates at the open; each additional advisory during the day increases prompt-tuning surface, evaluation complexity, and the temptation to over-trade. The event-driven re-run mechanism already covers "the morning thesis broke." Revisit after M4 accuracy data exists. (§11, Alternative D.)

### 4.5 Adaptive ATM Window — evaluation and recommendation

**Should the whole chain be processed?** No, with one exception. Costs of full-chain processing: NIFTY carries ~140–180 strikes across expiries; per-strike historical backfill is the expensive, rate-limited path (`fetch_symbol_history` is serialized with 429 retries); far-OTM strikes have junk microstructure (wide spreads, sparse OI) that pollutes features; and LLM context grows linearly with strikes for near-zero marginal signal — OI and volume concentrate within a few percent of spot. The exception: **Max Pain must be computed over the full chain** (it is a full-chain argmin by definition) — but it is computed once in Phase 0 from a single chain snapshot, then only the *scalar* enters the pack.

**Recommendation — static first, adaptive by evidence.** The design-review point is accepted: the expected-move rule is theoretically superior but empirically unvalidated on this system's data, so it does not ship as the default.

*v1 default (from M1):* fixed **ATM ±10**, widened to **±15 when India VIX > its 60-day 80th percentile** (a percentile, not an absolute level, so it survives regime shifts). On expiry: add the next-weekly series at ±8 (positioning is already rolling) and force-include the max-pain strike. Always include the S1–S5 selected strikes even if outside the window.

*Shadow validation (also from M1):* Phase 0 additionally computes the expected-move window —

```
expected_move_pts  = ATM_straddle_price(nearest expiry)        # market's own forecast
half_width_strikes = ceil( k × expected_move_pts / strike_step )   # k = 1.5 default
window             = clamp(half_width_strikes, min=8, max=25)      # per side of ATM
```

— and logs **both** windows plus daily coverage metrics into the pack: % of the day's total ΔOI captured, % of traded option volume captured, whether the realized day range and all recommended strikes stayed inside, and strike-count cost.

*Adoption gate (M4/M5):* the adaptive rule becomes the default only after **≥ 60 sessions** in which it (a) captures ≥ 95% of what the static window captures on the coverage metrics while averaging fewer strikes, or (b) demonstrably avoids coverage misses the static window suffered on high-volatility days. Until then, settings expose `ADAPTIVE_EM` as EXPERIMENTAL.

Why still carry the adaptive rule at all: the straddle price *is* the implied expected move for the specific instrument and expiry — it widens in high-vol regimes (subsuming the VIX rule), narrows in quiet ones, avoids the VIX-threshold discontinuity (window jumping at VIX 16.9 → 17.1), and self-adapts per index with zero re-tuning (BANKNIFTY's point-volatility differs from NIFTY's; a fixed ±10 means different things on each) — which directly serves the multi-index milestone. Those arguments justify shadow *measurement*; only evidence justifies *default* status.

### 4.6 Confidence evolution tracking

A recommendation is not a point event; the operator needs to see *how conviction moved* as the session unfolded. Because the rules engine is deterministic and cheap, the engine re-scores continuously at zero LLM cost:

- **Session timeline (`ai_session_timeline`, §6.2):** an append-only row for every stance-relevant event — prediction READY, supersession, Phase-2 verdict, event-trigger firing (logged even when the debounce suppresses a re-run), and **15-minute deterministic re-scores** (09:18–15:15) in which the rules engine recomputes direction score and confidence against live VWAP/ΔOI/price with no LLM call.
- Each row stores: timestamp, standing-prediction reference, kind, direction, calibrated confidence, index price at that moment, and `drivers_json` — the top features that moved the score since the previous mark.
- **UI:** the AI view charts confidence-vs-time overlaid on index price (§8.1-A3); conviction decay before a reversal — or stubbornness through one — becomes visible at a glance.
- **Evaluation:** Stage E extends to timeline quality — did confidence decay *lead* adverse moves (good) or lag them (bad)? Reported as lead/lag statistics on the scoreboard.
- The timeline is advisory telemetry only: no timeline event may trigger any action; re-runs remain governed solely by §4.3's debounced triggers.

---

## 5. Data Flow

```
15:31  Runner finishes its own post-market work (existing)
15:45  POST-CLOSE JOB ──▶ Stage E: candles + trades ──▶ outcomes, trade links, aggregates
                      └─▶ Phase 0: chain snapshot + candle history + regime + self-perf
                              └─▶ AI CONTEXT PACK (per index) → ai_context_packs
17:30  (conditional retry/refinement of Phase 0 fetches)

09:00–09:08  NSE pre-open auction (external)
09:08:00     auto_schedule._fire_select (EXISTING — untouched, never waits on AI)
09:08:15     PRE-OPEN JOB ──▶ read pack + indicative open + gap stats
                          ──▶ 1 LLM call (≤20s, retry once, deadline 09:11)
                          ──▶ validate → calibrate → ai_predictions (phase=1)
09:15        Market opens. Runner trades as it always has.
09:15–09:18  Phase 2 armed; first 3-min candle forms
09:18:15     PHASE 2 baseline ──▶ rules re-decision (pack + live chain window + VWAP/OR/ΔOI)
                              ──▶ 1 LLM review call ──▶ ai_predictions (phase=2, run_seq=1)
                              ──▶ Phase-1 row → SUPERSEDED if verdict = REVISED/WITHDRAWN
09:18–11:00  Event triggers may fire re-runs (debounced, ≤3, flagged by trigger type)
09:18–15:15  Every 15 min: deterministic re-score → ai_session_timeline (no LLM, §4.6)

All day      UI polls /api/v1/ai-intel/today (5 s during session) → renders latest
             predictions, agreement badge vs Strike Master, accuracy scoreboard

15:45 (D+1)  Stage E scores today's predictions → the loop closes
```

Read/write separation: the AI engine **reads** `candles`, `trades`, `daily_pnl`, `strike_selection_master`, market-data models; it **writes only** to `ai_*` tables and its own settings file. No existing table gains a column; no existing writer gains a competitor.

---

## 6. Storage Design

### 6.1 Placement decision

New tables live in the **same SQLite database** (`strategy_data.db`), created by a new `db/ai_models.py::apply_ai_schema()` called from the app lifespan — exactly the precedent `db/live_models.py::apply_live_schema()` set. Rationale: Stage E's core queries are *joins* between predictions and `trades`/`candles`; a separate DB file would force attach-database gymnastics or app-level joins. Write volume (tens of rows/day) is trivial for WAL-mode SQLite, and the frozen-file governance (`db/database.py` FROZEN) is respected because nothing existing is modified. A separate file was considered and rejected (§11, Alternative E).

### 6.2 Tables (proposed — NOT to be created in this task)

```sql
-- One per (trading_date, index, revision). The Phase 0 artifact.
ai_context_packs (
  id INTEGER PK, trading_date TEXT, index_name TEXT, revision INTEGER,
  schema_version TEXT,           -- feature-schema version, e.g. "pack@3"
  atm_strike REAL, window_lo REAL, window_hi REAL, window_rule TEXT,
  payload_json TEXT,             -- the full pack (≤ ~15 KB)
  iv_rank_source TEXT,           -- "HISTORY" | "VIX_PROXY"
  checksum TEXT, build_ms INTEGER, status TEXT, created_at TEXT,
  UNIQUE(trading_date, index_name, revision)
)

-- Daily ATM IV history: the IV-Rank raw material. Append-only, one row/day/index.
ai_iv_history (
  trading_date TEXT, index_name TEXT, expiry TEXT,
  atm_iv REAL, vix_close REAL, PRIMARY KEY(trading_date, index_name)
)

-- Every prediction ever made. Append-only; re-runs increment run_seq.
ai_predictions (
  id INTEGER PK, trading_date TEXT, index_name TEXT,
  phase INTEGER,                 -- 1 or 2
  run_seq INTEGER,               -- 1 = scheduled, >1 = event/manual re-run
  trigger_type TEXT,             -- SCHEDULED | EVENT_VWAP | EVENT_RANGE | EVENT_REGIME | EVENT_OI | MANUAL
  status TEXT,                   -- CREATED | READY | FAILED | SUPERSEDED | EVALUATED | ARCHIVED (§6.5)
  superseded_by INTEGER,         -- FK → ai_predictions.id when status = SUPERSEDED
  valid_until TEXT,              -- end of recommended entry window (display de-emphasis only)
  is_latest INTEGER,             -- derived convenience flag (READY + newest), kept in same txn
  context_pack_id INTEGER FK, model TEXT, prompt_version TEXT,
  direction TEXT, confidence_raw REAL, confidence_calibrated REAL,
  calibration_source TEXT,       -- "CALIBRATED" | "UNCALIBRATED"
  strategy_rec TEXT, strikes_json TEXT, entry_window TEXT,
  bias_whole_day TEXT, trend_probability REAL,      -- phase 2 only
  phase1_verdict TEXT,                              -- phase 2 only
  rules_output_json TEXT,        -- the deterministic decision (publishable on its own)
  llm_adjustments_json TEXT,     -- bounded LLM edits actually applied (§2.2)
  llm_disagreement INTEGER,      -- 1 if the LLM used its veto/adjustment authority
  risk_json TEXT, reasoning TEXT, evidence_json TEXT,
  degraded INTEGER, late_open_mode INTEGER,
  raw_request_ref TEXT, raw_response_json TEXT,     -- full audit trail
  latency_ms INTEGER, created_at TEXT,
  -- v1.2: makes restart/double-fire idempotency mechanical, not conventional.
  UNIQUE(trading_date, index_name, phase, run_seq)
)

-- Stage E results. One row per scored prediction.
ai_prediction_outcomes (
  prediction_id INTEGER PK FK,
  actual_open_direction TEXT, actual_open_move_pct REAL,
  actual_day_direction TEXT, actual_day_move_pct REAL,
  direction_hit INTEGER, strategy_viable INTEGER,
  max_favorable_pct REAL, max_adverse_pct REAL,
  strike_premium_outcome_json TEXT,
  brier REAL, notes TEXT, evaluated_at TEXT
)

-- Prediction ↔ executed-trade linkage for AI-vs-Executed reporting.
ai_trade_links (
  id INTEGER PK, prediction_id INTEGER FK,
  trade_id TEXT,                 -- FK into existing trades / manual_trades
  trade_source TEXT,             -- STRATEGY | MANUAL
  relation TEXT,                 -- FOLLOWED | DIVERGED | UNRELATED
  user_override INTEGER,         -- human explicitly acted against the rec
  trade_pnl REAL, counterfactual_note TEXT, created_at TEXT
)

-- Lifecycle audit: every state transition, validated before write (§6.5).
ai_prediction_transitions (
  id INTEGER PK, prediction_id INTEGER FK,
  from_status TEXT, to_status TEXT, reason TEXT, actor TEXT, created_at TEXT
)

-- Confidence-evolution telemetry (§4.6). Append-only; no action may originate here.
ai_session_timeline (
  id INTEGER PK, trading_date TEXT, index_name TEXT, ts TEXT,
  prediction_id INTEGER,         -- standing prediction at the time (nullable)
  kind TEXT,                     -- READY | SUPERSEDED | VERDICT | EVENT_TRIGGER | RESCORE_15M
  direction TEXT, confidence_calibrated REAL,
  index_price REAL, drivers_json TEXT
)

-- Operational log of every AI job run (mirrors operational_events philosophy).
ai_run_log (
  id INTEGER PK, run_date TEXT, job TEXT,   -- POST_CLOSE | PRE_OPEN | PHASE2 | MANUAL
  index_name TEXT, status TEXT, error TEXT, duration_ms INTEGER, created_at TEXT
)
```

**Implementation conventions (v1.2, settled in PR-1).** The `FK` annotations above
are *logical* relationships, not DDL. `PRAGMA foreign_keys` is never enabled
anywhere in this codebase, so a `REFERENCES` clause would be accepted and then
silently unenforced by SQLite — worse than no clause, because it implies a
guarantee that does not exist. Following the `live_schema.py` convention
(`broker_fills.trade_id` is a plain column with an index), logical FKs ship as
plain columns plus an index, with the relationship documented in a comment.
Indexes backing them: `idx_ai_pred_transitions_pred`, `idx_ai_trade_links_pred`.

### 6.3 Versioning

Three independent version axes, all stamped on every prediction: `model` (e.g., `claude-sonnet-4-5`), `prompt_version` (e.g., `p1@v4` — prompts are files under version control), `schema_version` on the pack. Accuracy reporting groups by these axes so a prompt change never silently pollutes a track record. Predictions are immutable; corrections are new rows.

### 6.4 Retention & performance

- `ai_predictions` sans raw response, `ai_prediction_outcomes`, `ai_trade_links`, `ai_iv_history`, `ai_prediction_transitions`, `ai_session_timeline`, aggregates: **keep forever** (tiny — the timeline adds ~26 rows/day; this is the learning corpus).
- `raw_response_json` and pack `payload_json`: full fidelity 180 days, then compact (drop raw LLM text, keep structured fields). A yearly NIFTY-only footprint is ≈ 250 sessions × (15 KB pack + ~8 KB responses) ≈ **6 MB/year** — SQLite-trivial; the policy exists for hygiene, not necessity.
- Indexes: `(trading_date, index_name)` on packs/predictions; partial `(index_name, phase) WHERE is_latest = 1` for the UI's hot read (v1.2 — the `/today` read filters index *and* phase, so phase belongs in the key rather than `is_latest`, which the partial predicate already fixes).
- Writers are short transactions on a low-frequency path; no contention with the runner's candle writes (WAL, different tables).

### 6.5 Prediction lifecycle & state machine

Every `ai_predictions` row carries an explicit `status`; transitions are validated by a single function (`is_valid_ai_prediction_transition`) before any write — mirroring the `is_valid_live_order_transition` precedent in `db/live_models.py` — and every transition is audited in `ai_prediction_transitions`.

```
CREATED ──validate──▶ READY ───────────────▶ EVALUATED ──retention──▶ ARCHIVED
   │                    │                        ▲
   │ validation fails   │ newer run_seq, or      │ Stage E scores every
   ▼                    │ Phase-2 verdict        │ end-of-day row,
 FAILED                 ▼ REVISED / WITHDRAWN    │ SUPERSEDED included
                    SUPERSEDED ──────────────────┘
```

| Transition | Actor | Trigger |
|---|---|---|
| CREATED → READY | validator | Schema + evidence checks pass; calibration applied; published to UI |
| CREATED → FAILED | validator | Contract violation, or out-of-bounds LLM edit whose rules-only fallback also failed |
| READY → SUPERSEDED | phases/scheduler | A newer `run_seq` for the same (date, index, phase); or a Phase-2 verdict of REVISED/WITHDRAWN supersedes the standing Phase-1 row (`reason = PHASE2_VERDICT`) |
| READY / SUPERSEDED → EVALUATED | Stage E | Outcome row written. Superseded rows are **still scored** — accuracy accounting must include abandoned calls, otherwise supersession becomes a way to hide misses |
| EVALUATED → ARCHIVED | retention job | 180-day raw-payload compaction (§6.4) |

Notes: `FAILED` is terminal and never rendered as advice. `degraded` remains a *flag*, not a state — a rules-only fallback prediction is a legitimate READY. `valid_until` (entry-window end) drives UI de-emphasis but is deliberately not a state: an expired-window recommendation is still the day's standing call until superseded or evaluated. `is_latest` is a derived convenience flag recomputed inside the same transaction as any supersession, so the UI's "current view" read can never observe two standing calls.

---

## 7. Scheduling & Trigger Strategy

### 7.1 Mechanism

Reuse the proven pattern, not the proven instance: a new `ai_intel/scheduler.py` asyncio loop (20 s tick, IST-aware, holiday-aware via existing `compute_session_state`, idempotent per trading date, restart-safe by reconstructing fired-state from `ai_run_log`) — structurally a sibling of `auto_schedule.py`, started from the same lifespan hook. **Do not extend `auto_schedule.py` itself:** it is small, correct, and safety-critical (it starts the runner); coupling advisory jobs into it violates the isolation principle. No APScheduler/Celery/cron is introduced — nothing in the codebase uses them, and two more time checks don't justify a dependency.

### 7.2 Time-based vs event-based — recommendation per phase

| Phase | Trigger | Justification |
|---|---|---|
| Stage E + Phase 0 | **Time** (15:45; conditional 17:30 retry) | Nothing to react to; needs settled EOD data; idempotent batch work |
| Phase 1 | **Time** (09:08:15, hard deadline 09:11) | Anchored to an external timetable (NSE pre-open equilibrium ~09:08); an event source for "pre-open price published" doesn't reliably exist |
| Phase 2 baseline | **Time** (09:18:15 default; 09:21:15 configurable) | Guarantees the feature exists every day; aligned to the 3-min candle grid; timing trade-off analyzed in §4.3 |
| Timeline re-scores | **Time** (every 15 min, 09:18–15:15) | Deterministic only, zero LLM cost; telemetry, never advice (§4.6) |
| Phase 2 re-runs | **Event** (VWAP cross, range break, regime flip, ΔOI shock; debounced, capped) | These are precisely the "morning thesis broke" moments; polling for them on a timer is either laggy or wasteful |
| All phases | **Manual re-run** (UI button → API, rate-limited 1/min, logged `trigger_type=MANUAL`) | Operator escape hatch; replaces any manual *scheduling* UI, per requirements |

### 7.3 Ordering guarantees

- Post-close job runs Stage E strictly before Phase 0 (same task, sequential) so packs always embed current accuracy.
- Pre-open job never blocks, delays, or is awaited by `_fire_select`/`start_runner`. Enforced by: separate task, separate module, and a watchdog assertion in `ai_run_log` if Phase 1 is still running at 09:11 (kill + fallback).
- Phase 2 arms only if the market session actually opened (holiday/halt guard via existing session logic).

---

## 8. UI/UX Proposal

### 8.1 Surfaces

**A. Trade tab ▸ new "AI" view tab.** `app/page.tsx` extends its view union `'dashboard' | 'charts' | 'history' | 'validation'` with `'ai'` — the established in-page tab mechanism (a fifth `navTabs` entry, one conditional block). Contents, top to bottom:

1. **Today's Intelligence card** — the latest prediction per phase: direction arrow + calibrated confidence (with an "uncalibrated" badge until enough history exists), strategy recommendation, entry window, risk line, expandable reasoning with **evidence chips** (each chip = one cited number, e.g., `PCR 1.31 ▲`), and the Phase-2 verdict on Phase 1 (CONFIRMED/REVISED/WITHDRAWN). A prominent `ADVISORY — never auto-executed` pill mirrors the existing PAPER/LIVE pill styling.
2. **Agreement strip** — AI strike recommendation vs Strike Selection Master's actual S1–S5, per-slot ✓/✗ badges. A single guarded action button: **"Use AI strikes"** → confirmation dialog → posts to the *existing* `/api/v1/automation/strike-master/manual` (lands as `source=MANUAL`, identical to a human typing them). This is the only actionable element and it reuses the existing human pathway.
3. **Confidence timeline** — chart of calibrated confidence vs time overlaid on index price (from `ai_session_timeline`), with markers for phase runs, verdicts, and event triggers; conviction decay or persistence is visible at a glance (§4.6).
4. **Scoreboard** — 7/30/90-day direction hit rate, Brier score, calibration bar (predicted-vs-realized by confidence bin), AI-followed vs AI-diverged trade P&L, split by phase and by prompt_version — plus rules-only vs LLM-adjusted accuracy (§2.2) and confidence lead/lag statistics (§4.6).
5. **History table** — one row per prediction with a lifecycle status chip (READY / SUPERSEDED / EVALUATED, §6.5) and outcome coloring; row expand shows the full stored reasoning and the actual market path; `Prediction → Actual → Executed trade → Result` rendered as a compact per-day pipeline.
6. **Run status line** — last post-close/pre-open job status from `ai_run_log`, degraded-mode banners, per-phase manual **Re-run** buttons (the only manual controls; no schedule editing, per requirements).

**B. Settings ▸ "AI" tab** in `TradingSettingsModal` (joins `broker | routing | risk | chart | trading | automation | notifications`), persisting to `data/ai_settings.json` via `GET/PUT /api/v1/ai-intel/settings`, using the established `dirtyRef` + SAVE/RESET pattern:

| Setting | Default | Notes |
|---|---|---|
| Master enable (kill switch) | ON | OFF stops all AI jobs; existing predictions remain visible |
| Enable Phase 1 / Phase 2 | ON / ON | Per-phase toggles as requested |
| Store history / retention days | ON / 180 | Raw-payload compaction horizon |
| Compare AI vs Actual / vs Executed | ON / ON | Stage E feature flags |
| ATM window mode | STATIC | `STATIC` (±10 / ±15 on VIX percentile) \| `ADAPTIVE_EM` (EXPERIMENTAL until the §4.5 adoption gate passes) |
| Window k / min / max | 1.5 / 8 / 25 | Only shown in ADAPTIVE_EM mode |
| Phase-2 baseline time | 09:18 | `09:18` \| `09:21` (§4.3) |
| Phase-2 event re-runs / max per day | ON / 3 | Debounce is fixed, not user-tunable |
| Session timeline re-scores | ON | 15-min deterministic confidence marks (§4.6) |
| Model tier | BALANCED | ECONOMY (Haiku everywhere) \| BALANCED (Sonnet P1, Haiku P2) — see §12 |
| Indices | [NIFTY] | Multi-select; BANKNIFTY/SENSEX gated on M5 |
| Confidence display floor | 0 | Hide recommendations below a calibrated-confidence floor if the user wants fewer, stronger signals |

Additional configuration deliberately **not** exposed: prompt text, temperature, thresholds for event triggers (fixed until M4 data justifies tuning UI), and anything that could couple AI output to execution.

**C. Existing `/ai-analysis` page:** untouched in v1 (it is an isolated TradingView-MCP experiment with hardcoded URLs). Roadmap M6 either folds it into the new section or retires it. The sidebar's mock "AI Assistant" chat and `AITradingChat.tsx` are flagged for retirement to avoid three competing "AI" surfaces confusing the operator.

### 8.2 UX principles

Recommendations always render with: timestamp + phase + trigger type; calibrated confidence *with* its basis; reasoning grounded in visible numbers; and outcome history one tap away. No blinking urgency, no push toward action — the design goal is a **second opinion the operator learns to weigh**, which requires the UI to make the AI's track record impossible to ignore.

---

## 9. Performance Strategy

Budget for the critical window (09:08:15–09:11:00):

| Step | Budget | How it's met |
|---|---|---|
| Read context pack | < 50 ms | Single indexed SQLite read; pack precomputed at 15:45 |
| Indicative open fetch | < 2 s | One HTTP call (NSE pre-open / Fyers quote), cookie session pre-warmed at 09:05 by the scheduler |
| Gap stats vs history | < 10 ms | Arithmetic against pack fields |
| LLM call | 5–20 s | Timeout 20 s, one retry with trimmed context; deadline 09:11 absolute |
| Validate + persist | < 100 ms | Pydantic + one insert |

**Classification of all computation:**

- **Cached / precomputed (Phase 0):** chain snapshot + all chain features, Max Pain, IV + IV-Rank input, volume profile, VWAP history, gap statistics, regime series, self-performance aggregates, TradeKit performance. This is the overwhelming majority of CPU and *all* of the rate-limited fetching.
- **Incremental (Phase 2):** ΔOI vs the 09:15 baseline snapshot rather than re-deriving from scratch; live VWAP/opening-range from the runner's already-flowing candle data (read-only); windowed chain re-fetch rides the existing 30 s cache.
- **Real-time (unavoidable):** indicative open quote (Phase 1), one windowed chain snapshot + index quote (Phase 2).
- **Background opportunities:** 09:05 NSE cookie pre-warm; 17:30 Phase 0 refinement; nightly aggregate refresh so the UI scoreboard never computes on read.

**Non-interference guarantees:** AI REST fetches reuse existing per-model caches and serialization (they queue behind, never preempt, runner fetches); no new WebSocket connections; LLM calls are network-bound `await`s that don't hold the event loop; SQLite writes are short WAL transactions on AI-only tables. The engine adds zero work to the runner's per-bar path.

---

## 10. Risks & Trade-offs

| # | Risk | Severity | Mitigation |
|---|---|---|---|
| R1 | **Automation-bias creep** — operator starts treating advisory output as a signal to always follow, effectively making the AI an unaudited execution layer | High | Calibrated confidence with visible track record; "Use AI strikes" requires explicit confirmation; scoreboard shows followed-vs-diverged P&L honestly; no auto-apply setting exists at any config level |
| R2 | **LLM non-determinism / hallucinated numbers** | Medium (was High) | The LLM no longer owns any decision (§2.2): the hallucination surface is narrative + bounded edits only; the validator rejects out-of-bounds adjustments; temperature 0; evidence claims cross-checked against pack values; on any violation the rules output publishes alone |
| R3 | **NSE public-API fragility** (cookies, throttling, shape changes) for pre-open + chain fallback | Medium | Primary source is Fyers; NSE is fallback; cookie pre-warm; `late_open_mode` degradation path; failures logged to `ai_run_log`, surfaced as UI banner |
| R4 | **IV-Rank cold start** (needs ~1 year of history) | Medium | `ai_iv_history` starts accumulating from day one; VIX-percentile proxy clearly tagged until then; scoreboard splits accuracy by `iv_rank_source` so proxy-era predictions are distinguishable |
| R5 | **Evaluation subtleties** — lookahead bias (scoring with data unavailable at prediction time), survivorship in "followed" classification | Medium | Stage E scores only against post-prediction candles; trade-link classification rules are deterministic and documented; evaluation code is pure-function and unit-tested against synthetic days |
| R6 | **Overnight-data gap** — GIFT Nifty / global cues have no wired source in v1 | Medium | Honest absence: prompt states what it doesn't know; field reserved; adding a source is an M5 line item. Trade-off accepted: a wrong-but-confident overnight narrative is worse than a declared gap |
| R7 | **Prompt overfitting to recent regime** via few-shot learning loop | Medium | Prompt changes are versioned + accuracy-segmented (§6.3); few-shot examples drawn from a *stratified* sample (hits and misses across regimes), not just recent wins; M6 gate requires ≥ 60 scored sessions before any learning-loop automation |
| R8 | **Expiry-day distribution shift** — open behavior differs on expiries | Low-Med | Expiry flag is a first-class pack field; scoreboard segments by expiry/non-expiry; window rule expands per §4.5 |
| R9 | **SQLite contention** with runner writes | Low | WAL mode, AI-only tables, short transactions, low frequency; measured in M1 acceptance tests |
| R10 | **Scope creep into execution** (future "just auto-apply when confidence > X" request) | High (governance) | This document records the boundary as a design invariant; any breach requires a new design review, the import-boundary lint makes it mechanically visible |
| R11 | **Maintainability of prompts** as silent behavior carriers | Medium | Prompts live in versioned files with changelogs; golden-set regression (replay 20 stored context packs through a new prompt, diff structured outputs) before any prompt version ships |
| R12 | **Cost drift** if phases/indices/re-runs multiply | Low | Hard caps (re-runs ≤ 3/day), per-day token budget logged in `ai_run_log`, ECONOMY model tier available; timeline re-scores are LLM-free by design |
| R13 | **Rules-engine miscalibration** — hand-set weights and matrices encode designer bias and can silently rot | Medium | Rule parameters are versioned config (like prompts) with changelogs; Stage E tracks rules-only accuracy separately from published accuracy; golden-set regression replays stored packs before any parameter change ships; M6 may fit weights on accumulated labels |

**Principal trade-offs accepted:** in-process over microservice (simplicity over isolation — acceptable because the process already hosts the far more critical runner, and the AI adds no per-bar load); LLM reasoning over trained ML model (explainability + zero cold start over statistical rigor — revisit at M6 when labeled data exists); windowed chain over full chain (cheap, justified, with the max-pain exception); deferred breadth/sector inputs (honesty over feature completeness).

---

## 11. Alternative Designs Considered

**A. Pure-ML classifier (LightGBM/logistic) instead of LLM reasoning.**
Pros: deterministic, cheap, fast, statistically evaluable. Cons: needs hundreds of labeled sessions before it beats coin-flip (cold start ≈ 1+ year), delivers no human-readable reasoning (a stated requirement), and freezes the feature set early. **Verdict:** rejected for v1; *planned as an M6 hybrid* — once Stage E has accumulated a labeled corpus, a small model's probability can become one more input the LLM must reconcile, and eventually the calibration layer of record.

**B. LLM-only (let the model fetch/interpret raw data via tools).**
Pros: minimal code. Cons: non-reproducible, unauditable, hallucination-prone, slow and expensive in the 09:08 window, and unverifiable numbers. **Verdict:** rejected outright; violates R2 and the explainability requirement.

**C. Two phases only (merge Phase 1 into Phase 2 at ~09:20).**
Pros: one fewer scheduled job; more data before speaking. Cons: abandons the stated goal of catching the 09:15 opening opportunity — the pre-open equilibrium price plus overnight gap is real, tradeable information that expires at 09:15. **Verdict:** rejected; the phase split matches two genuinely different information sets.

**D. Four+ runtime phases (add midday/afternoon advisories).**
Pros: continuous coverage. Cons: multiplies evaluation surface and prompt-tuning burden before the core loop is validated; TradeKit's strategy edge is opening-centric; event-driven re-runs already handle thesis breaks. **Verdict:** deferred, reconsider after M4 with accuracy data. *(This is also the answer to "are three phases optimal?": three runtime information-epochs are right; the fourth necessary stage is Evaluation, not another advisory.)*

**E. Separate SQLite file (or Postgres) for AI data.**
Pros: zero contention risk, easy wipe. Cons: Stage E requires joins against `trades`/`candles`; cross-file joins in SQLite are awkward (`ATTACH` in every connection helper) and Postgres introduces the project's first server dependency for ~40 rows/day. **Verdict:** rejected; same DB, separate module, following `live_models.py` precedent.

**F. Extend `auto_schedule.py` instead of a new scheduler.**
Pros: one scheduler. Cons: entangles advisory code with the module that *starts the trading engine* — the worst possible coupling under this design's safety rules. **Verdict:** rejected; sibling module with the same proven pattern.

**G. Fixed ATM±N windows with VIX switch (the original proposal).**
**Adopted as the v1 default** (revised at design review): predictable, zero validation risk, and good enough for NIFTY. The expected-move rule runs in shadow with logged coverage metrics and an explicit adoption gate (§4.5) — its per-index self-adaptation remains the reason to keep measuring it ahead of the multi-index milestone.

**H. WebSocket/SSE push of AI results to the UI.**
Pros: instant updates. Cons: the entire frontend is snapshot-polling by explicit project rule ("snapshot-only frontend" in shared-context.md); AI results change a handful of times per day. **Verdict:** rejected; 5 s polling of a tiny JSON endpoint matches house style.

**I. LLM-owned decision synthesis (v1.0 of this document).**
Pros: fewer rules to author; maximal flexibility. Cons: decisions only partially reproducible; the fallback path diverges from the primary path; the hallucination surface includes direction and strikes; component-wise evaluation ("do the rules work? does the LLM add value?") is impossible. **Verdict:** superseded at design review by the rules-decide / LLM-explains split (§2.2). Recorded because the delta matters: the LLM's remaining authority is deliberately conservative-only (lower confidence, veto to NO_TRADE, re-rank candidates).

---

## 12. Final Recommendation (incl. AI architecture specifics)

Adopt the architecture as specified: **in-process advisory package; rules-decide/LLM-explains intelligence; four stages (E/0/1/2); static ATM window with gated adaptive shadow; explicit prediction lifecycle; session confidence timeline; `ai_models.py` storage; sibling scheduler; Trade-tab AI view**. Specific AI-layer recommendations:

1. **Models:** Phase 1 — **Claude Sonnet** (best reasoning-per-second in a hard 20 s budget); Phase 2 — **Claude Haiku** (updates against an existing thesis are a cheaper task); Phase 0 optional narrative — Haiku. An ECONOMY tier (Haiku everywhere) is a settings toggle. Model strings are config, never code.
2. **Prompting strategy:** system prompt = review-and-narrate doctrine — the LLM receives the rules engine's decision plus the full feature pack; its job is bounded review and explanation ("cite every number you use, never invent one; you may lower confidence, veto to NO_TRADE, or re-rank the given candidates — nothing else"). User message = structured JSON; few-shot = 2–3 *stratified* historical examples (hit + miss) once available. Prompts are versioned files; every prediction stamps `prompt_version`.
3. **Memory:** no vector store, no chat memory. "Memory" = the context pack's self-performance section (rolling aggregates + notable recent misses in ≤ 1 KB). This is deliberate: compact, auditable, and immune to context-window drift.
4. **Context-window management:** pack capped ≤ ~15 KB (≈ 4K tokens), total Phase-1 prompt ≤ ~8K tokens. The retry path trims to a "core pack" (direction-critical features only) to cut latency ~40%.
5. **Cost:** NIFTY-only ≈ 2–6 calls/day ≈ **< US$10/month**; three indices ≈ linear. A per-day token budget is logged; breach → ECONOMY tier auto-downshift + banner.
6. **Explainability:** dual-channel — `reasoning` (prose citing numbers) + `evidence` (machine-checkable claim→input map, validated against the pack before persisting). Full request/response stored 180 days.
7. **Confidence scoring:** LLM emits raw 0–1; a deterministic calibration layer maps raw→calibrated via binned reliability over the trailing 60 scored sessions (isotonic once n ≥ 60; simple 5-bin before that; `UNCALIBRATED` badge below n = 30). Brier score is the headline calibration metric on the scoreboard.
8. **Failure handling (simplified by the rules-first split):** 20 s timeout → one trimmed retry → publish the rules output as-is with template text (`degraded: true`, muted UI styling) — the fallback is the *same* decision path, minus prose. Circuit breaker: 3 consecutive LLM failures → auto-disable LLM calls (rules-only mode) + `ai_run_log` + UI banner; manual re-enable. **No failure mode touches the trading pipeline** — the worst case is rules-only advice or none, which is safe.

**Safety invariants (restated as testable statements):**
- No module under `app/ai_intel/` imports execution, live-adapter, or runner-mutation code (lint-enforced).
- No AI code path can create/modify rows in `trades`, `strike_selection_master`, `strategy_state`, or any live-order table.
- `auto_schedule` behavior is bit-identical with AI enabled or disabled.
- Every recommendation renders with the ADVISORY pill; the only action button routes through the existing human MANUAL pathway with confirmation.
- Master kill switch halts all AI jobs within one scheduler tick (≤ 20 s).
- The LLM's authority is bounded and validator-enforced: it can never flip direction, raise confidence, or introduce strikes/strategies outside the rules engine's candidates (§2.2); violations are discarded and the rules output publishes alone.
- No `ai_session_timeline` event can trigger any action; re-runs are governed solely by the debounced §4.3 triggers.

**Multi-index scalability:** every table is keyed by `index_name`; packs/predictions/windows/costs scale linearly; the expected-move window self-adapts per index; per-index strike-step/lot parameters extend the existing `auto_strike_routes` conventions. SENSEX notes: BSE symbols via Fyers, different expiry weekday and holiday calendar — both already representable (`exchange_holidays.py`). Ship NIFTY-only through M4; unlock others in M5 behind the settings multi-select.

---

## 13. Phased Implementation Roadmap (planning only)

| Milestone | Scope | Key acceptance criteria | Size |
|---|---|---|---|
| **M0 — Foundations** | `db/ai_models.py` schema + DAOs; prediction lifecycle state machine + transition validator; `data/ai_settings.json` + settings API; `ai_intel/` package skeleton with import-boundary lint; `ai_run_log` | Schema applies idempotently on a copy of prod DB; transition validator rejects every illegal move in unit tests; boundary lint fails a deliberate bad import; zero behavior change elsewhere | S |
| **M1 — Phase 0 + Stage E core** | Context-pack builder (chain features, Max Pain, IV + `ai_iv_history`, price features, regime reuse); static window + shadow expected-move window with coverage logging; post-close job in new scheduler; Stage E scoring vs candles (no trade-links yet) | Pack builds < 60 s NIFTY; both windows + coverage metrics logged daily; static rule unit-tested incl. expiry; Stage E reproduces hand-computed scores on 5 synthetic days; runner metrics unchanged with job running | M |
| **M2 — Phase 1** | Decision rules engine (direction score, strategy matrix, strike candidates); pre-open job; indicative-open fetch chain + `late_open_mode`; LLM review client (bounded-edit validation, timeout/retry); prompt p1@v1; prediction persistence with lifecycle transitions | Dry-run 10 consecutive sessions: READY prediction persisted by 09:11 every day incl. one forced-failure day (rules-only publish); rules-only mode yields a complete recommendation with the LLM disabled; `_fire_select` timing unaffected (log-verified) | M |
| **M3 — UI v1** | Trade-tab `ai` view (Today card, history table, run status, manual re-run); Settings AI tab; `/api/v1/ai-intel/*` routes through existing rewrite proxy | Renders full lifecycle incl. degraded states; settings round-trip with dirtyRef pattern; no hardcoded backend URLs | M |
| **M4 — Phase 2 + Evaluation completion** | Baseline 09:18 run (09:21 configurable) + event triggers (debounced, capped); Phase-1 verdict + supersession logic; session timeline + 15-min re-scores + confidence-evolution chart; trade-link classification; scoreboard + calibration layer; window adoption-gate report; Prediction→Actual→Executed→Result report | Event triggers fire correctly on replayed historical ticks; timeline lead/lag stats computed; calibration activates at n≥30 with badge transitions; followed/diverged P&L matches manual audit on 10 sessions; accuracy segmented 09:18 vs 09:21 baselines | L |
| **M5 — Multi-index + data enrichment** | BANKNIFTY (then SENSEX) enablement; breadth/advance-decline + sector-leadership features; optional GIFT-Nifty/overnight source; per-index window params | Per-index packs + predictions with correct steps/expiries; Phase-2 latency budget holds with breadth fetches; costs within budget cap | M |
| **M6 — Learning loop + consolidation** | Stratified few-shot injection from outcomes; golden-set prompt regression harness; optional ML hybrid input (Alt A); reconcile/retire legacy `/ai-analysis` page + mock chat surfaces | Gate: ≥ 60 scored sessions; new prompt versions pass golden-set diff; measurable calibration improvement documented before/after | M-L |

Sequencing rationale: value ships at M2 (a daily pre-open read grounded in real prep), the credibility loop closes at M4 (you can *see* whether to trust it), and everything speculative (breadth, learning automation, ML) waits until the measurement machinery exists to judge it.

---

## Appendix A — Requirement-to-design traceability

| Requirement (from brief) | Section |
|---|---|
| Advisory only, execution untouched | §1, §2.1, §12 safety invariants |
| Phase 0 prep incl. listed data items | §4.1 |
| ATM-window evaluation + adaptive recommendation | §4.5, §11-G |
| Phase 1 (09:08–09:10, consume pre-open price) | §4.2 |
| Phase 2 trigger evaluation | §4.3, §7.2 |
| Storage: schema, versioning, retention, performance | §6 |
| Prediction/actual/executed/P&L tracking | §4.0, §6.2, §8.1-A3/A4 |
| AI-vs-Reality reporting | §8.1 (Scoreboard, History pipeline) |
| UI: Trade-tab AI section + configuration panel | §8 |
| Auto scheduling + manual re-run only | §7, §8.1-A5 |
| Time vs event trigger recommendation | §7.2 |
| Performance / precompute strategy | §9 |
| Models, prompting, memory, context, cost, explainability, confidence, failure | §12 |
| Safety guarantees | §2.1, §10-R1/R10, §12 |
| Challenge assumptions + alternatives | §4.4, §4.5, §10, §11 |
| Multi-index scalability | §11-G, §12, §13-M5 |
| Roadmap, no code | §13 |
| Prediction lifecycle (review point 1) | §6.5, §6.2, §13-M0 |
| ATM window validation gate (review point 2) | §4.5, §11-G, §13-M1/M4 |
| Phase-2 timing 09:18 vs 09:21 (review point 3) | §4.3, §13-M4 |
| Deterministic decision ownership (review point 4) | §2.2, §4.2, §11-I, §12 |
| Confidence evolution tracking (review point 5) | §4.6, §6.2, §8.1-A3 |

## Appendix B — v1.1 revision log (design-review response)

| Review point | Disposition | Where |
|---|---|---|
| 1. Prediction lifecycle missing | **Added.** Explicit state machine (CREATED → READY → SUPERSEDED → EVALUATED → ARCHIVED, plus FAILED), transition validator mirroring the `live_models.py` precedent, transition audit table, supersession semantics incl. Phase-2 verdicts. Superseded rows are still scored so misses can't be hidden by re-running | §6.5, §6.2 |
| 2. Adaptive ATM window unvalidated | **Accepted — simplified.** Static ±10 / ±15-on-VIX-percentile is the v1 default; the expected-move rule is demoted to a shadow computation with daily coverage metrics and a ≥60-session adoption gate before it can become default | §4.5, §11-G |
| 3. Phase-2 timing: 09:18 vs 09:21 | **Evaluated — moved to 09:18:15 default** (configurable {09:18, 09:21}). One closed candle suffices to confirm/deny the Phase-1 thesis while ~12 min of the opening window remain; single-candle noise is mitigated by rules-engine confidence caps and event-driven self-correction; M4 measures both timings before the default is finalized | §4.3, §13-M4 |
| 4. LLM owns too much decision logic | **Accepted — inverted.** A new deterministic Decision Rules Engine owns direction, strategy, strikes, entry window, and invalidation levels; LLM authority is bounded to lower-confidence / veto-to-NO_TRADE / re-rank plus narrative; rules-only vs published accuracy is tracked separately so the LLM's added value is measurable | §2.2, §4.2, §11-I, §12 |
| 5. Confidence evolution missing | **Added.** `ai_session_timeline` with 15-minute deterministic re-scores (zero LLM cost), event/verdict marks, a confidence-vs-price chart in the UI, and Stage E lead/lag scoring of whether confidence decay anticipates adverse moves | §4.6, §6.2, §8.1-A3 |

Review verdicts on architecture, separation of concerns, safety, scheduler, evaluation stage, UI, and storage required no structural change; those sections received only consistency updates where the five revisions touched them.

## Appendix C — v1.2 revision log (PR-1 implementation corrections)

Four §6 corrections found while implementing PR-1 against the real schema. All are
storage-layer only: no architectural, safety, or behavioral decision changed.

| # | Finding | Disposition | Where |
|---|---|---|---|
| 1 | **`ai_predictions` declared `status TEXT` twice** — once in its documented §6.5 lifecycle position, once again in the trailing `latency_ms INTEGER, status TEXT, created_at TEXT` line. SQLite rejects this outright (`duplicate column name: status`), so the table as specified could never be created. Taking §6.2 "verbatim", as the execution plan instructs, produced a non-creating table | **Fixed.** The trailing duplicate is removed; the lifecycle `status` keeps its §6.5 position. The implemented column list is pinned by `tests/test_ai_models.py::test_predictions_columns_match_design_6_2`, so this defect cannot silently return | §6.2 |
| 2 | **No uniqueness constraint on `ai_predictions`**, yet §7.3/§9 depend on re-runs being idempotent across a restart. Idempotency was convention-only, enforced by nothing | **Fixed — operator-approved addition.** `UNIQUE(trading_date, index_name, phase, run_seq)`. A double-fire now fails loudly (`IntegrityError`) instead of publishing a duplicate standing call | §6.2 |
| 3 | **`FK` annotations would have been inert.** `PRAGMA foreign_keys` is never enabled in this codebase, so `REFERENCES` clauses are parsed and then silently unenforced — implying a guarantee that does not exist | **Clarified, not changed.** Logical FKs ship as plain columns + index, matching the `live_schema.py` precedent. Convention now documented inline | §6.2 note |
| 4 | **§6.4's hot-read index key was wrong for its own query.** It specified `(is_latest, index_name)` partial, but `/today` filters index *and* phase; `is_latest` is already the partial predicate, so leading with it wastes the key | **Fixed.** Partial `(index_name, phase) WHERE is_latest = 1` | §6.4 |

Notes: §6.1's placement decision, §6.5's state machine, and the retention policy
were implemented exactly as v1.1 specifies and required no correction. The one
sanctioned wiring divergence — `apply_ai_schema()` invoked from the `main.py`
lifespan rather than from FROZEN `db/database.py` where `apply_live_schema()`
lives — was already anticipated by §6.1 and is implemented via the fail-open
`_startup_step` wrapper so a failed AI schema can never block trading startup.

---

*End of design document (v1.2). v1.1 was the sole deliverable of the design phase;
v1.2 adds only the §6 storage corrections found while implementing PR-1 against
the real database.*
