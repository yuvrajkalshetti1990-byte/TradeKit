# Implementation Plan — Premium Forecast Builder + AI Decision Engine

**Status:** v1.1 — UPDATED PER REVIEW, awaiting final sign-off. No implementation until approved.
**Review decisions applied:** Q1 friendly names only in the Final Recommendation panel (no enums, no legacy posture names there); Q2 five-strategy universe (SELL_STRANGLE_LIGHT excluded); Q3 **forecast re-anchored to the opening ATM** from the 09:08 auto-strike automation (§3.2a); Q4 no placeholder signals. **Additional:** internal `DecisionScore` computation model introduced between the engine and `AIRecommendationResult` (§2, §4.0); full component-level confidence display is a hard output requirement (§5-UI).
**Baseline:** current `main` (PR #140, `ai_intel` package). Reference architecture: `docs/AI_MARKET_INTELLIGENCE_ENGINE_DESIGN.md`.
**Branch strategy:** new branch `feature/ai-decision-engine` off `main` after PR #141 merges.
**Hard rules from the brief:** no LLM anywhere in this feature; fully deterministic; every displayed value traceable to a calculation; Premium Forecast never recommends; the Decision Engine is the only producer of the final recommendation; existing APIs/UI/tests stay compatible.

---

## 0. Current state (verified against the tree, not assumed)

- The "Market Analysis (Existing Engine)" of the brief = `app/ai_intel/rules/direction_rules.py::decide()` (L176) consuming the Context Pack (`ai_context_packs` table, `pack@1` schema) — producing direction ∈ {UP,DOWN,FLAT,NO_TRADE}, `confidence_raw = clamp(0.5+|score|/2, 0.5, 0.95)`, components {maxPainPull, pcrSignal, regimeSignal}, posture, strikes, entry window, invalidation. Persisted in `ai_predictions`; calibrated via `calibration.py`; factors via `llm/narrative.py::build_direction_factors` (PR-140).
- **`MarketAnalysisResult` does not exist as a named type** — zero grep hits. §2 formalizes it as an adapter over the existing dict (no producer changes).
- **No premium forecasting exists**; the current design explicitly disclaims price prediction (phases.py docstring). This feature *adds* premium forecasting as a new, separate analytical model — the existing non-goal note gets updated to delegate to it.
- **Greeks:** only `calc_delta` (call N(d1), L715), `bs_call_price` (L725), `calc_implied_volatility` (Newton, L735) exist in `indicator_model.py` (high-risk file — will NOT be edited). **No gamma/theta/vega anywhere.**
- **Pack has:** spot, atmStrike, atmIv (CE/PE/mean), atmDelta, atmStraddlePrice, daysToExpiry, gapHistory(20d), prevDay OHLC/VWAP, ATR(14), ivRank(+source), volume profile, regime labels, data-quality flags. **Pack lacks:** per-strike premium ladder, gamma/theta/vega — the forecast computes Greeks on the fly from pack inputs; **no pack schema change needed** (stays `pack@1`).
- Strategy universe today = 4 postures (`strategy_matrix.py`): short-straddle, directional CE, directional PE, stay-out. The brief's example output ("BUY STRADDLE") requires a **long-straddle** strategy that does not exist — added in the Decision Engine's universe (§4.1), *without touching* `strategy_matrix.py` (it keeps feeding the legacy `strategy_rec` field unchanged).
- Signals claimed in the brief but absent in reality: **Breadth** and **Historical Pattern** — out of scope here (consistent with design-doc M5 deferral); the Decision Engine consumes what exists.
- LLM path exists but is bounded and optional. **This feature will be entirely outside the LLM path**: the LLM may still narrate the legacy direction fields, but it can never read from or write to `PremiumForecastResult`/`AIRecommendationResult` (enforced by construction + test).

---

## 1. Architecture (reuse, don't redesign)

```
ai_context_packs (pack@1, existing)
        │
        ├────────────────────────────┐
        ▼                            ▼
 rules/direction_rules.decide()   forecast/premium_forecast.py   [NEW]
 (existing, UNTOUCHED)            build_premium_forecast()
        │                            │
        ▼                            ▼
 MarketAnalysisResult  [NEW typed adapter over existing dict]
        │                     PremiumForecastResult [NEW]
        └──────────────┬─────────────┘
                       ▼
        decision/decision_engine.py  [NEW]  compute_decision_score()
                       │
                       ▼
              DecisionScore [NEW — internal computation model]
                       │
                       ▼  AIRecommendationResult.from_decision_score(...)
            AIRecommendationResult [NEW — presentation/serialization model]
                       │
        persisted additively on ai_predictions
        (premium_forecast_json, decision_json — nullable, factors_json precedent)
                       │
        /api/v1/ai-intel/today (additive keys) → AiTodayCard FINAL RECOMMENDATION panel
```

Runs inside the existing Phase 1 and Phase 2 pipelines (`phases.py`), after `decide()`, before persistence. No new scheduler entries, no new tables, no changes to `direction_rules.py`, `strategy_matrix.py`, `context_builder.py`, `calibration.py`, or the LLM stack.

New package layout:

```
app/ai_intel/
├── contracts.py                 [NEW] the 3 typed results + adapters (frozen dataclasses)
├── forecast/
│   ├── __init__.py              [NEW]
│   ├── greeks.py                [NEW] BS gamma/theta/vega (+delta/price re-exported)
│   └── premium_forecast.py      [NEW] build_premium_forecast(pack, indicative_open) → PremiumForecastResult
└── decision/
    ├── __init__.py              [NEW]
    └── decision_engine.py       [NEW] decide_recommendation(ma, pf, params) → AIRecommendationResult
```

---

## 2. Data contracts (`app/ai_intel/contracts.py`)

All three are frozen dataclasses with `to_dict()`/`from_dict()`; serialized camelCase like the rest of the API.

**`MarketAnalysisResult`** — a *formalization*, not a new computation. Built by `MarketAnalysisResult.from_rules_output(rules_output, calibrated_confidence, factors)`:

| Field | Type | Source (existing) |
|---|---|---|
| direction | str UP/DOWN/FLAT/NO_TRADE | `rules_output["direction"]` |
| confidence | float 0–1 | calibrated confidence when available, else `confidence_raw` |
| confidence_source | str | calibration_source |
| direction_score | float −1..1 | `rules_output["direction_score"]` |
| components | dict | maxPainPull/pcrSignal/regimeSignal |
| iv_state | str | `rules_output["iv_state"]` |
| legacy_posture | str | `rules_output["strategy_rec"]` (kept for continuity/telemetry; NOT the final rec) |
| factors | list[dict] | PR-140 factors checklist |
| entry_window, invalidation_level | str, float\|None | existing fields |

**`PremiumForecastResult`** (exactly the brief's fields + traceability):

| Field | Type |
|---|---|
| expected_spot_open | float |
| spot_source | "PREOPEN_INDICATIVE" \| "GAP_MODEL" |
| expected_ce_premium / expected_pe_premium / expected_combined_premium | float (ATM, nearest expiry) |
| reference_combined_premium | float (pack `atmStraddlePrice`) |
| premium_change_pts / premium_change_pct | float |
| premium_outlook | "EXPANSION" \| "CONTRACTION" \| "NEUTRAL" |
| forecast_confidence | float 0–1 |
| drivers | dict: {gap_pts, delta_effect_pts, gamma_effect_pts, theta_effect_pts, vega_effect_pts, iv_used_ce, iv_used_pe, dte_used} |
| confidence_components | dict (each term of §3.4 — full traceability) |
| data_flags | list[str] (e.g. IV_RANK_PROXY, GAP_MODEL_FALLBACK, EXPIRY_DAY) |

Contains **no** strategy/BUY/SELL field — unrepresentable by construction, per the brief.

**`DecisionScore`** — internal computation model (review-required). The Decision Engine's *only* return type; pure numbers, no labels/bands/display strings:

| Field | Type |
|---|---|
| strategy_scores | dict[strategy → {total, dir_fit, prem_fit, agreement_term, risk_penalty}] — every strategy, every term |
| winner | strategy enum |
| agreement_score | float 0–1 (raw, pre-banding) |
| suitability_score | float 0–1 (winner's regime×strategy score) |
| risk_score | float 0–1 + triggered_risk_factors list |
| confidence_components | dict: {ma_confidence, pf_confidence, weighted_base, agreement_multiplier, suitability_multiplier, final} — every term of §4.4, in order |
| params_version | "decision@1" |

**`AIRecommendationResult`** — presentation/serialization model, built exclusively by `AIRecommendationResult.from_decision_score(ds, ma, pf)`: applies display names, bands (HIGH/MEDIUM/LOW), the Derived-From block, decision/risk factor labels, and the reason template. It performs **no computation** — every number is copied from `DecisionScore`/inputs, and it embeds the full `DecisionScore` as an `audit` sub-object so the persisted JSON is self-auditing:

| Field | Type |
|---|---|
| strategy | enum (§4.1) |
| decision_confidence | float 0–1 + band ("HIGH" ≥0.75 / "MEDIUM" ≥0.55 / "LOW") |
| derived_from | dict: {market_analysis_confidence, premium_forecast_confidence, model_agreement, risk_assessment, strategy_suitability} |
| agreement_level | "HIGH" \| "MEDIUM" \| "LOW" + agreement_score float |
| scores | dict[strategy → score] (every evaluated strategy, ranked — full audit trail) |
| decision_factors | list[dict] {label, verdict, displayValue, contribution} |
| risk_factors | list[dict] {label, severity, detail} |
| reason | str — deterministic template, e.g. "BUY STRADDLE achieved the highest deterministic score (0.71) after evaluating 6 strategies using Market Analysis (82%) and Premium Forecast (76%)." |
| params_version | str ("decision@1") — every number reproducible from params + inputs |

---

## 3. Premium Forecast Builder — the math (all deterministic)

Runs per phase with pack + (Phase 1/2 only) live indicative/actual spot. **Never recommends.**

### 3.1 Expected Spot Open
- Phase 1/2 with indicative open available → `expected_spot_open = indicative_open` (source PREOPEN_INDICATIVE; at Phase 2 it is the actual open).
- Fallback / Phase 0 preview → `expected_spot_open = prev_close + median(gapHistory.gapPts)` (source GAP_MODEL, flag GAP_MODEL_FALLBACK). Median not mean — robust to outlier gap days; both derivable from the stored 20-day gapHistory.

### 3.2a Anchor strike — the OPENING ATM (review-required change)
The forecast anchors to the ATM **actually being traded at the open**, not the pack's evening ATM. Resolution chain (deterministic, first hit wins, source recorded in `data_flags`):

1. **Strike Selection Master** — the existing 09:08 automation (`auto_schedule` → `strike_selection_master`, source `AUTO_0908_LIVE_QUOTE`) already computes S1–S5 from live quotes at 09:08:00; Phase 1 runs at 09:08:15. Read the day's ATM (S3) via the read-only `strike_selection_master.get_current` — the same pathway the existing agreement strip uses. Source flag `ATM_FROM_STRIKE_MASTER`.
2. **Derived from indicative open** — if the master row is absent/stale (holiday edge, automation off): `atm = _nearest_step_half_up(indicative_open)` reusing the exact ladder math from `auto_strike_routes` (no reimplementation). Flag `ATM_DERIVED_FROM_PREOPEN`.
3. **Pack ATM fallback** — if no indicative open either (late_open_mode): evening ATM with flag `ATM_STALE_EVENING`.

**IV at the opening ATM:** the pack stores IV for the evening ATM. When the opening ATM differs (gap day), v1 reuses the pack's `atmIv` for the new strike with flag `ATM_SHIFTED_IV_APPROX` — a documented approximation (IV smile across one or two 50-pt steps is small; a live 09:08 chain read for exact smile IV is deferred to v2 to keep the pre-open window I/O-free beyond what already runs). Phase 2 re-forecasts use the same anchor with the actual open.

### 3.2 Expected premiums — full Black–Scholes repricing (not Taylor)
Reprice the **opening-ATM** CE and PE with existing conventions (rate 0.07, t = days/365 — same constants as `indicator_model.py`, imported not duplicated where possible):

```
t_new  = max(dte_at_forecast_time, 2h floor)/365     # intraday decay to ~09:15
ce_exp = bs_call_price(expected_spot_open, opening_atm_strike, t_new, iv_ce/100, 0.07)
pe_exp = put via parity: ce_exp − expected_spot_open + atm_strike·e^(−r·t_new)
combined_exp = ce_exp + pe_exp
premium_change_pts = combined_exp − atmStraddlePrice(pack)
```
IV inputs = pack `atmIv.ceIv/peIv` unchanged (no IV forecast in v1 — vega driver reports sensitivity, not a prediction; honest and simpler). Expiry day: t floored at 2 trading hours, flag EXPIRY_DAY.

### 3.3 Drivers — first-order attribution of the SAME change (explainability layer)
Taylor decomposition reported alongside (components won't sum exactly to the full repricing — the residual is shown too, keeping every number honest):
`gap_pts = expected_spot_open − prev_close`; `delta_effect = (Δce+Δpe)·gap` (straddle delta ≈ small); `gamma_effect = Γ·gap²·spot-scaled`; `theta_effect = Θ_combined·Δt`; `vega_effect = 0` in v1 (no IV change assumed; vega per 1% IV still reported as sensitivity). Requires **new** closed-form `greeks.py`: gamma, theta, vega (textbook BS; ~60 lines; unit-tested against known values). `indicator_model.py` untouched.

### 3.4 Forecast Confidence — computed, never hardcoded
```
forecast_confidence = clamp( w_spot·C_spot + w_iv·C_iv + w_data·C_data + w_hist·C_hist , 0.30, 0.95 )
```
- `C_spot`: 1.0 if PREOPEN_INDICATIVE; else `1 − min(1, σ(gapHistory.gapPts)/maxPainNormalizerPts)` — gap-model trust falls with historical gap volatility.
- `C_iv`: 1.0 if ivRank.source==HISTORY, 0.6 if VIX_PROXY, 0.4 if IV missing (flagged).
- `C_data`: `1 − 0.15·len(pack.dataQuality.missingComponents)` floored at 0.4.
- `C_hist`: forecast self-accuracy once ≥20 scored forecasts exist (Stage E extension, §6); before that, the neutral prior 0.7 **flagged UNCALIBRATED_FORECAST** (mirrors the existing calibration-ladder pattern — a disclosed prior, not an arbitrary constant).
- Weights `w_* = 0.4/0.25/0.2/0.15` live in `ai_rule_params.json` under `"forecast@1"` — versioned config like the existing direction weights, stamped on every result.

### 3.5 Outlook
`EXPANSION if premium_change_pct ≥ +expansionThresholdPct (default 2.0); CONTRACTION if ≤ −2.0; else NEUTRAL` — thresholds in `forecast@1` params.

---

## 4. AI Decision Engine — deterministic selection

### 4.0 Two-step flow (review-required)
```
compute_decision_score(ma: MarketAnalysisResult, pf: PremiumForecastResult, params) -> DecisionScore
AIRecommendationResult.from_decision_score(ds, ma, pf) -> AIRecommendationResult
```
All computation (§4.2–§4.5) lives in step 1 and lands in `DecisionScore`; step 2 only labels, bands, and formats. This separation makes the math unit-testable without any presentation concerns, and makes every displayed value a verbatim copy of an audited number.

### 4.1 Strategy universe (v1 — five, APPROVED)
`BUY_STRADDLE`, `SELL_STRADDLE`, `BUY_CE`, `BUY_PE`, `NO_TRADE`. `SELL_STRANGLE_LIGHT` excluded from v1 per review. UI display names are the friendly forms only ("BUY STRADDLE", "SELL STRADDLE", "BUY CE", "BUY PE", "NO TRADE") — **internal enums and legacy posture names never appear in the Final Recommendation panel**. Legacy `strategy_rec` (posture) continues to be produced and persisted unchanged for backward compatibility and remains visible only where it appears today (history/API), not in the new panel.

### 4.2 Per-strategy score — one formula, every term traceable
```
score(s) = w_dir·DirFit(s) + w_prem·PremFit(s) + w_agree·AgreementScore − w_risk·RiskPenalty(s)
weights (decision@1 defaults): 0.35 / 0.30 / 0.20 / 0.15
```
- `DirFit(s)` ∈ [−1,1] = direction-fit matrix × `ma.confidence` (e.g. BUY_CE×UP=+1, BUY_CE×DOWN=−1, straddles×FLAT=+0.6, straddles×UP/DOWN=+0.2, NO_TRADE row = 0 baseline).
- `PremFit(s)` ∈ [−1,1] = outlook-fit matrix × `pf.forecast_confidence` (BUY_STRADDLE×EXPANSION=+1, ×CONTRACTION=−1; SELL_STRADDLE mirrored; directional legs ×EXPANSION=+0.5 …). Both matrices live in `decision@1` params — reviewable numbers, not code constants.
- `AgreementScore` ∈ [0,1] (§4.3).
- `RiskPenalty(s)` ∈ [0,1] = Σ of triggered risk factors (§4.5) each with a per-strategy sensitivity from params (e.g. EXPIRY_DAY penalizes SELL_STRADDLE 0.3 but BUY_STRADDLE 0.1).
- `NO_TRADE` gets a floor score `noTradeFloor` (default 0.25): a recommendation must *beat doing nothing* — this is what makes low-confidence days resolve to NO_TRADE deterministically rather than by a hardcoded override.

Winner = argmax; full ranked `scores` dict persisted.

### 4.3 Model Agreement — defined, not vibes
Each model implies a premium-direction stance: MA implies EXPANSION if direction ∈ {UP,DOWN} with confidence ≥ 0.6 (a confident directional move expands straddle value), NEUTRAL-to-CONTRACTION for FLAT. PF states its outlook directly.
`agreement_score = 1 − 0.5·|stance_MA − stance_PF|` on a {−1,0,+1} stance scale, then scaled by `min(ma.confidence, pf.forecast_confidence)/max(...)` (confidence proximity). Bands: HIGH ≥ 0.75, MEDIUM ≥ 0.5, LOW below.

### 4.4 Decision Confidence — derived, with the brief's example reproducible
```
decision_confidence = clamp( (w_ma·conf_MA + w_pf·conf_PF) · M_agree · M_suit , 0.05, 0.95 )
w_ma=0.55, w_pf=0.45 (decision@1); M_agree ∈ {1.05 HIGH, 1.0 MEDIUM, 0.85 LOW}; M_suit = 0.9+0.2·SuitabilityScore(winner)
```
Worked example (matches the brief's expected outcome): conf_MA=0.82, conf_PF=0.76 → base 0.793; HIGH agreement ×1.05 = 0.833; suitability HIGH (Suit=0.5 → ×1.0) → **0.83 → "83% (HIGH)"**. Every displayed line of "Derived From" is one of these terms.

### 4.5 Risk Assessment & Strategy Suitability
- Risk factors (each deterministic, each listed with its trigger): EXPIRY_DAY (dte≤1), IV_EXTREME (ivRank ≥85 or ≤10), GAP_OUTSIZED (|gap| > 1.5·ATR), DATA_DEGRADED (missingComponents>1 or GAP_MODEL_FALLBACK), FORECAST_UNCALIBRATED, WIDE_INVALIDATION (invalidation distance > 1·ATR). Overall band: LOW 0 triggers / MEDIUM 1–2 / HIGH ≥3 — displayed as "Risk Assessment".
- `SuitabilityScore(s)` ∈ [0,1] = regime×strategy matrix (`decision@1`): e.g. SELL_STRADDLE suits CHOP/HIGH-IV; BUY_STRADDLE suits pre-breakout NEUTRAL regime + EXPANSION; bands HIGH ≥0.6 / MEDIUM ≥0.35 / LOW.

### 4.6 Reason + decision factors
Template-built strings from computed values only (house style = PR-140's `narrative.py`, extended with `build_decision_factors`). No free text, no LLM.

**LLM isolation invariant:** `decision/` and `forecast/` modules never import `llm/*`; `llm/client.py` never receives the new results; `validate_bounded_edit` has no authority over `decision_json`/`premium_forecast_json`. Pinned by test.

---

## 5. Persistence, params, API, UI (all additive)

- **DB:** two nullable TEXT columns on `ai_predictions` — `premium_forecast_json`, `decision_json` — via the exact idempotent-ALTER precedent of `factors_json` (db/ai_models.py:240-242). No new tables. Old rows/readers unaffected.
- **Params:** `data/ai_rule_params.json` gains `"forecast@1"` and `"decision@1"` sections (weights, matrices, thresholds) with changelog headers, mirroring `rules@1`.
- **Pipeline:** in `phases.py` `run_phase1`/`run_phase2`: after `decide()` → build `MarketAnalysisResult` → `build_premium_forecast(pack, indicative_open)` → `decide_recommendation(...)` → include both JSONs in the insert. Fail-open: any exception in the new path logs + persists the prediction WITHOUT the new fields (existing behavior preserved — the feature can never break Phase 1's 09:11 deadline; forecast+decision are pure math, <5ms, no I/O).
- **API:** `/today` and `/predictions` serialization adds `premiumForecast` and `decision` keys via `_serialize_prediction` (additive). No new routes needed; `/status` adds `decisionParamsVersion`.
- **UI (output requirement is HARD):** `AiTodayCard.tsx` gains the FINAL RECOMMENDATION panel above the existing direction display. The **component breakdown is always rendered, never hidden behind an expander**: strategy (friendly name), Decision Confidence % + band, and the mandatory Derived-From block — Market Analysis %, Premium Forecast %, Model Agreement band, Risk Assessment band, Strategy Suitability band — plus the reason line. An "Audit" expander reveals the full ranked `strategy_scores` and `confidence_components` chain from the embedded `DecisionScore`, so every displayed number traces to its calculation on screen. Compact Premium Forecast card: expected CE/PE/combined, change, outlook badge, anchor-strike + source flag, drivers expandable. `services/aiIntel.ts` gains the typed interfaces (incl. the audit sub-object). History table: strategy column. Nothing removed.
- **Evaluator (Stage E) extension:** score forecasts next day — `abs(expected_combined − actual 09:15 combined)` percentage error and outlook hit/miss → feeds `C_hist` (§3.4) and a scoreboard "Forecast accuracy" tile. Additive to `evaluator.py` + outcomes JSON field (reuses `strike_premium_outcome_json` or a sibling key — decided at implementation, both additive).

---

## 6. Delivery phases, tests, invariants

| Phase | Scope | Key tests (new) |
|---|---|---|
| **1. Contracts + Greeks** | `contracts.py`, `forecast/greeks.py` | `test_ai_contracts.py` (round-trip, from_rules_output fidelity); `test_ai_greeks.py` (gamma/theta/vega vs textbook values, put-call parity, expiry-floor) |
| **2. Premium Forecast** | `forecast/premium_forecast.py`, `forecast@1` params, Stage-E forecast scoring | `test_ai_premium_forecast.py` (repricing math vs hand-computed BS; spot-source fallback; confidence formula term-by-term; outlook thresholds; NEVER contains a strategy field) |
| **3. Decision Engine** | `decision/decision_engine.py` (returns `DecisionScore`), `AIRecommendationResult.from_decision_score`, `decision@1` params | `test_ai_decision_engine.py` (matrix cells; the §4.4 worked example reproduces 0.83/HIGH exactly from `confidence_components`; NO_TRADE floor wins on low confidence; determinism: same inputs ⇒ identical DecisionScore; ranked scores complete with all four terms per strategy; presentation model performs zero computation — every AIRecommendationResult number equals its DecisionScore source; friendly-name mapping; embedded audit round-trips) |
| **4. Pipeline + persistence + API** | `phases.py` hooks, ai_models ALTERs, route serialization | extend `test_ai_phase1/2.py` (fields persisted; fail-open on forecast exception; 09:11 budget unchanged), `test_ai_models.py` (idempotent ALTER), `test_ai_intel_routes.py` (additive keys), **LLM-isolation test** (bounded-edit cannot touch decision_json; no llm import in new modules — extends `test_ai_import_boundary.py`) |
| **5. UI** | AiTodayCard panel, forecast card, service types | manual QA checklist (no FE test infra — house rule); `tsc --noEmit` |

**Invariants (the I1-style gates):**
- I1: with the feature merged, every existing test passes unmodified; existing prediction fields byte-identical (new code only appends).
- I2: no LLM involvement in forecast/decision — provably (imports + authority test).
- I3: `PremiumForecastResult` cannot express a recommendation (no such field).
- I4: Decision Engine output is a pure function of (pack, rules_output, indicative_open, params) — golden test replays a stored pack and pins the full result.
- I5: advisory-only boundary unchanged (`assert_advisory_boundary` covers the new modules).
- I6: Phase-1 latency budget unaffected (pure math; no network).

Estimated sizes: P1 S, P2 M, P3 M, P4 M, P5 S — 5 PRs, sequential except P5 can parallel P4.

---

## 7. Review decisions — CLOSED (v1.1)

| Q | Decision |
|---|---|
| Q1 naming | APPROVED — friendly names only in the Final Recommendation panel; no internal enums or legacy posture names there (§4.1) |
| Q2 universe | APPROVED — five strategies; SELL_STRANGLE_LIGHT excluded from v1 (§4.1) |
| Q3 anchor | CHANGED — forecast re-anchored to the **opening ATM** via the 09:08 Strike-Selection-Master automation, with derived-from-preopen and evening-ATM fallbacks (§3.2a) |
| Q4 signals | APPROVED — no placeholder Breadth/Historical-Pattern signals; out of scope until the Market Analysis engine implements them |
| Additional | `DecisionScore` internal computation model added between engine and `AIRecommendationResult`; the latter is presentation-only, built via `from_decision_score`, embedding the full audit (§2, §4.0) |
| Output req. | Component-level confidence display is mandatory in the UI — never only the final number (§5-UI) |

*End of plan (v1.1). Awaiting final review; on sign-off, implementation starts at Phase 1 on `feature/ai-decision-engine` (after PR #141 merges).*
