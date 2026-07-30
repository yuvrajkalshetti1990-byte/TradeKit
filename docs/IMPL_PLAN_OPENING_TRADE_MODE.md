# Implementation Plan — Opening Trade Mode (`openingTradeMode`)

**Baseline:** `docs/AUDIT_SINGLE_LEG_STRIKE_SELECTION.md` v2.1 (APPROVED). This plan is the build spec: an implementing agent should need **only this file + the audit** — no repository re-discovery.
**Feature in one sentence:** when "Ignore Logic & Consider Start Time" is enabled, the one-shot opening trade it creates may execute as CE-only, PE-only, or CE+PE per `openingTradeMode`; every other entry, and everything about signals/indicators/exit logic, is byte-identical to today.

All paths relative to `tradingUi-main 2/`. Line anchors verified 2026-07-26; treat them as "search here first" hints, not gospel — match on the quoted code.

---

## 0. Invariants (enforced by tests; violating any one fails the build)

| # | Invariant |
|---|---|
| I1 | `openingTradeMode = BOTH` (or absent) ⇒ **byte-identical behavior** to current main: same trades, same prices, same `option_type=STR`, same logs shape. This is the golden-regression gate for every phase. |
| I2 | Non-opening entries (normal signal path) ALWAYS create `OptionType.STR` at `strike.close`, regardless of mode. |
| I3 | Frozen files untouched: `app/strategy/entry_engine.py`, `db/models.py`, `db/database.py`. High-risk untouched: `signal_engine.py`, `indicators.py`, `incremental_engine.py`, `regime_engine.py`, `data_engine.py`, `strike_state.py`, `trade_state.py`. **No DB schema change.** |
| I4 | Consumption/daily-reset logic = the existing `forced_entry_used` latch, unmodified. No new session state. |
| I5 | WS subscriptions, candle fetch, freshness gates keep requiring BOTH legs (signal series needs them) — zero changes in those paths. |
| I6 | Manual-trade stack (`manual_models.py`, `manual_trade_routes.py`, `OngoingTradesTable`) untouched. Opening trades live in the strategy `trades` table / STRATEGY MTM scope. |

**Naming spec (used everywhere):** Python field `opening_trade_mode`; JSON/API key `openingTradeMode`; values `"BOTH" | "CE_ONLY" | "PE_ONLY"`; default `"BOTH"`. Mapping: `BOTH→OptionType.STR`, `CE_ONLY→OptionType.CE`, `PE_ONLY→OptionType.PE` (`OptionType` already has all three — `app/strategy/types.py` L63–67).

---

## Phase 1 — Config model + API validation

### 1.1 `pythonbackend/app/strategy/config.py`

1. Module-level constant (near top, after imports):
   ```python
   OPENING_TRADE_MODES = ("BOTH", "CE_ONLY", "PE_ONLY")
   ```
2. `ShortStrategyConfig` — add directly under `ignore_logic: bool = False` (≈L80):
   ```python
   opening_trade_mode: str = "BOTH"   # BOTH | CE_ONLY | PE_ONLY — applies ONLY to the ignore_logic opening entry
   ```
3. `LongStrategyConfig` — same field under `ignore_logic: bool = True` (≈L108).
4. `to_dict()` — in the short dict next to `"ignoreLogic": self.short.ignore_logic` (≈L390): add `"openingTradeMode": self.short.opening_trade_mode`. Mirror in the long dict (≈L426).
5. `from_dict()` — next to the `ignoreLogic` parsing (≈L587–588 short, ≈L635–636 long):
   ```python
   if "openingTradeMode" in short:
       _v = str(short["openingTradeMode"]).strip().upper()
       config.short.opening_trade_mode = _v if _v in OPENING_TRADE_MODES else "BOTH"
   ```
   (Normalize-to-BOTH here is defense-in-depth; the route rejects invalid values with 400 — see 1.2.)
6. Helper (module level, `config.py` or `types.py` — put it in `config.py` to avoid touching types):
   ```python
   def opening_option_type(mode: str) -> "OptionType":
       from app.strategy.types import OptionType
       return {"CE_ONLY": OptionType.CE, "PE_ONLY": OptionType.PE}.get(mode, OptionType.STR)
   ```

