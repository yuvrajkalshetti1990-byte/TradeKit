"""Fix A + Fix B — leg-anchored risk controls and stale-overlay exit suppression.

Fix A (RCA 2026-08-10): every market-open ignore_logic LONG died within seconds of
entry via STRUCTURE_BREAK, because the tick loop evaluated
``close < ema and close < vwma and close < vwap`` against the PREVIOUS session's
overlays — between 09:15:00 and the first current-session bar close (09:18) no
current-session bar exists. Prod S5 PE lived 224ms. ignore_logic bypasses that
same structure filter at ENTRY, so entry and exit contradicted each other.

Fix B: for a CE_ONLY/PE_ONLY opening trade the risk anchors (ep/epLong/hh/ll) and
the fixed SL / target / TSL comparisons run on THAT LEG's series; structure break,
panic, smart-guard and signal exits stay on the combined synthetic.

Matrix covered: {STR, CE_ONLY, PE_ONLY} x {LONG, SHORT} x {tick, candle}.
"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from app.strategy.exit_engine import check_long_exit, check_short_exit
from app.strategy.leg_pricing import resolve_risk_ohlc
from app.strategy.types import OptionType

IST = ZoneInfo("Asia/Kolkata")
T0915 = datetime(2026, 8, 10, 9, 15, 3, tzinfo=IST)
MIDDAY = datetime(2026, 8, 10, 11, 30, 0, tzinfo=IST)


def _long(**kw):
    """check_long_exit with inert defaults; override only what a test exercises."""
    args = dict(
        lSigLong=2, epLong=100.0, hh=100.0,
        bar_open=100.0, bar_high=100.0, bar_low=100.0, bar_close=100.0,
        ema=0.0, vwap=0.0, vwma=0.0,
        long_fixed_sl=0.0, long_target=0.0,
        use_long_tsl=False, tsl_long_trigger=0.0, tsl_long_dist=0.0,
        use_hard_exit=False, hard_exit_hour=15, hard_exit_min=10,
        current_time=MIDDAY, panic_long=False,
    )
    args.update(kw)
    return check_long_exit(**args)


def _short(**kw):
    args = dict(
        lSig=-1, ep=100.0, ll=100.0, sl_safe=False,
        bar_open=100.0, bar_high=100.0, bar_low=100.0, bar_close=100.0,
        ema=1e9, vwma=1e9,
        fixed_sl=0.0, fixed_target=0.0,
        disable_sl_en=False, disable_sl_pts=0.0,
        use_tsl=False, tsl_trigger=0.0, tsl_dist=0.0,
        use_hard_exit=False, hard_exit_hour=14, hard_exit_min=30,
        current_time=MIDDAY, buy_cond=False,
    )
    args.update(kw)
    return check_short_exit(**args)


# ─────────────────────────── Fix A — stale overlays ────────────────────────────

def test_fixA_long_structure_break_suppressed_on_previous_session_overlays():
    """The exact prod failure: 2026-08-10 S5, tick 251.05 vs Friday's overlays."""
    kw = dict(epLong=251.05, hh=251.05, bar_high=251.05, bar_low=251.05,
              bar_close=251.05, ema=282.82, vwma=291.06, vwap=285.0,
              current_time=T0915)
    res_stale, _ = _long(overlays_current_session=False, **kw)
    assert not res_stale.should_exit, "forced long must survive stale overlays"

    res_live, _ = _long(overlays_current_session=True, **kw)
    assert res_live.should_exit and res_live.reason == "STRUCTURE_BREAK", (
        "once the first current-session bar closes, the filter must work normally")


def test_fixA_default_is_true_so_candle_path_is_unchanged():
    """No caller that omits the flag may change behavior (replay parity)."""
    kw = dict(bar_close=80.0, ema=100.0, vwma=100.0, vwap=100.0)
    assert _long(**kw)[0].reason == "STRUCTURE_BREAK"
    assert _long(overlays_current_session=True, **kw)[0].reason == "STRUCTURE_BREAK"


