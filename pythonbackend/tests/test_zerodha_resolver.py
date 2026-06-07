"""
LIVE-2 tests — Zerodha instrument resolver (read-only, master-backed).

Proves:
  1. Valid NIFTY CE resolves to a real tradingsymbol/instrument_token.
  2. Valid NIFTY PE resolves.
  3. Missing master → ZERODHA_INSTRUMENT_MASTER_MISSING.
  4. Missing instrument → ZERODHA_INSTRUMENT_NOT_FOUND.
  5. Duplicate matching rows → ZERODHA_INSTRUMENT_AMBIGUOUS.
  6. Corrupt expiry row is skipped (not fatal).
  7. Resolver imports/calls no broker order/SDK API.
  8. Readiness reports resolver readiness AND keeps LIVE blocked.
"""

from __future__ import annotations

import inspect
import os
import shutil
import time
from datetime import date
from pathlib import Path

import pytest

from app.adapters.instruments import Broker, CanonicalInstrument, Segment
from app.adapters import zerodha_resolver as zr

FIXTURE = Path(__file__).parent / "fixtures" / "zerodha_instruments_sample.csv"


def _fresh_fixture(tmp_path) -> Path:
    """Copy the checked-in fixture to a temp file stamped with mtime=now.

    The checked-in fixture's mtime drifts past STALE_THRESHOLD_HOURS over time,
    which would make master_freshness() emit a ZERODHA_MASTER_STALE warning.
    Tests asserting a clean (no-warning) freshness state must use a freshly
    stamped copy so the production staleness logic is still exercised (now =>
    not stale) without depending on the fixture file's age on disk.
    """
    dest = tmp_path / "zerodha_instruments_fresh.csv"
    shutil.copy(FIXTURE, dest)
    now = time.time()
    os.utime(dest, (now, now))
    return dest


def _canon(underlying="NIFTY", strike=23300, ot="CE", exp=date(2026, 6, 9), exch="NSE"):
    return CanonicalInstrument(
        exchange=exch, underlying=underlying, segment=Segment.OPTIDX.value,
        expiry=exp, strike=strike, option_type=ot,
    )


# Current NIFTY F&O lot size (post-revision). Stale value 75 must not pass.
EXPECTED_NIFTY_LOT_SIZE = 65
# Current BANKNIFTY F&O lot size (per Zerodha reference). Stale value 35 must not pass.
EXPECTED_BANKNIFTY_LOT_SIZE = 30


def test_valid_nifty_ce_resolves():
    ref = zr.resolve_zerodha_instrument(_canon(ot="CE"), FIXTURE)
    assert ref.broker == Broker.ZERODHA.value
    assert ref.tradingsymbol == "NIFTY2660923300CE"
    assert ref.execution_symbol == "NIFTY2660923300CE"
    assert ref.instrument_token == "10001"
    assert ref.lot_size == EXPECTED_NIFTY_LOT_SIZE
    assert ref.tick_size == 0.05
    assert ref.exchange_segment == "NFO"
    assert ref.data_symbol is None  # data never comes from Zerodha


def test_valid_nifty_pe_resolves():
    ref = zr.resolve_zerodha_instrument(_canon(ot="PE"), FIXTURE)
    assert ref.tradingsymbol == "NIFTY2660923300PE"
    assert ref.instrument_token == "10002"
    assert ref.lot_size == EXPECTED_NIFTY_LOT_SIZE


def test_valid_banknifty_ce_resolves():
    ref = zr.resolve_zerodha_instrument(
        _canon(underlying="BANKNIFTY", strike=50000, ot="CE", exch="NSE"), FIXTURE
    )
    assert ref.tradingsymbol == "BANKNIFTY2660950000CE"
    assert ref.instrument_token == "20001"
    assert ref.lot_size == EXPECTED_BANKNIFTY_LOT_SIZE
    assert ref.exchange_segment == "NFO"