### 1.2 `pythonbackend/app/routes/strategy_routes.py` (PUT `/api/v1/strategy/config`, handler starts ≈L283)

Before the `from_dict` merge (near the other early validations, after the LIVE-mode block ≈L306–324), add an enum check on the incoming payload:

```python
for _sec in ("short", "long"):
    _m = (payload.get(_sec) or {}).get("openingTradeMode")
    if _m is not None and str(_m).strip().upper() not in OPENING_TRADE_MODES:
        raise HTTPException(400, detail={"error": "OPENING_TRADE_MODE_INVALID", "section": _sec, "value": _m})
```

Do **not** touch: structural comparator (L378–390), `_preflight_symbols` (L152–195), `scope_fingerprint` — per audit R4.

### 1.3 Unit tests — new file `pythonbackend/tests/test_opening_trade_mode_config.py`

Style: mirror `tests/test_automation_settings.py` / `test_config_integrity_merge.py` (pytest + FastAPI TestClient where routes are involved).

| Test | Assertion |
|---|---|
| `test_default_is_both` | Fresh `StrategyConfig()` → both sections `opening_trade_mode == "BOTH"` |
| `test_round_trip` | Set `CE_ONLY` (short) / `PE_ONLY` (long) → `to_dict()` emits `openingTradeMode` keys → `from_dict(to_dict())` preserves values |
| `test_old_json_loads_as_both` | `from_dict` on a dict WITHOUT the new keys (copy the shape of `data/strategy_config_nifty.json`) → `"BOTH"` both sections |
| `test_unknown_value_normalizes` | `from_dict` with `"openingTradeMode": "CE"` (bad value) → `"BOTH"` |
| `test_case_insensitive` | `"ce_only"` → accepted as `CE_ONLY` (route and from_dict) |
| `test_put_rejects_invalid` | PUT config with `short.openingTradeMode="SINGLE"` → 400, `error == "OPENING_TRADE_MODE_INVALID"`; config on disk unchanged |
| `test_put_accepts_and_persists` | PUT with `CE_ONLY` → 200; GET returns it; `data/strategy_config_<idx>.json` contains the key (tmp dir fixture) |
| `test_stale_client_resets_to_both` | PUT payload omitting the key after it was `CE_ONLY` → value becomes `BOTH` (pins the accepted stale-client behavior, audit R4) |
| `test_opening_option_type_mapping` | `BOTH→STR`, `CE_ONLY→CE`, `PE_ONLY→PE`, garbage→STR |
| `test_save_load_disk_round_trip` | `save_to_disk`/`load_from_disk` (tmp path) preserves the field |

**Exit gate:** all above green + `tests/test_config_integrity_merge.py` green unmodified (proves merge-only persistence is unaffected).

---

## Phase 2 — Resolver + opening-entry execution (PAPER) — the core phase

### 2.1 NEW `pythonbackend/app/strategy/leg_pricing.py` (~50 lines)

Mirror the semantics of `app/strategy/manual_price_resolver.py::resolve_manual_ltp` (L27–57): fail-closed `None`, never fall back to the combined price for a single leg.

```python
from app.strategy.types import OptionType

def resolve_trade_price(strike, option_type: OptionType) -> float | None:
    """Price for a strategy trade by its instrument. STR -> combined synthetic close;
    CE -> strike.ce_close; PE -> strike.pe_close. Fail-closed None if unavailable/<=0."""

def resolve_forced_entry_price(strike, option_type: OptionType) -> float | None:
    """Opening (tick-path) forced-entry price. STR -> ce_first_session_ltp + pe_first_session_ltp
    (both required); CE -> ce_first_session_ltp; PE -> pe_first_session_ltp. Fail-closed None."""
```

Rules: treat `None` and `<= 0` as unavailable. No imports from runner/execution (pure functions over `StrikeState` duck-type).

### 2.2 `pythonbackend/app/adapters/paper_adapter.py`