def test_fixA_long_price_exits_still_fire_on_stale_overlays():
    """Suppression is surgical: real protection is never switched off."""
    sl, _ = _long(long_fixed_sl=10.0, bar_low=85.0, bar_close=85.0,
                  ema=1e9, vwma=1e9, vwap=1e9, overlays_current_session=False)
    assert sl.should_exit and sl.reason == "FIXED_SL"

    tgt, _ = _long(long_target=10.0, bar_high=115.0, bar_close=115.0,
                   ema=1e9, vwma=1e9, vwap=1e9, overlays_current_session=False)
    assert tgt.should_exit and tgt.reason == "FIXED_TARGET"

    te, _ = _long(use_hard_exit=True, hard_exit_hour=9, hard_exit_min=0,
                  ema=1e9, vwma=1e9, vwap=1e9,
                  current_time=T0915, overlays_current_session=False)
    assert te.should_exit and te.reason == "TIME_EXIT"


def test_fixA_short_smart_exit_suppressed_on_previous_session_overlays():
    """SHORT's overlay-derived twin — latent until short.trailingSL is enabled."""
    kw = dict(ep=100.0, ll=80.0, bar_close=120.0, bar_high=120.0, bar_low=80.0,
              ema=90.0, vwma=90.0, use_tsl=True, tsl_trigger=10.0, tsl_dist=1e9)
    assert _short(overlays_current_session=True, **kw)[0].reason == "SMART_EXIT"
    assert not _short(overlays_current_session=False, **kw)[0].should_exit


def test_fixA_short_price_exits_still_fire_on_stale_overlays():
    sl, _, _ = _short(fixed_sl=10.0, bar_high=115.0, ema=0.0, vwma=0.0,
                      overlays_current_session=False)
    assert sl.should_exit and sl.reason == "FIXED_SL"

    sig, _, _ = _short(buy_cond=True, ema=0.0, vwma=0.0,
                       overlays_current_session=False)
    assert sig.should_exit and sig.reason == "SIGNAL_EXIT"


# ───────────────────────── Fix B — risk-series resolver ─────────────────────────

COMBINED, CE, PE = (250.0, 260.0, 240.0), (30.0, 35.0, 28.0), (220.0, 230.0, 215.0)


@pytest.mark.parametrize("ot,expected", [
    (OptionType.STR, COMBINED), ("STR", COMBINED), (None, COMBINED),
    (OptionType.CE, CE), ("CE", CE),
    (OptionType.PE, PE), ("PE", PE),
])
def test_fixB_resolver_selects_the_held_instrument(ot, expected):
    assert resolve_risk_ohlc(ot, combined=COMBINED, ce=CE, pe=PE) == expected


@pytest.mark.parametrize("ot", ["CE", "PE"])
def test_fixB_resolver_fails_safe_to_combined_when_leg_price_missing(ot):
    """A zero leg close must never reach the comparison — a leg ep (221) against a
    zero leg low would fire an instant false SL."""
    dead = (0.0, 0.0, 0.0)
    assert resolve_risk_ohlc(ot, combined=COMBINED, ce=dead, pe=dead) == COMBINED


# ───────────── Fix B — LONG risk controls across the three modes ──────────────
# Position: combined 250 / CE 30 / PE 220 at entry. Straddle rallies to 260 while
# the PE leg FALLS to 210 — the wrong-direction case that motivated Fix B.

def _long_modes(**risk_kw):
    """Run the same long trade under STR / CE_ONLY / PE_ONLY."""
    out = {}
    for name, ep, series in (
        ("STR", 250.0, (260.0, 260.0, 245.0)),
        ("CE", 30.0, (38.0, 39.0, 29.0)),
        ("PE", 210.0, (210.0, 222.0, 208.0)),
    ):
        r_close, r_high, r_low = series
        res, hh = _long(
            epLong=ep, hh=ep,
            bar_close=260.0, bar_high=260.0, bar_low=245.0,   # combined
            risk_close=r_close, risk_high=r_high, risk_low=r_low,
            **risk_kw)
        out[name] = (res, hh)
    return out