def test_valid_banknifty_pe_resolves():
    ref = zr.resolve_zerodha_instrument(
        _canon(underlying="BANKNIFTY", strike=50000, ot="PE", exch="NSE"), FIXTURE
    )
    assert ref.tradingsymbol == "BANKNIFTY2660950000PE"
    assert ref.instrument_token == "20002"
    assert ref.lot_size == EXPECTED_BANKNIFTY_LOT_SIZE


def test_banknifty_2026_lot_size_is_30_not_stale_35():
    """Sanity guard: current BANKNIFTY 2026 option contracts resolve lot_size=30.
    Fails loudly if a stale 35 fixture/master slips back in."""
    for ot in ("CE", "PE"):
        ref = zr.resolve_zerodha_instrument(
            _canon(underlying="BANKNIFTY", strike=50000, ot=ot, exch="NSE"), FIXTURE
        )
        assert ref.lot_size == 30, f"BANKNIFTY {ot} lot_size={ref.lot_size}, expected 30"
        assert ref.lot_size != 35, "stale BANKNIFTY lot_size 35 must not pass"


def test_nifty_2026_lot_size_is_65_not_stale_75():
    """Sanity guard: current NIFTY 2026 option contracts resolve lot_size=65.
    Fails loudly if a stale 75 fixture/master slips back in."""
    for ot in ("CE", "PE"):
        ref = zr.resolve_zerodha_instrument(_canon(ot=ot), FIXTURE)
        assert ref.lot_size == 65, f"NIFTY {ot} lot_size={ref.lot_size}, expected 65"
        assert ref.lot_size != 75, "stale NIFTY lot_size 75 must not pass"


def test_missing_master():
    with pytest.raises(zr.ZerodhaResolutionError) as ei:
        zr.resolve_zerodha_instrument(_canon(), "/no/such/instruments.csv")
    assert ei.value.code == zr.ZERODHA_INSTRUMENT_MASTER_MISSING


def test_instrument_not_found():
    with pytest.raises(zr.ZerodhaResolutionError) as ei:
        zr.resolve_zerodha_instrument(_canon(strike=99999), FIXTURE)
    assert ei.value.code == zr.ZERODHA_INSTRUMENT_NOT_FOUND


def test_ambiguous_instrument():
    # strike 23400 CE has two identical NFO rows in the fixture
    with pytest.raises(zr.ZerodhaResolutionError) as ei:
        zr.resolve_zerodha_instrument(_canon(strike=23400), FIXTURE)
    assert ei.value.code == zr.ZERODHA_INSTRUMENT_AMBIGUOUS


def test_corrupt_expiry_row_skipped():
    rows = zr.load_instruments(FIXTURE)
    # The 'not-a-date' NIFTY 24000 CE row must be skipped (not present).
    assert not any(r["strike"] == 24000 for r in rows)
    # Good rows are present (CE/PE options only; EQ/FUT excluded).
    names_types = {(r["name"], r["instrument_type"]) for r in rows}
    assert ("NIFTY", "CE") in names_types
    assert ("RELIANCE", "EQ") not in names_types  # EQ excluded
    assert ("NIFTY", "FUT") not in names_types     # FUT excluded


def test_sensex_maps_to_bfo():
    ref = zr.resolve_zerodha_instrument(_canon(underlying="SENSEX", strike=80000, exch="BSE"), FIXTURE)
    assert ref.tradingsymbol == "SENSEX2660980000CE"
    assert ref.exchange_segment == "BFO"


def test_freshness_metadata():
    f = zr.master_freshness(FIXTURE)
    assert f["masterPresent"] is True
    assert f["parsedOk"] is True
    assert f["rowCount"] >= 4
    assert f["lastModifiedAt"] is not None

    missing = zr.master_freshness("/no/such.csv")
    assert missing["masterPresent"] is False
    assert missing["reason"] == zr.ZERODHA_INSTRUMENT_MASTER_MISSING