`open_strategy_trade(...)` (L77): add keyword param `option_type: OptionType = OptionType.STR`; replace the hardcoded value at the `create_trade(...)` call (**L138** `option_type=OptionType.STR` → `option_type=option_type`). Nothing else changes (entry snapshot at L179–186 already records `ceClose`/`peClose`).

### 2.3 `pythonbackend/app/strategy/strategy_runner.py` — six precise edits

**(a) `_execute_entry` signature** (≈L3816): add `opening_mode: str | None = None`.
Inside, before price selection (≈L3856):
```python
opt_type = opening_option_type(opening_mode) if opening_mode else OptionType.STR
```
Price selection (replaces the single L3857 line, preserving override precedence):
```python
if override_entry_price is not None:
    effective_price = override_entry_price
elif opt_type is not OptionType.STR:
    effective_price = resolve_trade_price(strike, opt_type)
    if effective_price is None:
        # fail-closed: no trade. forced_entry_used latch semantics inherited (audit R2 note).
        <existing blocked-entry logging pattern> "LEG_PRICE_UNAVAILABLE"
        return
else:
    effective_price = strike.close   # unchanged path — I2
```
Pass through: add `option_type=opt_type` to the `execution_service.execute_entry(...)` kwargs (≈L3907–3919).

**(b) Candle-path short caller** (≈L1052–1064, where `reason == "short_entry_ignore_logic"` latches `forced_entry_used`): pass
`opening_mode=self.config.short.opening_trade_mode if reason == "short_entry_ignore_logic" else None` into the subsequent `_execute_entry` call. **(c)** Mirror for long (≈L1162–1172, `long_entry_ignore_logic`, `self.config.long.opening_trade_mode`).

**(d) Tick-path forced entry, short** (≈L2596–2639): compute the forced price with the resolver instead of the inline CE+PE sum (≈L2623–2627):
```python
_ot = opening_option_type(self.config.short.opening_trade_mode)
forced_open_price = resolve_forced_entry_price(strike, _ot)
if forced_open_price is None: <log LEG_PRICE_UNAVAILABLE; skip>   # latch behavior unchanged
```
and pass `opening_mode=self.config.short.opening_trade_mode` into the `_execute_entry(..., override_entry_price=forced_open_price, is_forced_entry=True)` call at ≈L2639. **(e)** Mirror for long (≈L2665+, ≈L2694–2698). The both-legs *session-validity* gate at L2556–2568 stays untouched (I5).

**(f) MTM sync** (**L2384–2387**): replace `_trade.current_price = strike.close` with:
```python
_px = resolve_trade_price(strike, _trade.option_type)
if _px is not None:
    _trade.current_price = _px      # None => keep last known price (skip tick)
```

**(g) Exit settlement sites** — replace `exit_price = strike.close` with resolver-by-trade at each:

| Site | Anchor | `None` fallback |
|---|---|---|
| `_execute_exit` | L4009 | skip exit this tick, retry (log once) |
| `_evaluate_row_risk_controls` | L2775 | skip evaluation this tick |
| `_square_off_all` | L4506 | `trade.current_price` + WARN (square-off must complete) |
| `_mtm_squareoff_strategy_single` | ≈L5091 | `trade.current_price` + WARN |
| `_live_square_off_all` / `_live_squareoff_row` | L4584 / L4630 | LIVE books from fills; the paper-side placeholder uses `trade.current_price` + WARN |

### 2.4 `pythonbackend/app/services/execution_service.py` (paper part only this phase)

`execute_entry(**kwargs)` (L95–118) is a pass-through — `option_type` flows to the paper adapter automatically. Verify no `**kwargs` filtering; no code change expected on the PAPER path.

### 2.5 Unit tests

**NEW `tests/test_leg_pricing.py`:**

| Test | Assertion |
|---|---|
| `test_resolve_trade_price_matrix` | STR→`ce_close+pe_close`-based `strike.close`; CE→`ce_close`; PE→`pe_close` (fake StrikeState) |
| `test_resolve_fail_closed` | missing/0/negative leg price → `None` for that leg; STR with one leg missing → `None` |
| `test_forced_entry_price_matrix` | STR→sum of first-session LTPs (both required); CE/PE→that leg's first-session LTP; missing → `None` |