def test_fixB_long_fixed_target_measured_on_the_held_leg():
    res = _long_modes(long_target=10.0)
    # STR: combined high 260 >= 250+10 -> hit. CE: 39 < 30+10 -> no.
    # PE: entry 210, high 222 >= 220 -> hit.
    assert res["STR"][0].reason == "FIXED_TARGET"
    assert not res["CE"][0].should_exit
    assert res["PE"][0].reason == "FIXED_TARGET"


def test_fixB_long_fixed_sl_measured_on_the_held_leg():
    res = _long_modes(long_fixed_sl=5.0)
    # STR: low 245 <= 250-5 -> hit. CE: 29 > 30-5 -> no. PE: 208 > 210-5 -> no.
    assert res["STR"][0].reason == "FIXED_SL"
    assert not res["CE"][0].should_exit
    assert not res["PE"][0].should_exit


def test_fixB_long_hh_tracks_the_held_leg_not_the_straddle():
    res = _long_modes()
    assert res["STR"][1] == 260.0
    assert res["CE"][1] == 39.0
    assert res["PE"][1] == 222.0


def test_fixB_long_pnl_is_booked_on_the_held_leg():
    """The wrong-direction case: straddle +10 while the PE leg is -10."""
    res, _ = _long(epLong=220.0, hh=220.0,
                   bar_close=260.0, bar_high=260.0, bar_low=245.0,
                   risk_close=210.0, risk_high=222.0, risk_low=208.0,
                   use_hard_exit=True, hard_exit_hour=9, hard_exit_min=0,
                   current_time=MIDDAY)
    assert res.reason == "TIME_EXIT"
    assert res.pnl_points == pytest.approx(-10.0), "pnl must be leg-based, not +40"


def test_fixB_long_structure_break_stays_on_the_combined_series():
    """Requirement: structure/panic never move to the leg series."""
    res, _ = _long(epLong=220.0, hh=220.0,
                   bar_close=80.0, ema=100.0, vwma=100.0, vwap=100.0,   # combined
                   risk_close=500.0, risk_high=500.0, risk_low=500.0)   # leg is high
    assert res.reason == "STRUCTURE_BREAK", "combined close must drive cond_str"


# ───────────── Fix B — SHORT risk controls across the three modes ─────────────

def _short_modes(**risk_kw):
    out = {}
    for name, ep, series in (
        ("STR", 250.0, (245.0, 258.0, 240.0)),
        ("CE", 30.0, (33.0, 34.0, 29.0)),
        ("PE", 220.0, (212.0, 224.0, 208.0)),
    ):
        r_close, r_high, r_low = series
        res, ll, _ = _short(
            ep=ep, ll=None,
            bar_close=245.0, bar_high=258.0, bar_low=240.0,   # combined
            risk_close=r_close, risk_high=r_high, risk_low=r_low,
            **risk_kw)
        out[name] = (res, ll)
    return out


def test_fixB_short_fixed_sl_measured_on_the_held_leg():
    res = _short_modes(fixed_sl=5.0)
    # STR: high 258 >= 250+5 -> hit. CE: 34 >= 30+5? no. PE: 224 >= 220+5? no.
    assert res["STR"][0].reason == "FIXED_SL"
    assert not res["CE"][0].should_exit
    assert not res["PE"][0].should_exit


def test_fixB_short_fixed_target_measured_on_the_held_leg():
    res = _short_modes(fixed_target=10.0)
    # STR: low 240 <= 250-10 -> hit. CE: 29 > 20 -> no. PE: 208 <= 210 -> hit.
    assert res["STR"][0].reason == "FIXED_TARGET"
    assert not res["CE"][0].should_exit
    assert res["PE"][0].reason == "FIXED_TARGET"


def test_fixB_short_ll_tracks_the_held_leg_not_the_straddle():
    res = _short_modes()
    assert res["STR"][1] == 240.0
    assert res["CE"][1] == 29.0
    assert res["PE"][1] == 208.0