def test_resolver_readiness_pass(tmp_path):
    # Use a freshly stamped copy so the production staleness check (>25h) does
    # not emit a ZERODHA_MASTER_STALE warning due to the checked-in fixture age.
    rd = zr.resolver_readiness(_fresh_fixture(tmp_path))
    assert rd["status"] == "READY"
    assert rd["niftyOptionResolution"] == "PASS"
    assert rd["masterPresent"] is True
    # Lot-size sanity guard: correct fixture (65) emits NO warning.
    assert rd["niftyLotSize"] == 65
    assert rd["expectedNiftyLotSize"] == 65
    assert rd["stale"] is False
    assert rd.get("warnings") == []


def test_resolver_readiness_warns_on_stale_lot_size(tmp_path):
    """A master with a stale NIFTY lot size (75) must surface a non-blocking
    ZERODHA_NIFTY_LOT_SIZE_UNEXPECTED warning while staying READY."""
    stale = tmp_path / "stale.csv"
    stale.write_text(
        "instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,tick_size,lot_size,instrument_type,segment,exchange\n"
        "10001,100,NIFTY2660923300CE,NIFTY,0,2026-06-09,23300,0.05,75,CE,NFO-OPT,NFO\n"
    )
    rd = zr.resolver_readiness(stale)
    assert rd["niftyOptionResolution"] == "PASS"
    assert rd["status"] == "READY"            # non-blocking
    assert rd["niftyLotSize"] == 75
    assert any(zr.ZERODHA_NIFTY_LOT_SIZE_UNEXPECTED in w for w in rd["warnings"])


def test_resolver_readiness_banknifty_lot_size_30_no_warning(tmp_path):
    """Standard fixture has BANKNIFTY lot 30 → readiness probes it, reports 30,
    and emits NO BANKNIFTY warning (and stays READY)."""
    rd = zr.resolver_readiness(_fresh_fixture(tmp_path))
    assert rd["status"] == "READY"
    assert rd["bankniftyLotSize"] == 30
    assert rd["expectedBankniftyLotSize"] == 30
    assert not any(zr.ZERODHA_BANKNIFTY_LOT_SIZE_UNEXPECTED in w for w in rd["warnings"])


def test_resolver_readiness_warns_on_stale_banknifty_lot_size(tmp_path):
    """A master with a stale BANKNIFTY lot size (35) must surface a non-blocking
    ZERODHA_BANKNIFTY_LOT_SIZE_UNEXPECTED warning while staying READY. The master
    also carries a valid NIFTY CE so the NIFTY-driven READY status holds."""
    stale = tmp_path / "stale_bn.csv"
    stale.write_text(
        "instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,tick_size,lot_size,instrument_type,segment,exchange\n"
        "10001,100,NIFTY2660923300CE,NIFTY,0,2026-06-09,23300,0.05,65,CE,NFO-OPT,NFO\n"
        "20001,200,BANKNIFTY2660950000CE,BANKNIFTY,0,2026-06-09,50000,0.05,35,CE,NFO-OPT,NFO\n"
    )
    rd = zr.resolver_readiness(stale)
    assert rd["niftyOptionResolution"] == "PASS"
    assert rd["status"] == "READY"            # non-blocking
    assert rd["bankniftyLotSize"] == 35
    assert rd["expectedBankniftyLotSize"] == 30
    assert any(zr.ZERODHA_BANKNIFTY_LOT_SIZE_UNEXPECTED in w for w in rd["warnings"])


def test_no_broker_order_api_in_resolver_source():
    # Check for EXECUTABLE order/SDK call patterns (parens / attribute access).
    # Bare words in prose/docstrings are acceptable per the LIVE-2 spec.
    src = inspect.getsource(zr)
    for bad in ("place_order(", "cancel_order(", "modify_order(", "square_off(",
                "kite.place_order", "kiteconnect", "import kiteconnect"):
        assert bad not in src, f"resolver references executable {bad}"


def test_factory_returns_zerodha_resolver():
    from app.adapters.resolver import ZerodhaInstrumentResolver, get_resolver
    assert isinstance(get_resolver("ZERODHA"), ZerodhaInstrumentResolver)