**NEW `tests/test_opening_trade_execution.py`** (harness: reuse the runner-fixture style of `tests/test_strategy_scope_guard.py` — construct runner + strikes + config in-memory, drive `_process_bar`/tick helpers with synthetic data; parametrize `["CE_ONLY", "PE_ONLY"]` where marked ⊕):

| Test | Assertion |
|---|---|
| `test_both_mode_golden` (**I1 gate**) | mode=BOTH + ignore_logic=True: opening trade `option_type==STR`, `entry_price==strike.close`; identical to a run on the pre-change code path (pin exact values) |
| `test_opening_entry_instrument` ⊕ | ignore_logic=True, mode=CE_ONLY: candle-path opening trade has `option_type==CE`, `entry_price==strike.ce_close` |
| `test_second_entry_is_straddle` ⊕ | after opening trade exits, next signal entry same session → `option_type==STR` at `strike.close` (I2 + consumption) |
| `test_next_day_reset` ⊕ | `strike.reset_day()` (the L220 reset) → forced entry available again; new opening trade honors mode |
| `test_ignore_logic_disabled_mode_inert` ⊕ | ignore_logic=False, mode=CE_ONLY: all entries STR (I2) — the mode has zero runtime effect |
| `test_tick_forced_entry_price` ⊕ | tick-path forced entry: `entry_price == ce_first_session_ltp` (not the CE+PE sum); both-legs validity gate still required |
| `test_leg_price_unavailable_blocks` ⊕ | `ce_close=None` at opening entry → no trade created, `LEG_PRICE_UNAVAILABLE` logged, engine continues |
| `test_mtm_tracks_leg` ⊕ | CE trade active; move `ce_close` and `pe_close` independently → `trade.current_price` follows `ce_close` only; `floating_pnl` correct sign/magnitude for SHORT and LONG |
| `test_mtm_skip_on_none` | leg price momentarily None → `current_price` unchanged (no crash, no combined fallback) |
| `test_exit_settles_at_leg` ⊕ | SL-style exit on CE trade → `exit_price==ce_close`, `realized_pnl=(entry-exit)*lots*lot_size` (short) |
| `test_row_risk_settles_at_leg` ⊕ | rupee target hit on CE trade → closed at `ce_close` (extends `test_strategy_row_risk_controls` fixture pattern) |
| `test_square_off_fallback` | force square-off with leg price None → closes at `trade.current_price`, WARN logged |
| `test_persistence_round_trip` ⊕ | save → `load_active_trades` → `option_type` rehydrates as CE/PE (db/models.py L190 path; no schema change) |
| `test_long_direction_mirror` | one CE_ONLY case with the LONG (buy) direction — sign conventions correct |

**Exit gate:** all above + full existing suite green, **especially unmodified**: `test_strategy_scope_guard.py`, `test_strategy_row_risk_controls.py`, `test_strategy_row_sl_target_runtime.py`, `test_mtm_scope_isolation.py`, `test_mtm_single_leg_pnl.py`, `characterization/*` (no snapshot shape changed).

---

## Phase 3 — LIVE leg builder (only exercised for LIVE opening trades)

### 3.1 `pythonbackend/app/services/execution_service.py`

1. **`_build_live_legs`** (L251–285): accept `option_type: OptionType = OptionType.STR`. Replace the fixed pair loop (**L275–276**) with:
   ```python
   _pairs = {OptionType.STR: [("CE", ce_close_src), ("PE", pe_close_src)],
             OptionType.CE:  [("CE", ce_close_src)],
             OptionType.PE:  [("PE", pe_close_src)]}[option_type]
   ```
   `group_id`/`correlation_id` construction unchanged (a group of 1 is valid — audit §4.3 evidence).
2. **`_live_two_leg`** (L326–385): derive success from `len(legs)` — all-of-N ACK (`_accepted` L367–368 already iterates; remove any literal `2`). `_partial_fail_closed` (L296–324): with `len(legs)==1`, a failure is a clean reject (no sibling to flatten) — guard the flatten loop with "only ACK'd siblings".
3. **`_live_entry`** (L438–462): read `option_type` from kwargs (default STR), pass to `_build_live_legs`; the pass-through to `open_strategy_trade(**kwargs)` already carries it (Phase 2.2 signature).
4. **`_live_exit`** (L464–479): build exit legs from `trade.option_type` (look up the trade — it is already fetched for `_mark_exit_pending`), so a CE-only position exits one leg.