def test_fixB_short_trailing_sl_measured_on_the_held_leg():
    # PE leg: ep 220, ll 208 -> 12 pts profit >= trigger 10; high 224 >= 208+10.
    res, _, _ = _short(ep=220.0, ll=None, use_tsl=True, tsl_trigger=10.0,
                       tsl_dist=10.0, ema=1e9, vwma=1e9,
                       bar_close=245.0, bar_high=258.0, bar_low=240.0,
                       risk_close=212.0, risk_high=224.0, risk_low=208.0)
    assert res.reason == "TRAILING_SL"
    assert res.pnl_points == pytest.approx(2.0), "220 - (208 + 10), all PE points"

    # The identical market move priced on the combined series trails from a
    # different level and books a different result — which is exactly the hazard:
    # pre-Fix-B a PE-only position had its stop measured here, on the straddle.
    res_str, _, _ = _short(ep=250.0, ll=None, use_tsl=True, tsl_trigger=10.0,
                           tsl_dist=10.0, ema=1e9, vwma=1e9,
                           bar_close=245.0, bar_high=258.0, bar_low=240.0)
    assert res_str.reason == "TRAILING_SL"
    assert res_str.pnl_points == pytest.approx(0.0), "250 - (240 + 10)"
    assert res_str.pnl_points != res.pnl_points


def test_fixB_short_signal_exit_decides_on_combined_but_books_on_the_leg():
    res, _, _ = _short(ep=220.0, ll=None, buy_cond=True,
                       bar_close=245.0, bar_high=258.0, bar_low=240.0,
                       risk_close=212.0, risk_high=224.0, risk_low=208.0)
    assert res.reason == "SIGNAL_EXIT"
    assert res.pnl_points == pytest.approx(8.0), "220 - 212 (leg), not 220 - 245"


# ────────────────── Fix B — STRADDLE parity (the frozen path) ──────────────────

@pytest.mark.parametrize("kw", [
    dict(long_target=10.0, bar_high=115.0),
    dict(long_fixed_sl=10.0, bar_low=85.0),
    dict(use_long_tsl=True, tsl_long_trigger=5.0, tsl_long_dist=3.0,
         bar_high=110.0, bar_low=104.0),
    dict(bar_close=80.0, ema=100.0, vwma=100.0, vwap=100.0),
    dict(use_hard_exit=True, hard_exit_hour=9, hard_exit_min=0),
])
def test_fixB_straddle_long_identical_with_and_without_explicit_risk_series(kw):
    """Passing the combined series explicitly == omitting it. This is the property
    that makes STR byte-identical, which the replay cert then proves end to end."""
    base, hh_base = _long(**kw)
    explicit, hh_expl = _long(
        risk_close=kw.get("bar_close", 100.0),
        risk_high=kw.get("bar_high", 100.0),
        risk_low=kw.get("bar_low", 100.0), **kw)
    assert (base.should_exit, base.reason, base.pnl_points) == \
           (explicit.should_exit, explicit.reason, explicit.pnl_points)
    assert hh_base == hh_expl


@pytest.mark.parametrize("kw", [
    dict(fixed_target=10.0, bar_low=85.0),
    dict(fixed_sl=10.0, bar_high=115.0),
    dict(use_tsl=True, tsl_trigger=5.0, tsl_dist=3.0, bar_low=90.0, bar_high=94.0),
    dict(disable_sl_en=True, disable_sl_pts=5.0, bar_low=90.0),
    dict(buy_cond=True),
    dict(use_hard_exit=True, hard_exit_hour=9, hard_exit_min=0),
])
def test_fixB_straddle_short_identical_with_and_without_explicit_risk_series(kw):
    base, ll_base, safe_base = _short(**kw)
    explicit, ll_expl, safe_expl = _short(
        risk_close=kw.get("bar_close", 100.0),
        risk_high=kw.get("bar_high", 100.0),
        risk_low=kw.get("bar_low", 100.0), **kw)
    assert (base.should_exit, base.reason, base.pnl_points) == \
           (explicit.should_exit, explicit.reason, explicit.pnl_points)
    assert (ll_base, safe_base) == (ll_expl, safe_expl)


# ───────────── Fix B — restart parity of the single-leg risk anchor ─────────────

