"""MTM-FIX-1 — SINGLE_LEG manual/QTP floating P&L price source.

Verifies resolve_manual_ltp() and StrategyRunner._compute_manual_floating()
price SINGLE_LEG rows off ce_close/pe_close (never the combined strike.close)
and keep STRADDLE/legacy rows on the combined close.

Synchronous tests only — direct function calls with stub runner objects.
"""

from types import SimpleNamespace

from app.strategy.types import StrikeLabel
from app.strategy.manual_price_resolver import resolve_manual_ltp
from app.strategy.strategy_runner import StrategyRunner


# --- stub helpers -----------------------------------------------------------

def _strike(close=100.0, ce_close=60.0, pe_close=40.0, strike_price=23000.0):
    return SimpleNamespace(
        close=close, ce_close=ce_close, pe_close=pe_close, strike_price=strike_price
    )


def _runner(strikes_map):
    return SimpleNamespace(strikes=strikes_map)


def _ce_trade(label="S3"):
    return {"label": label, "instrument_type": "SINGLE_LEG", "leg": "CE"}


def _pe_trade(label="S3"):
    return {"label": label, "instrument_type": "SINGLE_LEG", "leg": "PE"}


def _straddle_trade(label="S3"):
    return {"label": label, "instrument_type": "STRADDLE", "leg": None}


# --- resolve_manual_ltp -----------------------------------------------------

def test_ce_uses_ce_close():
    r = _runner({StrikeLabel.S3: _strike(close=100.0, ce_close=60.0, pe_close=40.0)})
    assert resolve_manual_ltp(r, _ce_trade()) == 60.0


def test_pe_uses_pe_close():
    r = _runner({StrikeLabel.S3: _strike(close=100.0, ce_close=60.0, pe_close=40.0)})
    assert resolve_manual_ltp(r, _pe_trade()) == 40.0


def test_straddle_uses_combined():
    r = _runner({StrikeLabel.S3: _strike(close=100.0, ce_close=60.0, pe_close=40.0)})
    assert resolve_manual_ltp(r, _straddle_trade()) == 100.0
    # null instrument_type → legacy STRADDLE semantics
    assert resolve_manual_ltp(r, {"label": "S3", "instrument_type": None, "leg": None}) == 100.0


def test_ce_not_combined():
    r = _runner({StrikeLabel.S3: _strike(close=100.0, ce_close=60.0, pe_close=40.0)})
    assert resolve_manual_ltp(r, _ce_trade()) != 100.0


def test_pe_not_combined():
    r = _runner({StrikeLabel.S3: _strike(close=100.0, ce_close=60.0, pe_close=40.0)})
    assert resolve_manual_ltp(r, _pe_trade()) != 100.0


def test_ce_missing_returns_none():
    r = _runner({StrikeLabel.S3: _strike(close=100.0, ce_close=0.0, pe_close=40.0)})
    assert resolve_manual_ltp(r, _ce_trade()) is None


def test_pe_missing_returns_none():
    r = _runner({StrikeLabel.S3: _strike(close=100.0, ce_close=60.0, pe_close=0.0)})
    assert resolve_manual_ltp(r, _pe_trade()) is None


def test_invalid_leg_returns_none():
    r = _runner({StrikeLabel.S3: _strike()})
    assert resolve_manual_ltp(r, {"label": "S3", "instrument_type": "SINGLE_LEG", "leg": "XX"}) is None
    assert resolve_manual_ltp(r, {"label": "S3", "instrument_type": "SINGLE_LEG", "leg": None}) is None


def test_missing_strike_returns_none():
    r = _runner({})
    assert resolve_manual_ltp(r, _ce_trade()) is None
    assert resolve_manual_ltp(r, _straddle_trade()) is None


# --- _compute_manual_floating ----------------------------------------------

def _floating_for(trades, strikes_map):
    """Call the unbound method with a stub self that has only what it needs."""
    stub = SimpleNamespace(_mtm_manual_active_cache=trades, strikes=strikes_map)
    return StrategyRunner._compute_manual_floating(stub)


def test_compute_manual_floating_ce():
    # CE LONG, entry 50, ce_close 60 → +10 * qty(75)
    strikes = {StrikeLabel.S3: _strike(close=100.0, ce_close=60.0, pe_close=40.0)}
    trades = [{"label": "S3", "instrument_type": "SINGLE_LEG", "leg": "CE",
               "entry_price": 50.0, "qty": 75, "direction": "LONG"}]
    # uses ce_close (60), not strike.close (100): (60-50)*75 = 750
    assert _floating_for(trades, strikes) == 750.0


def test_compute_manual_floating_pe():
    # PE SHORT, entry 50, pe_close 40 → (50-40)*75 = 750
    strikes = {StrikeLabel.S3: _strike(close=100.0, ce_close=60.0, pe_close=40.0)}
    trades = [{"label": "S3", "instrument_type": "SINGLE_LEG", "leg": "PE",
               "entry_price": 50.0, "qty": 75, "direction": "SHORT"}]
    assert _floating_for(trades, strikes) == 750.0


def test_compute_manual_floating_straddle():
    # STRADDLE LONG, entry 90, combined close 100 → (100-90)*75 = 750
    strikes = {StrikeLabel.S3: _strike(close=100.0, ce_close=60.0, pe_close=40.0)}
    trades = [{"label": "S3", "instrument_type": "STRADDLE", "leg": None,
               "entry_price": 90.0, "qty": 75, "direction": "LONG"}]
    assert _floating_for(trades, strikes) == 750.0


def test_compute_manual_floating_ce_skips_when_no_ltp():
    # ce_close=0 → skipped, floating 0 (not faked off combined close)
    strikes = {StrikeLabel.S3: _strike(close=100.0, ce_close=0.0, pe_close=40.0)}
    trades = [{"label": "S3", "instrument_type": "SINGLE_LEG", "leg": "CE",
               "entry_price": 50.0, "qty": 75, "direction": "LONG"}]
    assert _floating_for(trades, strikes) == 0.0
