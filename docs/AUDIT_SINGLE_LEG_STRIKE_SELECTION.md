# TradeKit Audit — Per-Leg (CE/PE) Strike Selection (S1–S5)

**Status:** AUDIT ONLY — no code was modified. This report is implementation-ready design with codebase evidence.
**Version:** 2.1 — **Revision 2.0 APPROVED with three refinements:** (1) Strategy-MTM placement confirmed as proposed; (2) the Opening Trade selector is visually subordinate to the "Ignore Logic & Consider Start Time" checkbox and disabled when it is off; (3) config renamed to `openingTradeMode` with values `BOTH | CE_ONLY | PE_ONLY`. Implementation blueprint: `docs/IMPL_PLAN_OPENING_TRADE_MODE.md`. Sections §0–§15 below the Revision are the v1 full-scope audit, retained as evidence and explicitly superseded where marked.
**Date:** 2026-07-26
**Baseline behavior preserved by default:** every existing config loads and executes as CE+PE (straddle) with zero migration.

All backend paths relative to `tradingUi-main 2/pythonbackend/`, frontend to `tradingUi-main 2/trading-ui/`. Line numbers verified against current files.

---

# REVISION 2.0 — Scope Narrowed to the Ignore-Logic Opening Trade

## R1. Revised requirement (restated)

| Ignore Logic & Consider Start Time | Behavior |
|---|---|
| **Disabled** | Exactly today's behavior. Every entry is a CE+PE straddle. Leg selection has zero runtime effect. |
| **Enabled** | The **first** strategy entry created by the opening-entry (ignore-logic) path executes as CE-only, PE-only, or CE+PE per the user's selection. |
| After that opening trade is created | Override **automatically consumed**; every subsequent entry in the session is a normal straddle. No manual reset. |
| Next trading day | Override available again. |

Untouchable (unchanged, verified untouched by this design): Pine parity, signal generation, indicators, combined premium, synthetic straddle candles, entry logic, exit logic, strategy state machine. The strategy continues to think in the synthetic straddle; only the **execution instrument of the opening trade** changes.

## R2. The decisive discovery: the consume-and-reset mechanism already exists

The requirement's lifecycle ("first opening trade → consumed → resets next day") maps **one-to-one onto existing runtime state — no new state, no session tracking, no reset logic is needed:**

- The opening-entry path is the `ignore_logic` bypass: config fields `short.ignore_logic` (config.py **L80** — "Use start time instead of signal") and `long.ignore_logic` (**L108**); serialized `ignoreLogic` (L390/L426, parsed L587–588/L635–636).
- The one-shot latch is `StrikeState.forced_entry_used` (**strike_state.py L62–63**: "Prevents repeated forced entries when ignore_logic=True; set True after first forced entry, **reset daily**"; reset at **L220**; persisted/rehydrated L264/L306).
- Two firing paths, both already latching the flag:
  - **Candle path** in `_process_bar`: `can_enter_short(..., ignore_logic, forced_entry_used)` → reason `"short_entry_ignore_logic"` sets `strike.forced_entry_used = True` (runner **L1032–1064**); long mirror `"long_entry_ignore_logic"` (**L1142–1172**). The frozen gate itself: `entry_engine.py` **L74–75 / L134–137** ("first trade only: bypass signal on initial entry").
  - **Tick exact-time path** (`--- Tick Forced Entry (ignore_logic exact-time path) ---`, runner **L2555–2665**): gated on `not strike.forced_entry_used`, latches at L2599/L2614, executes via `_execute_entry(..., override_entry_price=forced_open_price, is_forced_entry=True)` (**L2639**).
- Replay already models the candle-path ignore-logic entry (`trade_simulator.py` **L236–302**, `entry_signal="IGNORE_LOGIC"`, its own `forced_entry_used` latch L121/L154/L240/L293); the tick path is explicitly not modelled (L58–59).

**Design:** the leg override is applied *iff* the entry being created is the ignore-logic opening entry (candle reason `*_entry_ignore_logic`, or `is_forced_entry=True` on the tick path). The created trade records its instrument in the existing `trades.option_type` (CE/PE/STR). Consumption and daily reset are inherited from `forced_entry_used` verbatim. Every other entry path is untouched and can only ever produce `STR`. Note (existing semantics, unchanged): the flag latches when the gate fires; if trade creation is subsequently blocked (e.g., scope guard), the forced entry is consumed anyway — that is today's behavior and this feature inherits it.

## R3. Config model — one enum per direction ✔ APPROVED (with rename)

**APPROVED: `opening_trade_mode: "BOTH" | "CE_ONLY" | "PE_ONLY"` on `ShortStrategyConfig` and `LongStrategyConfig`** (serialized `openingTradeMode`, default `"BOTH"`), sitting textually next to `ignore_logic` in config and UI. The `*_ONLY` value naming reflects purpose and leaves room for future extensions (e.g., ratio or hedged opening modes) without a schema change.