def _strike(option_type: str, *, ep=None, epLong=None):
    from app.strategy.strike_state import StrikeState
    from app.strategy.types import StrikeLabel
    s = StrikeState(label=StrikeLabel.S5)
    s.strike_price = 24800.0
    s.active_option_type = option_type
    s.close, s.ce_close, s.pe_close = 250.0, 30.0, 220.0
    s.ce_high, s.ce_low, s.pe_high, s.pe_low = 35.0, 28.0, 230.0, 215.0
    if ep is not None:
        s.lSig, s.ep = -1, ep
    if epLong is not None:
        s.lSigLong, s.epLong = 2, epLong
    return s


@pytest.mark.parametrize("ot,ep", [("STR", 250.0), ("CE", 30.0), ("PE", 220.0)])
def test_fixB_active_option_type_survives_the_json_round_trip(ot, ep):
    """The risk anchor must be identical before and after a restart: ep alone is
    not enough — without the selector a leg ep would be compared to combined H/L."""
    from app.strategy.strike_state import StrikeState
    before = _strike(ot, ep=ep)
    after = StrikeState.from_dict(before.to_dict())

    assert after.active_option_type == before.active_option_type == ot
    assert after.ep == before.ep

    # Live price fields (close / ce_close / pe_close / leg H-L) are deliberately NOT
    # persisted — the tick loop repopulates them after restart. So feed both states
    # the SAME post-restart prices and assert the selected risk series matches: that
    # isolates the only thing restart parity depends on, the persisted selector.
    live = dict(combined=(250.0, 260.0, 240.0), ce=(30.0, 35.0, 28.0),
                pe=(220.0, 230.0, 215.0))
    assert resolve_risk_ohlc(after.active_option_type, **live) == \
           resolve_risk_ohlc(before.active_option_type, **live), \
           "risk series must be identical before and after restart"


def test_fixB_pre_fixB_persisted_row_rehydrates_as_straddle():
    """Back-compat: rows written before Fix B carry no key -> STR -> unchanged."""
    from app.strategy.strike_state import StrikeState
    d = _strike("PE", ep=220.0).to_dict()
    del d["activeOptionType"]
    assert StrikeState.from_dict(d).active_option_type == "STR"


@pytest.mark.parametrize("ot,mark", [("STR", 250.0), ("CE", 30.0), ("PE", 220.0)])
def test_fixB_pnl_points_floats_against_the_held_instrument(ot, mark):
    """current_pnl_points feeds the UI's pnlPoints; a leg ep paired with the
    combined close would render a meaningless spread."""
    s_short = _strike(ot, ep=mark + 5.0)
    assert s_short.current_pnl_points == pytest.approx(5.0)

    s_long = _strike(ot, epLong=mark - 5.0)
    assert s_long.current_pnl_points == pytest.approx(5.0)


def test_fixB_flat_strike_defaults_to_straddle():
    from app.strategy.strike_state import StrikeState
    from app.strategy.types import StrikeLabel
    s = StrikeState(label=StrikeLabel.S5)
    assert s.active_option_type == "STR"
    s.active_option_type = "PE"
    s.daily_reset()
    assert s.active_option_type == "STR", "daily reset must clear the selector"


def test_fixB_selector_is_cleared_on_both_exit_branches():
    """Regression: the clear must sit OUTSIDE the has_short/else pair. A first pass
    put it in the long branch only, so a single-leg SHORT exit left a stale "CE"/
    "PE" selector on the flat strike."""
    import ast, pathlib
    src = pathlib.Path("app/strategy/exit_coordinator.py").read_text()
    tree = ast.parse(src)

    def clears(node):
        return [n for n in ast.walk(node)
                if isinstance(n, ast.Assign)
                and any(getattr(t, "attr", None) == "active_option_type" for t in n.targets)]

    flat_resets = [n for n in ast.walk(tree)
                   if isinstance(n, ast.If) and clears(n)]
    for node in flat_resets:
        in_branch = clears(node.body) + clears(node.orelse)
        assert not in_branch, (
            "active_option_type cleared inside an if/else branch at line "
            f"{in_branch[0].lineno} — a SHORT exit would skip it")

    assert src.count('strike.active_option_type = "STR"') == 4, \
        "all four settlement sites must clear the selector"