### 3.2 Unit tests — extend existing live suites (do not fork new harnesses)

| Test (file) | Assertion |
|---|---|
| `test_build_live_legs_single` (`test_live7a_t2b_order_builder.py`) | CE: exactly 1 leg, LIMIT price from `ce_close` (never combined), correlation `_CE`, same group_id shape; PE mirror; STR: byte-identical legs to current expectations (**I1**) |
| `test_single_leg_ack_success` (`test_live7a_t2c_two_leg_gate.py` area) | 1-leg group: ACK → success; no `ACTIVE_ORDER_PRESENT` self-block |
| `test_single_leg_reject_clean` | 1-leg submit failure → rejected result, no flatten attempted, no reconciliationRequired |
| `test_two_leg_unchanged` | existing two-leg gate/partial-fail tests pass unmodified (**I1**) |
| `test_live_exit_single_leg` (`test_live_fill_bridge.py`) | CE trade exit books from the single leg's fills; `_all_filled` true with 1 summary; entry-confirm sum-of-legs degenerates to the one leg |

**Exit gate:** entire `test_live*` family green; only the tests named above are new/extended.

---

## Phase 4 — Replay parity

### 4.1 `pythonbackend/app/replay/models.py`
`ReplayTrade` (L253–265): add `option_type: str = "STR"` (string, matching replay's plain-dataclass style).

### 4.2 `pythonbackend/app/replay/trade_simulator.py`
At the IGNORE_LOGIC entries (short **L239–249**, long **L292–302**): set `option_type` from `short_cfg/long_cfg.opening_trade_mode` (map via `opening_option_type(...).value`); entry price for CE_ONLY/PE_ONLY = the candle's embedded `ce_close`/`pe_close` (present in every synthetic candle — `data_engine.py` L269–281); `_close` (L125–137) prices that trade's exit from the same embeds. All non-IGNORE_LOGIC simulated trades untouched (STR at straddle close). Tick-path forced entry remains unmodelled (existing, documented at L58–59).

### 4.3 Unit tests — NEW `tests/test_replay_opening_trade_mode.py`

| Test | Assertion |
|---|---|
| `test_replay_both_bit_identical` (**I1**) | Fixed candle fixture, mode=BOTH: `ReplayTrade` list identical (prices, times, pnl) to pre-change golden |
| `test_replay_ce_only_pricing` | mode=CE_ONLY: the IGNORE_LOGIC trade has `option_type=="CE"`, entry == candle `ce_close` embed, exit == exit-candle `ce_close` embed; subsequent simulated trades are STR |
| `test_replay_missing_embed_skips` | candle without leg embeds (legacy fixture) → IGNORE_LOGIC entry skipped with reason, sim continues |

**Exit gate:** above + `characterization/test_replay.py` / `test_session_replay.py` green unmodified.

---

## Phase 5 — UI + docs + final sweep

### 5.1 `trading-ui/components/StrategySettingsModal.tsx`

1. State (near `ignoreLogicShort` L159 / `ignoreLogicLong` L182):
   ```ts
   const [openingTradeModeShort, setOpeningTradeModeShort] = useState<'BOTH'|'CE_ONLY'|'PE_ONLY'>('BOTH');
   const [openingTradeModeLong,  setOpeningTradeModeLong]  = useState<'BOTH'|'CE_ONLY'|'PE_ONLY'>('BOTH');
   ```
2. Hydration (`fetchConfig`, near L366 / L394): `setOpeningTradeModeShort(config.short.openingTradeMode ?? 'BOTH')`; long mirror.
3. Payload (`handleSave`, short block ≈L521, long ≈L545): add `openingTradeMode: openingTradeModeShort` / `...Long`.
4. Rendering — **visually subordinate** (refinement #2), directly beneath each Ignore Logic checkbox (short block **L1405–1425**, long **L1585–1605**):
   - Indented container (`marginLeft` aligned under the checkbox label), muted label `Opening trade:` (`color: var(--text-lo)`, smaller font).
   - Three-segment control, house `.seg-dark` pattern: labels `BOTH | CE | PE` → values `BOTH | CE_ONLY | PE_ONLY`.
   - `disabled` + `opacity: 0.45` + `title="Enable 'Ignore Logic & Consider Start Time' to use this"` whenever the parent checkbox is unchecked. Do **not** auto-reset the value on disable — it is inert by definition (I2) and the user's choice survives toggling.
5. No other components change (AccountSummary already renders CE/PE entry columns from `optionType` — zero work; audit R6).

### 5.2 Docs
- `.claude/agents/shared-context.md`: add one note under the locked rules: "openingTradeMode (BOTH|CE_ONLY|PE_ONLY) affects ONLY the ignore_logic opening entry's execution instrument; signals/indicators/exits remain on the synthetic straddle; consumption rides `forced_entry_used`."
- Operator note (README or settings tooltip): point-based SL/TGT/TSL for the single-leg opening trade still evaluate on the straddle series (≈2× the leg's tempo); rupee row-risk controls are leg-accurate.

### 5.3 Manual QA checklist (no frontend test infra exists — deliberate, audit §13-9)
1. Ignore Logic OFF → selector visibly subordinate, greyed, tooltip shows; saving works; no runtime effect.
2. Ignore Logic ON + CE → opening trade appears in AccountSummary with entry under the **CE** column, `-` under PE; STRATEGY MTM moves with CE only.
3. Same session second entry → normal straddle row (both columns as today for STR).
4. Next day → opening trade honors selector again.
5. Stale tab (old bundle) saving config → mode resets to BOTH (expected, pinned by test).
6. PAPER pill/behavior unchanged throughout.

**Exit gate:** full backend suite + characterization + parity green; manual QA checklist signed off in PAPER across one live-market session.

---

## 6. Execution order & sizing

| Phase | Depends on | Size | Parallelizable |
|---|---|---|---|
| 1 Config | — | S | — |
| 2 Resolver + PAPER | 1 | M (the bulk) | — |
| 3 LIVE | 2 | S–M | with 4 |
| 4 Replay | 2 | S | with 3 |
| 5 UI + docs | 1 (UI), 2 (E2E demo) | S | final |

Suggested PRs = one per phase (5 PRs). Every PR runs the **I1 golden regression** (`test_both_mode_golden`, `test_build_live_legs_single` STR case, `test_replay_both_bit_identical` once they exist) plus the untouched-suite list in each phase's exit gate.

## 7. Complete new/modified file list

**New:** `app/strategy/leg_pricing.py` · `tests/test_opening_trade_mode_config.py` · `tests/test_leg_pricing.py` · `tests/test_opening_trade_execution.py` · `tests/test_replay_opening_trade_mode.py`.
**Modified:** `app/strategy/config.py` · `app/routes/strategy_routes.py` (validation block only) · `app/adapters/paper_adapter.py` (signature + 1 line) · `app/strategy/strategy_runner.py` (edits 2.3 a–g only) · `app/services/execution_service.py` (Phase 3 only) · `app/replay/models.py` · `app/replay/trade_simulator.py` · `trading-ui/components/StrategySettingsModal.tsx` · `.claude/agents/shared-context.md` · extended tests: `test_live7a_t2b/t2c` area, `test_live_fill_bridge.py`.
**Everything else in the repository: untouched** (see Invariants I3/I5/I6).

## 8. Rollback

Config keys are additive and ignored by old code (`from_dict` unknown-key tolerance — audit §1.3): deploying the previous build is a clean rollback; CE/PE trades already written remain readable (old `OptionType(row)` rehydration accepts CE/PE — db/models.py L190) but would be MTM-priced at the combined close by old code — **flatten any open single-leg opening trade before rolling back** (one line in the runbook).

*End of implementation plan. Build proceeds Phase 1 → 5; the audit (v2.1) is the authoritative design reference.*