- **Invalid states become unrepresentable.** v1's V1/V2/V3 validation rules (at-least-one-leg, clear-on-disable, default-both) all vanish — an enum cannot express "no legs." Route validation reduces to an enum-membership check.
- **`StrikeConfig` is untouched** — no change to the strikes parser whitelist (config.py L526–535), no `to_dict` strikes change, no per-strike UI rework. The `short`/`long` sections of `from_dict` already parse per-key (L587+/L635+); one added key each.
- **No fingerprint/comparator/preflight changes** (see R4).
- UI = one small 3-way segmented control (display labels `BOTH | CE | PE`, values `BOTH | CE_ONLY | PE_ONLY`, house `.seg-dark` style) rendered **visually subordinate** to each "Ignore Logic & Consider Start Time" checkbox — indented beneath it with a muted "Opening trade:" label — and **disabled (with reduced opacity) whenever that checkbox is off** (short: modal **L1405–1425**, state `ignoreLogicShort` L159, payload L521; long: **L1585–1605**, state L182, payload L545). The control lives exactly where its effect is — self-documenting. *(Refinement #2, approved.)*

**Option 2 (v1 model — REJECTED at approval):** `ce_enabled/pe_enabled` on each `StrikeConfig`. Retained for the record; per-direction granularity was confirmed acceptable. No open decisions remain in v2.1.

## R4. Deliverable 1 & 3 — v1 changes no longer required / files no longer affected

| v1 item | v2 status | Why |
|---|---|---|
| `StrikeConfig` +2 fields; strikes parser (config.py L526–535); strikes `to_dict` (L345–354) | **DROPPED** (Option 1) | Config moves to short/long sections |
| `scope_fingerprint()` extension (L296–328) — v1 rule V5 | **DROPPED** | Leg selection no longer gates or shapes ongoing entries; it is consumed at the opening entry like `lots` or `start_time`, which are also not fingerprinted |
| Structural-change comparator extension (strategy_routes.py L378–390) — v1 rule V4 | **DROPPED** | A leg flip mid-session cannot affect any existing position (override already consumed) and merely configures a *future* opening entry — same class as editing `start_time`; the existing B1 active-trades guard is sufficient |
| `_preflight_symbols` per-leg change (L152–195) — v1 rule V6 | **DROPPED** | Both legs must remain valid regardless: all post-opening entries are straddles, and the signal series always needs both legs |
| Validation rules V1/V2/V3 + invalid-state UI logic (§2.2 rules 1–3, §3) | **DROPPED** (Option 1) | Unrepresentable by enum |
| §9 SL/TGT decision-series ambiguity (Option A vs B) | **RESOLVED — Option A stands trivially** | With at most one single-leg trade per strike-direction per day, per-leg decision tracking (Option B) is indefensible scope; point-based SL/TGT/TSL continue to evaluate on the straddle series (Pine-locked), settlement is leg-priced. The operator note about point-threshold tempo (~2× the held leg) still applies to that one trade |
| Per-strike CE/PE checkbox UI in STRIKE SELECTION (MASTER) (§2.2) | **REPLACED** by the per-direction segmented control beside Ignore Logic (R3) |
| Optional leg-mode chip in `StrikePricesTable` / `legMode` in table-snapshot + `test_snapshot_rows` update | **DROPPED** | No permanent per-strike leg state to display; the trade's own CE/PE rendering (below) suffices |
| Stale-client caveat (§1.3) | **ELIMINATED** (verified at implementation) | LIVE-10E merge-only persistence merges the `short`/`long` dicts key-wise, so a stale client that omits `openingTradeMode` **preserves** the saved mode — no silent reset in either direction. Pinned by `test_stale_client_preserves_mode` |

**Files no longer touched (vs v1 Appendix A):** `strategy_routes.py` beyond enum validation (comparator/preflight untouched) · `StrikePricesTable.tsx` · `trade_dto.py`/table-snapshot · `tests/characterization/test_snapshot_rows.py` · per-strike parts of `config.py` and `StrategySettingsModal.tsx`.

## R5. Deliverable 2 & 5 — what remains, and the reduced blast radius

Once the opening trade exists as CE/PE, it lives all day — so the v1 **downstream pricing changes remain required**, unchanged in shape, all keyed off the existing `trade.option_type`:

1. **New pure resolver** `app/strategy/leg_pricing.py` (mirrors `manual_price_resolver.py` L27–57): trade-price by option_type — STR→`strike.close`, CE→`strike.ce_close`, PE→`strike.pe_close`, fail-closed.
2. **Trade creation** (`paper_adapter.py` **L138**): `option_type` = leg mode when (and only when) the entry is the ignore-logic opening entry; otherwise `STR` exactly as today. Entry price: candle path `effective_price` (runner **L3857**) via resolver *only for the opening entry*; tick path forced price (**L2623–2627 / L2694–2698**) = the selected leg's first-session LTP instead of the CE+PE sum (both-legs *validity* gate L2556–2568 unchanged — data quality for the signal series).
3. **MTM sync** (runner **L2384–2387**): branch on `trade.option_type` via resolver — unchanged from v1; this is what keeps the opening trade's floating P&L honest all day.
4. **Exit settlement** at all sites (`_execute_exit` **L4009**, `_square_off_all` L4506, `_live_square_off_all` L4584, `_live_squareoff_row` L4630, MTM square-off, row-risk evaluator L2775): resolver by `trade.option_type` — unchanged from v1. Exit *decisions* stay on the straddle series (R4/§9).
5. **LIVE leg builder** (`execution_service.py` **L275–276** + `_live_two_leg`/`_partial_fail_closed` parameterization): required only for LIVE-mode opening trades; one-leg group is valid and *simpler* (no naked-leg case).
6. **Replay parity**: `ReplayTrade` + `option_type`; price the `IGNORE_LOGIC` entry (and its exit) from the per-leg closes already embedded in every synthetic candle (`ce_close`/`pe_close`, data_engine L269–281). Tick-path forced entry remains unmodelled (existing, documented).
7. **UI display of the opening trade**: `AccountSummary.tsx` needs **zero changes** — it already renders `cePrice`/`pePrice` from `t.optionType === 'CE'/'PE'` (L404–405).

**Blast radius, v1 → v2:**

| | v1 (permanent per-strike) | v2 (opening trade only, Option 1) |
|---|---|---|
| Backend files modified | 7 (+1 comments) | **5**: `config.py` (2 enum fields + serialization), `paper_adapter.py` (1 line + kwarg), `strategy_runner.py` (same ~8 pricing sites, entry-side now conditional), `execution_service.py`, `replay/models.py`+`trade_simulator.py` |
| New backend files | 1 (`leg_pricing.py`) | 1 (same) |
| Frontend files | 1–3 | **1**: `StrategySettingsModal.tsx` (two segmented controls + payload keys `short.openingTradeMode`/`long.openingTradeMode`) |
| Validation rules | 8 (V1–V8) | **2**: enum membership at PUT; replay config normalization |
| Config guards touched | fingerprint + comparator + preflight | **none** |
| DB schema | none | none |
| Open design decisions | 1 (§9 A/B) | **0** (§9 resolved; R3 granularity approved) |
| Invalid config states | possible, validated | **unrepresentable** |

## R6. Where the opening trade appears — trades/P&L table, NOT the manual-trade table (and why)

The opening trade is written to the **strategy `trades` table** (via the unchanged single creation site `paper_adapter.open_strategy_trade` → `db/models.save_trade`) and therefore appears in the **AccountSummary strategy-trades panel** and **TradingHistory**, with its P&L in the **STRATEGY MTM scope**. It must **not** go to `manual_trades` / `OngoingTradesTable`. Four reasons:

1. **Ownership & lifecycle.** It is a strategy-engine position: the engine created it (forced-entry path) and the engine must manage its whole life — SL/target/TSL, time exit, row-risk controls, MTM square-off, kill switch (§4.3/§9 settlement sites all operate on `state.active_trades`). `manual_trades` rows are operator-owned, exited by trade-id through the manual routes; a strategy position parked there would be invisible to every strategy exit path — an unmanageable orphan.
2. **MTM scope isolation is a tested invariant.** Strategy and manual P&L are strictly separated buckets (`test_mtm_scope_isolation.py`; `_evaluate_mtm` strategy scope sums `state.account` figures from strategy trades, runner L5426–5431). Booking the opening trade in the manual bucket would corrupt T.MTM account protection — either double-counted or unprotected.
3. **Zero schema and zero UI work.** `trades.option_type` already stores CE/PE/STR (db/models.py L97, rehydrated L190), and `AccountSummary` already branches on it — a CE-only opening trade automatically renders its entry under the CE column with `'-'` under PE (L404–405). The `manual_trades` route would need none of its `instrument_type/leg/symbol/price_source` machinery because the strategy path derives all of that from config + strike state at creation.
4. **Provenance is already captured.** The forced-entry reason lands in the entry snapshot/signal fields (`entry_snapshot_json`, `signal_type`/`origin_type` columns; replay tags `entry_signal="IGNORE_LOGIC"`), so the opening trade is distinguishable in history without any new column. Optional cosmetic: an "OPEN" badge in AccountSummary derived from the existing snapshot reason — display-only, not required.

## R7. Deliverable 4 — revised implementation phases (supersedes §15)

| Phase | Scope | Verification gate |
|---|---|---|
| **1. Config** | `opening_trade_mode` enum on Short/Long configs + `to_dict`/`from_dict` (beside `ignoreLogic`, config.py L390/L426/L587/L635) + PUT enum validation | Round-trip; old JSON/payloads default BOTH; invalid enum → 400 |
| **2. Resolver + opening-entry execution (PAPER)** | `leg_pricing.py`; conditional `option_type` + entry pricing at the two ignore-logic call sites; MTM sync branch; all exit-settlement sites | **BOTH-mode golden regression byte-identical** (the gate); CE-only opening trade: entry off `ce_close`/first-session CE LTP, MTM tracks CE, every exit path settles CE, `forced_entry_used` consumption + next-day reset observed; second entry same session is STR |
| **3. LIVE leg builder** | `_build_live_legs` iterates enabled legs; N-of-N ACK; policy parameterization | 1-leg ACK success; 1-leg reject clean; existing live7a suite green |
| **4. Replay** | `ReplayTrade.option_type`; IGNORE_LOGIC entry/exit priced off candle leg embeds | BOTH-mode replay bit-identical; CE-only replay case |
| **5. UI + docs + tests** | Two segmented controls beside Ignore Logic checkboxes (modal L1405–1425 / L1585–1605, payload L521/L545); stale-client pin test; operator note (SL/TGT point tempo on the single opening trade); `shared-context.md` note | Manual QA: control disabled when Ignore Logic off; full suite + parity green |

Dependencies: 1→2 strict; 3 and 4 parallel after 2; 5 after 1 (UI) with final sweep last. Phases 3/4 are deferrable without blocking PAPER rollout.

---

# v1 FULL-SCOPE AUDIT (retained as evidence; superseded items marked in Revision 2.0 above)

---

## 0. Architecture Impact Assessment (Deliverable 1)

### The one finding that shapes everything

**Signals are Pine-parity-locked to the synthetic straddle series; leg selection must be an execution-layer concern only.**

Evidence: `docs/pinescript_master_v6.md` L3–4 declares itself "the SINGLE SOURCE OF TRUTH for all strategy logic — any Python implementation MUST match this exactly"; its per-strike state machine has a single entry price (`ep`/`epLong`) and single position flags (`lSig`/`lSigLong`) per strike — no leg concept. Indicators, regime, day-open anchors, signal evaluation, and the tick price all run on the synthetic CE+PE series (`data_engine.align_and_build_straddle` L234–283 with the Pine-correct OHLC rule locked by `.claude/agents/shared-context.md` "Locked Non-Regression Rules" #1; runner `tick_price = ce_ltp + pe_ltp` L2171; `proc_signal` consumes straddle `BarData`, `signal_engine.py` L66–218). The parity suite certifies this pipeline.

Therefore the design is: **the strategy's brain is unchanged — signal generation, indicators, scope, entry/exit *decisioning* stay on the straddle series. Leg selection only changes *what instrument is opened, priced, and settled*.** This matches the constraint "the execution pipeline should simply process the enabled legs," avoids duplicate engines, and keeps the certified parity suite green. (The precedent for a sanctioned execution-layer deviation from Pine already exists: the server-side time-exit guard, documented as deliberate in `tests/test_time_exit_entry_guard.py`.)

### The second decisive finding: single-leg already works — for manual trades

The QTP/manual stack is a complete, tested single-leg implementation and is the template:

- Schema: `manual_trades.instrument_type ('STRADDLE'|'SINGLE_LEG')`, `leg ('CE'|'PE')`, `symbol`, `price_source ('STRADDLE_COMBINED'|'CE_LTP'|'PE_LTP'|'LIMIT')` — `db/manual_models.py` L88–91 (additive migration L104–115).
- Leg-aware pricing: `app/strategy/manual_price_resolver.py::resolve_manual_ltp` L27–57 — CE→`strike.ce_close`, PE→`strike.pe_close`, STRADDLE→`strike.close`, fail-closed None.
- Route validation, leg symbol building, leg-LTP entry pricing: `manual_trade_routes.py` L139–171, L253–321.
- Tests: `test_mtm_single_leg_pnl.py`, `test_mtm_scope_isolation.py`.
- UI: QTP CE/PE tile grid (`app/page.tsx` L1041–1335, `instrument_type:'SINGLE_LEG', leg` at L491–492); `OngoingTradesTable.tsx` CE/PE badges L435–440.

### Blast radius (small, by design)

Unchanged: data fetch, WS subscriptions (both legs still needed for the signal series — see §4.1), indicators, signal engine, regime engine, entry gates, exit-decision functions, DB schema (`trades.option_type` already exists), MTM aggregation, risk-rupee logic, Zerodha adapters, fill bridge, frozen files.
Changed: `StrikeConfig` (+2 fields), config serialization/fingerprint/route-validators, one price-resolver used at ~8 call sites in the runner/paper adapter, `_build_live_legs` leg iteration, replay trade model + simulator pricing, one UI modal section, one UI table chip. Full file list in Appendix A.

---

## 1. Configuration Model (Deliverables 3, part of 8)

### 1.1 Current schema (evidence)

`app/strategy/config.py::StrikeConfig` L20–27 — complete field list:
`label:str="S3"`, `enabled:bool=True`, `chart:bool=False`, `show_index:bool=True`, `price:float=0.0`. **No leg field exists.**

Participation gating is separate and leg-agnostic: `ScopeConfig` L30–40 (`s1..s5` booleans), `short.restrict_scope` L81 + `short.scope` L82, `long.restrict_scope` L111 + `long.scope` L112, enforced by `is_label_allowed_for_direction` (`strategy_runner.py` L92–109) and the final pre-create guard at L3864–3874. Note: `short`/`long` here mean **direction on the straddle** (sell-both vs buy-both), not legs.

Storage: `data/strategy_config_<index>.json` via `save_to_disk`/`load_from_disk` (config.py L758–787); current on-disk strikes shape confirmed in `data/strategy_config_nifty.json` L14–50 (`label/enabled/chart/show_index/price` only). API: **PUT** `/api/v1/strategy/config` (`strategy_routes.py` L283–493; request model is a raw dict, L46–47; strikes list replaces wholesale under `_deep_merge` L67–80).

### 1.2 Proposed schema

```python
@dataclass
class StrikeConfig:
    label: str = "S3"
    enabled: bool = True
    chart: bool = False
    show_index: bool = True
    price: float = 0.0
    ce_enabled: bool = True      # NEW — serialized "ceEnabled"
    pe_enabled: bool = True      # NEW — serialized "peEnabled"
```

Derived helper (single source of truth, used everywhere): `leg_mode()` → `"BOTH" | "CE" | "PE"` (and `INVALID` if enabled with neither — rejected at validation, never reaches runtime). Trade records map `BOTH→OptionType.STR`, `CE→OptionType.CE`, `PE→OptionType.PE` — the enum already has all three values (`types.py` L63–67) and the `trades.option_type` column + rehydration already exist (`db/models.py` L97, L190).

### 1.3 Migration path & backward compatibility

**Backward compatibility is automatic — no migration required**, with three mandatory wiring points (all evidence-verified):

1. `from_dict` ignores unknown keys and defaults missing ones — old JSON without `ceEnabled/peEnabled` loads as `True/True` = straddle. **But** the strikes parser is a field whitelist (config.py **L526–535**) that rebuilds `StrikeConfig` from only known keys — the two new fields MUST be added there or they are silently dropped on every load.
2. `to_dict` strikes emitter (L345–354) must emit the new keys, or they are lost on the next save (`save_to_disk` rewrites the whole file).
3. `scope_fingerprint()` (**L296–328**) must include `ceEnabled/peEnabled`; otherwise the `RUNTIME_CONFIG_SCOPE_MISMATCH` fail-closed guard (runner L3838–3844) cannot detect leg-mode drift between saved and runtime config.

One compatibility caveat (accept + document): a **stale UI client** sending the strikes array without the new keys resets leg selections to BOTH (lists replace wholesale in `_deep_merge` L76–79; missing keys default True). Since UI and backend ship together (Phase 3 before enabling users), this is acceptable; the config-integrity test should pin it.

There is **no config versioning mechanism** anywhere (verified) — do not introduce one for this change (no speculative refactoring); defaults-based compatibility is sufficient.

---

## 2. UI Audit & Proposal (Deliverable 4)

### 2.1 Current state (evidence)

`components/StrategySettingsModal.tsx` — "STRIKE SELECTION (MASTER)" L868–930: per-row checkboxes **En** (L877–887), **Chart** (L889–899), **Ind** (L901–911), price input (L917–926); state shape `{id, enabled, chart, index, price}` L115–121. **No leg control exists anywhere in the UI.** Three "Restrict Scope" blocks (VWAP L1329–1349, Short L1424–1445, Long L1639–1660) all select strike *slots*. Save: `handleSave` L484–627, strikes payload L497–503, **PUT** L590–594. Hydration `fetchConfig` L309–436 (strikes L335–344). Client-side validation: effectively none (`parseFloat(s.price) || 0`).

### 2.2 Proposed UX (simplest that prevents invalid states)

Extend each strike row in the existing STRIKE SELECTION (MASTER) section — no new panels, no layout change:

```
[✓ En]  [✓ CE]  [✓ PE]  [ Chart]  [✓ Ind]   Strike 3 (ATM)   [24450]
```

Behavior rules (client-side, enforced in the row's onChange handlers):

1. `En` unchecked → CE/PE checkboxes disabled AND forced unchecked (visual + state). *"Disabling a strike clears both legs."*
2. `En` checked (transition from unchecked) → CE and PE both auto-set true. *"Enabling auto-enables both legs."*
3. Unchecking the **last** remaining leg is blocked: the checkbox is rendered disabled when it is the only one checked (tooltip: "At least one leg required — disable the strike instead"). This makes `enabled ∧ ¬CE ∧ ¬PE` unrepresentable in the UI, which is simpler and more predictable than auto-disabling the strike.
4. Default on hydration when keys are absent: `ceEnabled ?? true`, `peEnabled ?? true`.
5. Restrict Scope UI: **unchanged** — scope stays slot-level (per §0, legs are execution instrument selection, not scope). No leg controls are added to scope blocks.
6. Payload: add `ceEnabled: s.ceEnabled, peEnabled: s.peEnabled` to the strikes mapping at L497–503.
7. Optional (recommended, cheap): render the leg mode in the row label of `StrikePricesTable`/`AccountSummary` as a small `CE`/`PE` chip when not BOTH — the exact pattern `OngoingTradesTable.tsx` already uses (L435–440).

Persistence: the existing save path; settings hydrate via the existing fetch. Styling: existing checkbox pattern (`accentColor: var(--accent)`), no new components.

---

## 3. Validation Rules (Deliverable 5)

| # | Rule | Layer(s) | Evidence anchor |
|---|---|---|---|
| V1 | `enabled=true` ⇒ `ce_enabled ∨ pe_enabled` (else reject) | UI (unrepresentable, §2.2-3); PUT `/strategy/config` route check → 400 `STRIKE_LEGS_INVALID`; `from_dict` coercion fallback (force both true + log) as last resort | route: strategy_routes.py L283+; parser: config.py L526–535 |
| V2 | `enabled=false` ⇒ legs stored as false (cleared) | UI forces; `from_dict` normalizes on load | same |
| V3 | Default = CE+PE (missing keys → true/true) | `StrikeConfig` defaults; UI hydration `?? true` | config.py L20–27 |
| V4 | **Leg-mode change is a structural change**: block while SIGNAL trades are active, exactly like enable/price changes | extend the structural comparator, which today compares only `(label, price)` of enabled strikes — **strategy_routes.py L378–390** must add leg fields, else a leg flip slips past the `ACTIVE_TRADES_BLOCK_CONFIG_UPDATE` guard (L339–376) — a silent-behavior-change bug if missed | L378–390 |
| V5 | Fingerprint coverage: `ceEnabled/peEnabled` in `scope_fingerprint()` | config.py L296–328 (fail-closed guard, runner L3838–3844) | — |
| V6 | Symbol preflight only for enabled legs: `_preflight_symbols` currently loops `for opt in ("CE","PE")` for every enabled strike (**strategy_routes.py L170–175**) — must iterate enabled legs only, else a CE-only config is blocked by a PE symbol failure | L152–195 |
| V7 | Auto Strike Preview apply (`canApplyPreview`, modal L271–280) sets prices only — must not touch leg flags (preview stays pair-based; it validates symbol existence for both legs, which remains correct because data feeds need both — §4.1) | modal L227–280 |
| V8 | Replay preflight: same V1/V2 normalization on the in-memory config copy (`replay_runner.py` L54/L113/L127) | — |

Additional validation identified (beyond the minimum): V4 and V6 are the two that, if missed, produce production incidents (silent leg flip on a live position; false-negative preflight block).

---

## 4. Execution Pipeline (Deliverable 6)

### 4.1 What must NOT change: market data and subscriptions

Both legs must remain fetched, subscribed, and fresh **even for single-leg strikes**, because the signal series is the straddle: `fetch_strike_candles` requires both legs (returns None if either empty — `data_engine.py` L181–182); alignment drops bars missing a leg (L253–256); WS subscribes CE+PE per strike (runner L1368–1376); freshness gate requires both legs fresh (`_strike_tick_fresh` L1514–1526); tick update skips the strike if either LTP is missing (L2162–2169). **All correct as-is — zero changes.** This is why the blast radius is small.

### 4.2 The leg-aware price resolver (the core new primitive)

One new pure function (strategy twin of `resolve_manual_ltp`), e.g. in `app/strategy/leg_pricing.py`:

```
resolve_strike_exec_price(strike, leg_mode) -> float | None
  BOTH -> strike.close          (ce_close + pe_close synthetic)
  CE   -> strike.ce_close
  PE   -> strike.pe_close
  fail-closed None if the leg price is missing
resolve_forced_entry_price(strike, leg_mode)   # BOTH: ce_first+pe_first; CE/PE: that leg's first-session LTP
```

### 4.3 Every two-leg assumption found, and its change (evidence-complete)

| Site | Today | Change |
|---|---|---|
| `paper_adapter.py` **L138** `create_trade(..., option_type=OptionType.STR)` — the only strategy-trade creation site | Hardcoded STR | map from `leg_mode()` → STR/CE/PE |
| `strategy_runner.py` **L3857** `effective_price = strike.close` in `_execute_entry` | combined premium | resolver; if None → block entry (fail-closed, log `LEG_PRICE_UNAVAILABLE`) |
| Forced 09:15 entry price = `ce_first_session_ltp + pe_first_session_ltp` (**L2623–2627, L2694–2698**); forced-entry validity requires both legs session-valid (L2556–2568) | combined | price via `resolve_forced_entry_price`; keep the both-legs *validity* gate unchanged (data quality for the signal series) |
| MTM sync `_trade.current_price = strike.close` (**L2384–2387**, matches on `strike_label` only) | combined for every trade on the strike | branch on `trade.option_type` via resolver — the single most important MTM line |
| Exit settlement `exit_price = strike.close`: `_execute_exit` **L4009**; `_square_off_all` **L4506**; `_live_square_off_all` L4584; `_live_squareoff_row` L4630; `_mtm_squareoff_strategy_single` L5091-area; `_evaluate_row_risk_controls` **L2775** | combined | resolver at each site (same one-line pattern); trade already carries `option_type` |
| LIVE leg builder `_build_live_legs` — `for leg, price in (("CE", ce_close), ("PE", pe_close))` (**execution_service.py L275–276**) | always two legs | iterate enabled legs from the strike's config; `group_id` (L273) unchanged (a group of 1 is valid — `straddle_group_id` gating is pair-*tolerant*: live_execution_service.py L106–124, live_lifecycle_runtime.py L76–101) |
| `_live_two_leg` success = both ACK (L326–385); `_partial_fail_closed` naked-leg policy (L296–324) | assumes 2 submissions | parameterize by expected-leg count; with 1 leg, one failure = clean reject (no naked-leg case — *simpler*). Note: `test_live7a_t2c_two_leg_gate.py` proves the current lifecycle gate blocks leg-2 after leg-1 ACK (`ACTIVE_ORDER_PRESENT`) — single-leg actually *fits* today's live gate better than the straddle does |
| Fill bridge / poller / recon / `compute_gross_pnl` | docstrings say "both legs"; code is N-leg agnostic (`_all_filled` L56–63 iterates; entry price = sum of leg averages L93–103) | **no code change**; update comments only |
| Entry decision inputs (signal, scope, gates, freshness) | straddle-based | **unchanged by design** (§0) |
| Slippage `_calculate_slippage` (L5676) | dead code — zero call sites (verified) | out of scope; note only |

### 4.4 Order grouping, entry/exit lifecycle

Unchanged in structure: one strategy entry still creates ONE `TradeState`/DB row (now typed CE/PE/STR), one live group (of 1 or 2 legs), linked via existing `_link_legs_to_trade` (L387–401). Entry completion (fill-bridge combined average) and exit booking (per-leg gross P&L summed) degrade correctly to one leg with no changes. Cancel flow: unchanged (per-order).

---

## 5. Strategy Engine (part of Deliverable 6)

The engine assumes **"one strike = one synthetic instrument"**, not "collection of legs" — a single position slot per direction per strike (`lSig`/`lSigLong`, `StrikeState` L26–247; one `current_trade_id` L211–212). This audit **keeps that model**: leg mode changes the instrument the slot holds, not the slot count. CE+PE-as-two-independent-positions was considered and rejected (violates the Pine state machine, doubles position accounting, breaches "no speculative refactoring").

Affected strategies: both `short` (sell) and `long` (buy) directions of the single strike-slot strategy — there are no other strategies. `t_type`/`t_mode` classification strings ("Buy CE"/"Buy PE"/"Sell Str"...) remain display/logic classifiers computed from both legs' gains (runner L906–910) — unchanged; they do not select instruments today and continue not to.

---

## 6. Risk Management (Deliverable 7)

| Control | Location | Single-leg impact |
|---|---|---|
| Per-trade SL/Target (rupees) | `strategy_row_risk_controls` (db/models.py L370–428; evaluator runner L2724–2808) | **Correct automatically** — compares rupee `floating_pnl`, which becomes leg-priced via §4.3; only the exit-price line (L2775) uses the resolver |
| Max daily loss / consecutive losses | `_check_risk_limits` L5703–5737 on `sum(strike.banked)` + closed trades | Math leg-agnostic. **Semantic note:** thresholds were calibrated against combined premiums; a CE-only book moves ~half as fast. No code change; document for the operator |
| Entry gates / max trades | `entry_engine.can_enter_short/long` L28–163 (counts per strike-direction) | Unchanged — position counting is per slot, and slots don't multiply |
| LIVE runtime risk | `live_risk_enforcement.py` L90–139: `maxLotsPerOrder` is per broker order (per leg) — unchanged; `maxOpenLiveOrders` excludes same-group siblings (L36–49) — works with 1-leg groups | No change; note that an operator limit tuned for 2-orders-per-action becomes relatively looser per action |
| Exposure/margin | No margin computation exists anywhere (verified) | Nothing to change |
| MTM account protection | `_evaluate_mtm` L5413+ aggregates rupee P&L; manual scope already leg-aware (L5054–5088) | Correct once trade `current_price` is leg-aware |

---

## 7. Position Lifecycle (part of Deliverables 6, 7)

- **Active trade model:** one `TradeState` per position; `option_type` field exists with STR default (types.py L349) — becomes CE/PE for single-leg. DB round-trip already rehydrates it (`load_active_trades` L190). **No schema change.**
- **Position tracking:** `strike.current_trade_id` single-slot invariant unchanged.
- **Entry completion:** PAPER — immediate at resolver price. LIVE — both-ACK success criterion becomes N-of-N ACK (§4.3); fill-bridge entry-price confirmation already sums whatever legs exist.
- **Exit completion:** PAPER — `close_trade` math is pure entry-vs-exit (trade_state.py L81–105), leg-agnostic. LIVE — exit legs mirror entry legs; `_book_live_close` per-leg P&L sum (live_fill_bridge.py L116–163) is leg-count agnostic.
- **Partial fills:** LIVE single-leg is *strictly simpler* — no naked-sibling scenario. Existing behavior for a partially filled single order (stays PARTIALLY_FILLED; confirmation waits — live_fill_pnl.py L56–62) applies unchanged.
- **Cancel flow:** per-order cancel + reconciliation, no pair logic (live_order_poller.py L30–72) — unchanged.
- **Paired-position assumptions found:** only the submit-time two-leg construction and the naked-leg flatten policy (§4.3) — both parameterized by the enabled-legs list, not forked.

---

## 8. P&L (part of Deliverable 6)

- **Combined premium → leg premium:** `update_floating_pnl` (trade_state.py L172–192) and `close_trade` (L81–105) are pure price math — correct once `current_price`/`exit_price` come from the resolver. Entry snapshots already record `ceClose`/`peClose` alongside `close` (paper_adapter.py L179–186) — audit trail intact.
- **MTM widgets/routes:** `/api/v1/mtm/*` aggregates rupee P&L (mtm_routes.py L47–110); manual side already leg-aware. No changes.
- **Dashboard/tables:**
  - `StrikePricesTable.tsx` — already renders CE/PE/CE OP/PE OP columns (L715, L768–773) from snapshot fields `ce/pe/ceOp/peOp` (trade_dto.py L175–179). No structural change; optional leg-mode chip per row (§2.2-7).
  - `AccountSummary.tsx` — **already leg-ready**: `cePrice`/`pePrice` columns populate from `t.optionType === 'CE' ? entryPrice : '-'` / `'PE'` (L404–405); today every strategy trade is `"STR"` so both render `'-'`. Single-leg trades will light these columns up with zero code change. The single `entryPrice` (combined or leg) remains correct because it is the trade's actual instrument price.
  - `OngoingTradesTable.tsx` — manual-only; already has CE/PE badges (L435–440). Unchanged.
  - Snapshot API: optionally add `legMode` per strike row to `table-snapshot` (additive; characterization test `test_snapshot_rows.py` pins the row shape and must be updated if added).
- **No UI location assumes two legs must exist on a strategy trade** — verified; the only pair-shaped UI is the read-only Auto-Strike preview (CE/PE symbol columns), which correctly remains pair-based (§3-V7).

---

## 9. Stop Loss / Target / Exit — including the one real ambiguity (Deliverables 5, 6)

> **v2.0:** this ambiguity is RESOLVED — Option A stands (see Revision R4). Retained below as the original analysis.

Mechanics: exit decision functions are pure (`check_short_exit` L39–122, `check_long_exit` L125–205); per-trade rupee SL/target work automatically (§6); kill switch / emergency stop / manual close / auto close all settle via the resolver (§4.3 list) — behavior for single-leg positions is well-defined at every exit path.

**⚠ AMBIGUITY (the audit's single open design decision): which price series drives point-based SL/Target/TSL *decisions* for a single-leg position?**

- **Option A — decision on the straddle series (RECOMMENDED for v1):** `fixed_sl`/`fixed_target`/`tsl_*` (config short/long sections) and the `hh`/`ll` trackers continue to evaluate on the synthetic series, exactly as Pine specifies; only settlement prices are leg-aware. Pros: zero change to `StrikeState`/exit engine/parity suite; one brain. Cons: a CE-only position's stop triggers off combined-premium movement — point thresholds are calibrated to a faster series than the held instrument (roughly 2× the leg's tempo). Mitigation: UI hint on the SL/Target inputs when any strike is single-leg + operator doc; rupee-based row-risk controls (already leg-correct) are the recommended risk tool for single-leg books.
- **Option B — decision on the leg series:** per-leg `hh/ll/tick_high/tick_low` tracking, per-leg bar feeds into exit functions. Pros: semantically pure. Cons: touches `StrikeState` (Pine-pinned, characterization-tested), the tick loop, and the parity suite — a 3–4× larger, higher-risk change that contradicts "minimize blast radius" and "no speculative refactoring."

**Recommendation: ship Option A; revisit Option B only if single-leg usage becomes primary.** This decision must be confirmed before Phase 4 — it is the only item in this audit requiring a product-level call.

---

## 10. Replay / Paper / Live Consistency (part of Deliverable 6)

Single execution semantic across modes, enforced by using the same resolver everywhere:

- **Paper:** §4.3 changes; nothing mode-specific.
- **Live:** legs built from the same `leg_mode()`; settlement from real fills (already leg-count agnostic). The naked-leg policy parameterization is the only live-specific edit.
- **Replay:** `trade_simulator.py` prices entries/exits at straddle candle close (L91–150) and `ReplayTrade` has **no option_type field** (replay/models.py L253–265). Required: (a) add `option_type` to `ReplayTrade`; (b) price single-leg replay trades from the per-leg closes **already embedded in every synthetic candle** (`ce_open/ce_close/pe_open/pe_close`, data_engine L269–281) — no new data fetch needed; (c) scope checks already mirror runtime (`trade_simulator.py` L229/L279). Replay config is the same `StrategyConfig` (replay_runner L54/L113/L127), so leg flags flow automatically.
- Divergence guard: extend the replay-parity harness assertion set so a BOTH-mode replay is bit-identical to today (regression pin), and a CE-only replay prices trades off `ce_close` embeds.

---

## 11. Serialization (Deliverable 8, part)

- **Save/load:** covered in §1.3 — three wiring points (parser whitelist L526–535, `to_dict` L345–354, fingerprint L296–328); otherwise automatic.
- **Templates/export/import:** none exist (verified) — nothing to migrate.
- **Existing user configs:** one file exists (`strategy_config_nifty.json`); loads as BOTH by defaults. The corrupt-file fallback (silent all-defaults, config.py L780–786) already resets everything — leg flags inherit that existing behavior, no new risk.
- **Replay snapshots:** `config_snapshot.json` is a full `to_dict()` dump per run — new keys appear automatically once `to_dict` emits them; old snapshots replay as BOTH.

---

## 12. API Impact (Deliverable 8, part)

| Surface | Change | Backward compatible? |
|---|---|---|
| **PUT `/api/v1/strategy/config`** (strategy_routes.py L283) | Accepts `ceEnabled/peEnabled` per strike; adds V1 validation (400 on invalid); structural comparator extended (V4); preflight per enabled leg (V6) | **Yes** — old payloads (missing keys) default to BOTH; no versioning needed (none exists in the codebase; do not introduce) |
| **GET `/api/v1/strategy/config`** | `to_dict()` now emits the two keys | Yes — additive |
| **GET `/api/v1/strategy/table-snapshot`** (L825) | Optional additive `legMode` per strike row | Yes — additive (update `test_snapshot_rows.py` characterization pin) |
| **GET `/api/v1/strategy/trades` DTO** (trade_dto.py L37–68) | None — `optionType` already flows; `AccountSummary` already branches on it | Yes |
| Manual-trade routes / MTM routes / live routes | None | — |
| DTO/validation models | `ConfigUpdateRequest` stays a raw dict (house style); validation is route-level + `from_dict` coercion | Yes |

**Recommendation: all APIs remain backward compatible; no version bump.** The one wire-level behavior change: a client can now receive `optionType: "CE"|"PE"` on strategy trades where it previously only ever saw `"STR"` — `AccountSummary` already handles it; any external consumer of `/trades` should be noted in release comms.

---

## 13. Test Impact (Deliverable 9)

**Existing tests requiring updates (verified inventory):**

| Test | Why |
|---|---|
| `tests/test_config_integrity_merge.py` | Pin leg-key round-trip + stale-client reset behavior (§1.3 caveat) |
| `tests/test_strategy_scope_guard.py` | Extend: scope gate unchanged by leg mode; leg mode never bypasses scope |
| `tests/characterization/test_snapshot_rows.py` | Row shape if `legMode` added |
| `tests/characterization/test_strike_state.py` | Only if any state serialization is touched (Option A: it is not) |
| `tests/test_live7a_t2b_order_builder.py`, `test_live7a_t2c_two_leg_gate.py`, `test_live7a_t2d_group_gate.py` | Leg-builder parameterization; 1-leg group ACK path; gate with group-of-1 |
| `tests/test_live_fill_bridge.py` | Add 1-leg entry-confirm + exit-book cases (code path exists; needs coverage) |
| `tests/test_strategy_row_risk_controls.py` / `test_strategy_row_sl_target_runtime.py` | Rupee SL/target on a CE-only trade (leg-priced floating pnl) |
| `tests/characterization/test_replay.py` / `test_session_replay.py` | BOTH-mode bit-identity pin + CE-only pricing case |
| `tests/test_config_live_mode_block.py` | Unchanged behavior with new keys present |

**New test cases (minimum):**

1. Config: V1 invalid combination → 400; enable→both-true normalization; disable→cleared; fingerprint changes when a leg flips (and `RUNTIME_CONFIG_SCOPE_MISMATCH` triggers on drift).
2. Structural guard: leg flip with an active SIGNAL trade → `ACTIVE_TRADES_BLOCK_CONFIG_UPDATE` (V4).
3. Preflight: CE-only strike with an invalid PE symbol passes; invalid CE blocks (V6).
4. Paper execution: CE-only entry priced off `ce_close`; `option_type=CE` persisted and rehydrated; MTM tracks `ce_close` while `strike.close` moves differently (the §4.3 MTM-sync test); exit/square-off/kill-switch settle at leg price; forced 09:15 entry at CE first-session LTP.
5. PE-only mirror of (4).
6. BOTH-mode regression: with new code and default flags, every price/P&L byte-identical to pre-change goldens (the most important test in the suite).
7. Live: `_build_live_legs` emits 1 leg with correct LIMIT price source (`ce_close` not combined); 1-leg ACK → success; 1-leg reject → clean reject, no flatten needed.
8. Replay: CE-only replay trade priced from candle `ce_close` embeds.
9. Frontend: none exist today (verified — no test infra in `trading-ui`); rely on the row-handler logic being trivial + manual QA checklist. Do not build a test framework for this feature (blast-radius rule).

---

## 14. Migration Risk (Deliverable 8)

| Class | Finding |
|---|---|
| **Breaking changes** | None. Schema additive (no DB change at all); config keys additive with straddle defaults; APIs additive. |
| **Silent behavior changes** | Two candidates, both closed by this design: (1) leg flip during active trades — closed by V4 comparator extension; (2) stale client resetting leg flags to BOTH — accepted + pinned by test (fails safe: reverts to today's behavior, never to a *more* aggressive instrument). |
| **Existing saved configs** | Load as CE+PE automatically (§1.3). No migration script. |
| **Existing running strategies** | Config PUT is already blocked mid-flight by the B1 guard for structural changes (L339–376) once V4 lands; hot-reload path (B2, L411–461) inherits the same comparator. A restart applies new flags cleanly (state rehydration doesn't touch leg flags). |
| **Recommended approach** | No data migration. Ship backend with defaults (dark), then UI. First live-market session: run one strike CE-only in PAPER alongside normal straddles; verify trades/MTM/exit rows; only then document as GA. Rollback = uncheck legs (config-level), or deploy previous build (old code ignores the new JSON keys harmlessly — verified by `from_dict`'s unknown-key tolerance). |

---

## 15. Ordered Implementation Plan (Deliverable 10)

> **v2.0: SUPERSEDED by Revision R7** (5 phases instead of 7). Retained for reference.

Each phase is independently verifiable and mergeable; BOTH-mode golden regression (§13-6) runs from Phase 3 onward in every phase.

| Phase | Scope (files) | Verification gate |
|---|---|---|
| **1. Config model** | `config.py`: `StrikeConfig` +2 fields, `leg_mode()`, `to_dict` L345–354, `from_dict` L526–535, `scope_fingerprint` L296–328 | Unit: round-trip, defaults, fingerprint sensitivity; old JSON loads as BOTH |
| **2. Persistence & API guards** | `strategy_routes.py`: V1 validation, structural comparator L378–390, `_preflight_symbols` L152–195 | Tests §13-1/2/3; config-integrity merge suite green |
| **3. Resolver + Paper execution** | new `app/strategy/leg_pricing.py`; `paper_adapter.py` L138; `strategy_runner.py` L3857, L2623/L2694, L2384–2387, L4009, L4506, L2775, MTM/square-off sites | Tests §13-4/5/**6** (golden regression is the gate) |
| **4. Live execution** *(after §9 decision confirmed)* | `execution_service.py` L251–285, L296–385 parameterization; comment updates in fill bridge | Tests §13-7; existing live7a suite green |
| **5. Replay parity** | `replay/models.py` (+option_type), `trade_simulator.py` pricing | Tests §13-8; BOTH-mode replay bit-identical |
| **6. UI** | `StrategySettingsModal.tsx` (rows + rules §2.2, payload L497–503, hydration L335–344); optional chips in `StrikePricesTable`/`AccountSummary`; optional `legMode` in snapshot + `trade_dto.py` | Manual QA checklist; invalid states unrepresentable; stale-client behavior demoed |
| **7. Tests & docs** | Remaining §13 items; `.claude/agents/shared-context.md` note (leg-mode exists; signals remain straddle-based — Locked Rule addition); operator note on SL/TGT point semantics (§9) | Full suite + characterization green; parity suite untouched and green |

Dependency notes: 1→2→3 strict; 4 and 5 both depend on 3 and are parallelizable; 6 depends on 2 (API) and should land after 3 (end-to-end demo); 7 is continuous with a final sweep.

---

## Appendix A — Affected Files (Deliverable 2)

**Modified (backend):** `app/strategy/config.py` · `app/routes/strategy_routes.py` · `app/adapters/paper_adapter.py` (1 line + kwargs) · `app/strategy/strategy_runner.py` (~8 pricing call sites, no structural change) · `app/services/execution_service.py` (leg builder + policy parameterization) · `app/replay/models.py` · `app/replay/trade_simulator.py` · comment-only: `app/services/live_fill_bridge.py`.
**New (backend):** `app/strategy/leg_pricing.py` (~40 lines, mirrors `manual_price_resolver.py`).
**Modified (frontend):** `components/StrategySettingsModal.tsx` · optional: `components/StrikePricesTable.tsx`, `components/AccountSummary.tsx` (chip only), `app/services/trade_dto.py` + snapshot.
**Explicitly untouched:** `data_engine.py`, `signal_engine.py`, `entry_engine.py` (FROZEN), `exit_engine.py` (functions), `indicators.py`, `incremental_engine.py`, `regime_engine.py`, `strike_state.py` (Option A), `db/models.py` (FROZEN — no schema change needed), `db/database.py` (FROZEN), `manual_*` stack, Zerodha adapters, fill bridge logic, MTM routes, WS/tick plumbing.

## Appendix B — Decision log

| Decision | Choice | Alternative rejected |
|---|---|---|
| Where leg selection lives | Execution layer only; signals stay on straddle | Per-leg signal series (breaks Pine parity certification) |
| Position model | One slot per strike-direction, instrument varies | Two independent leg positions (state-machine rewrite) |
| Trade record | Existing single row, `option_type` CE/PE/STR | Per-leg rows (schema + lifecycle churn; live already links N legs to one row) |
| Data/WS for single-leg strikes | Keep both legs subscribed/fresh | Leg-only feeds (breaks signal series + freshness gates) |
| SL/TGT decision series | Option A (straddle series) — CONFIRMED at v2 | Option B (leg series) — larger blast radius |
| Config compatibility | Defaults-based, no versioning, no migration | Config version field (nothing else in the codebase uses one) |
| Restrict Scope | Unchanged, slot-level | Per-leg scope (conflates scope with instrument) |

*End of audit (v2.1 — APPROVED). No code, configuration, or schema was modified. All decisions closed. Implementation proceeds per `docs/IMPL_PLAN_OPENING_TRADE_MODE.md`.*