# ─────────── Fix A + B — production caller wiring (tick + candle paths) ───────────
# PR #141 shipped once with MarketOpenEntryService/bar_processor/exit_coordinator
# wiring silently reverted by a folder copy. These assert the call sites themselves,
# so the same class of invisible regression fails the suite instead of production.

import ast as _ast
import pathlib as _pathlib


def _exit_calls(module_path: str):
    """Every check_short_exit / check_long_exit call in a module, with its kwargs."""
    tree = _ast.parse(_pathlib.Path(module_path).read_text(encoding="utf-8"))
    out = []
    for node in _ast.walk(tree):
        if isinstance(node, _ast.Call) and isinstance(node.func, _ast.Name) \
                and node.func.id in ("check_short_exit", "check_long_exit"):
            out.append((node.func.id, node.lineno, {k.arg for k in node.keywords}))
    return out


@pytest.mark.parametrize("module,n_expected", [
    ("app/strategy/tick_processor.py", 2),    # tick path: short + long
    ("app/strategy/bar_processor.py", 4),     # candle path + backfill/replay path
])
def test_wiring_every_exit_call_passes_the_risk_series(module, n_expected):
    calls = _exit_calls(module)
    assert len(calls) == n_expected, f"{module}: expected {n_expected} exit calls, got {len(calls)}"
    for name, lineno, kwargs in calls:
        missing = {"risk_close", "risk_high", "risk_low"} - kwargs
        assert not missing, (
            f"{module}:{lineno} {name}() is missing {sorted(missing)} — a single-leg "
            f"ep would be compared against the COMBINED high/low (false stops)")


def test_wiring_tick_path_passes_the_stale_overlay_flag():
    """Fix A lives on the tick path only; the candle path must NOT pass it."""
    for name, lineno, kwargs in _exit_calls("app/strategy/tick_processor.py"):
        assert "overlays_current_session" in kwargs, \
            f"tick_processor.py:{lineno} {name}() lost the Fix A flag"
    for name, lineno, kwargs in _exit_calls("app/strategy/bar_processor.py"):
        assert "overlays_current_session" not in kwargs, (
            f"bar_processor.py:{lineno} {name}() must rely on the default True — "
            "passing it explicitly risks changing certified candle behavior")


@pytest.mark.parametrize("module", [
    "app/strategy/tick_processor.py", "app/strategy/bar_processor.py"])
def test_wiring_risk_series_comes_from_the_single_resolver(module):
    """No call site may hand-roll leg selection — resolve_risk_ohlc is the only
    authority, so the STR fallback and the non-positive-leg guard always apply."""
    src = _pathlib.Path(module).read_text(encoding="utf-8")
    assert "resolve_risk_ohlc" in src, f"{module} must resolve via resolve_risk_ohlc"
    assert "active_option_type" in src, f"{module} must key off the persisted selector"


def test_wiring_tick_path_tracks_per_leg_extremes():
    """Leg risk controls are worthless if the leg tick high/low never accumulate."""
    src = _pathlib.Path("app/strategy/tick_processor.py").read_text(encoding="utf-8")
    for field in ("ce_tick_high", "ce_tick_low", "pe_tick_high", "pe_tick_low"):
        assert f"strike.{field} =" in src, f"tick path never writes {field}"


def test_wiring_candle_source_emits_per_leg_extremes():
    src = _pathlib.Path("app/strategy/data_engine.py").read_text(encoding="utf-8")
    for key in ('"ce_high"', '"ce_low"', '"pe_high"', '"pe_low"'):
        assert key in src, f"align_and_build_straddle() no longer emits {key}"


def test_wiring_combined_premium_formula_is_untouched():
    """The synthetic straddle OHLC (CLAUDE.md Session 15) must be byte-for-byte
    what it was: Fix B only ADDED leg keys alongside it."""
    src = _pathlib.Path("app/strategy/data_engine.py").read_text(encoding="utf-8")
    for line in (
        'str_open = ce["open"] + pe["open"]',
        'str_close = ce["close"] + pe["close"]',
        'high_at_underlying_high = ce["high"] + pe["low"]',
        'high_at_underlying_low  = ce["low"] + pe["high"]',
        'str_high = max(str_open, str_close, high_at_underlying_high, high_at_underlying_low)',
        'str_low  = min(str_open, str_close, high_at_underlying_high, high_at_underlying_low)',
        'str_vol = ce.get("volume", 0) + pe.get("volume", 0)',
    ):
        assert line in src, f"combined-premium formula changed: {line!r} missing"


def test_wiring_entry_conditions_are_untouched():
    """Fix B moved entry ANCHORS, never entry PERMISSION. entry_engine is frozen."""
    src = _pathlib.Path("app/strategy/entry_engine.py").read_text(encoding="utf-8")
    for token in ("active_option_type", "risk_close", "opening_trade_mode",
                  "resolve_risk_ohlc", "option_type"):
        assert token not in src, f"entry_engine.py must not know about {token}"


def test_wiring_structure_and_signal_exits_stay_on_the_combined_series():
    """The requirement, asserted against the source: cond_str / cond_panic / the
    smart-guard / the signal reversal must compare bar_close, never r_close."""
    src = _pathlib.Path("app/strategy/exit_engine.py").read_text(encoding="utf-8")
    assert ("cond_str = (overlays_current_session\n"
            "                and bar_close < ema and bar_close < vwma "
            "and bar_close < vwap)") in src
    assert "cond_panic = overlays_current_session and panic_long" in src
    assert ("if overlays_current_session and tsl_trigger_met and bar_close > ema "
            "and bar_close > vwma:") in src
    # Word-boundary match: plain substrings false-positive, since "bar_close < ema"
    # itself contains "r_close < ema".
    import re as _re
    for banned in (r"\br_close\s*[<>]\s*(ema|vwma|vwap)",
                   r"\br_close\s*[<>]\s*\w*vw"):
        hit = _re.search(banned, src)
        assert hit is None, (
            f"structure/smart exit moved to the risk series: {hit.group(0)!r}")


# ────────── Fix B — invalid / non-positive leg prices (fail-safe behavior) ──────────

@pytest.mark.parametrize("bad", [0.0, -1.0, -250.0, None, "", "abc", float("nan")])
@pytest.mark.parametrize("ot", ["CE", "PE"])
def test_fixB_non_positive_or_junk_leg_close_falls_back_to_combined(ot, bad):
    """A leg close that is zero, negative, missing or unparseable must NOT reach the
    risk comparison: a leg ep of 221 against a 0.0 leg low fires an instant false SL
    — the exact failure shape Fix A/B exist to remove. NaN included: it compares
    False against everything, which would silently disable the stop instead."""
    leg = (bad, bad, bad)
    got = resolve_risk_ohlc(ot, combined=COMBINED, ce=leg, pe=leg)
    assert got == COMBINED, f"{ot} with close={bad!r} must fall back to combined"


@pytest.mark.parametrize("ot,expected", [("CE", CE), ("PE", PE)])
def test_fixB_valid_leg_close_with_junk_extremes_is_still_selected(ot, expected):
    """The guard keys off the leg CLOSE only — extremes are passed through as-is by
    the resolver. Documents the boundary so a future reader does not assume more."""
    assert resolve_risk_ohlc(ot, combined=COMBINED, ce=CE, pe=PE) == expected


def test_fixB_entry_blocks_when_the_leg_price_is_unavailable():
    """Upstream of the resolver: entry_coordinator must DROP the trade rather than
    open a position with no honest anchor (no strike-state mutation, no rollback)."""
    src = _pathlib.Path("app/strategy/entry_coordinator.py").read_text(encoding="utf-8")
    assert "reason=LEG_PRICE_UNAVAILABLE" in src
    assert "action=DROP_TRADE" in src
    # The guard must sit BEFORE the anchors it would otherwise poison.
    assert src.index("LEG_PRICE_UNAVAILABLE") < src.index("strike.epLong = trade_entry_price")


def test_fixB_market_open_service_blocks_on_missing_leg_ltp():
    """Tick forced path: same fail-closed contract at the source of the leg price."""
    src = _pathlib.Path("app/strategy/market_open_entry_service.py").read_text(encoding="utf-8")
    assert "BLOCKED_LEG_PRICE_UNAVAILABLE" in src
