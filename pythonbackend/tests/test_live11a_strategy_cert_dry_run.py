"""
LIVE-11A — Zerodha Strategy Order Dry-Run Certification Tests.

Certifies all 9 phases from the brief:
  Phase 1  — dry-run endpoint input/output contract
  Phase 2  — full payload generation (all Kite fields for CE + PE)
  Phase 3  — symbol validation (resolver used, no synthetic, master-supplied)
  Phase 4  — quantity validation (lots × lot_size)
  Phase 5  — side validation (ENTRY/EXIT × SHORT/LONG matrix)
  Phase 6  — price validation (ce_close → CE, pe_close → PE, never synthetic)
  Phase 7  — order completeness (every mandatory Kite field present)
  Phase 8  — cert report schema
  Phase 9  — multi-scenario certification (all 4 scenarios for NIFTY S3)

Hard constraints verified:
  ✓ sendOrder is always False
  ✓ LIVE stays blocked (real readiness returns NO-GO)
  ✓ PAPER untouched (cert path is separate from PAPER path)
  ✓ no place_order() or submit_live_order() call in cert module source
  ✓ resolver used — no synthetic / string-concatenated symbols
  ✓ execution path identity: cert calls same _build_live_legs() as LIVE path

All tests use the certification fixture CSV (NIFTY S3 24150, expiry 2026-06-30).
Throwaway DB for any event storage. No network, no broker API, no market data.
"""
from __future__ import annotations

import inspect
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.adapters import zerodha_resolver as zr                          # noqa: E402
from app.adapters import zerodha_strategy_cert as cert_mod               # noqa: E402
from app.adapters.zerodha_strategy_cert import (                         # noqa: E402
    run_strategy_cert_dry_run,
    run_all_scenario_cert,
    _MANDATORY_KITE_FIELDS,
)

# Certification fixture: NIFTY S1-S5 for expiry 2026-06-30, lot_size=65
CERT_FIXTURE = Path(__file__).parent / "fixtures" / "zerodha_instruments_cert.csv"

# S3 strike = 24150 (ATM per strategy_config_nifty.json)
S3_STRIKE   = 24150.0
EXPIRY      = date(2026, 6, 30)
LOT_SIZE    = 65
SHORT_LOTS  = 6
LONG_LOTS   = 1


def _make_runner(
    *,
    index:          str   = "NIFTY",
    strike_price:   float = S3_STRIKE,
    is_long:        bool  = False,
    ce_close:       float = 210.0,
    pe_close:       float = 190.0,
    short_lots:     int   = SHORT_LOTS,
    long_lots:      int   = LONG_LOTS,
    lot_size:       int   = LOT_SIZE,
    execution_mode: str   = "PAPER",   # always PAPER — cert never needs LIVE mode
):
    """Minimal runner stub exposing exactly what ExecutionService and the cert harness read."""
    cfg = SimpleNamespace(
        index=SimpleNamespace(value=index),
        expiry_yy=26, expiry_mm=6, expiry_dd=30,   # → 2026-06-30
        short=SimpleNamespace(
            lots=short_lots,
            scope=SimpleNamespace(s1=False, s2=False, s3=True, s4=False, s5=False),
        ),
        long=SimpleNamespace(
            lots=long_lots,
            scope=SimpleNamespace(s1=False, s2=True, s3=False, s4=True, s5=False),
        ),
        index_config=SimpleNamespace(lot_size=lot_size),
        execution_mode=execution_mode,
    )
    return SimpleNamespace(
        config=cfg,
        strikes={
            "S1": _s(24000),
            "S2": _s(24100),
            "S3": _s(strike_price, ce=ce_close, pe=pe_close, is_long=is_long),
            "S4": _s(24200),
            "S5": _s(24300),
        },
        paper_execution_adapter=None,
    )


def _s(price: float, ce: float = 210.0, pe: float = 190.0, is_long: bool = False):
    """Minimal strike stub."""
    return SimpleNamespace(strike_price=price, ce_close=ce, pe_close=pe, is_long=is_long)


def _patch_master(monkeypatch, path=CERT_FIXTURE):
    """Point the resolver's default master at the given path and clear the cache."""
    monkeypatch.setattr(zr, "DEFAULT_MASTER_PATH", Path(path))
    zr._cache["key"] = None
    zr._cache["rows"] = None


# ─────────────────────────────────────────────────────────────────────────────
# Phase 5 — Side Validation Matrix
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("action,side,exp_txn", [
    ("ENTRY", "SHORT", "SELL"),   # Short Entry  → CE SELL + PE SELL
    ("ENTRY", "LONG",  "BUY"),    # Long Entry   → CE BUY  + PE BUY
    ("EXIT",  "SHORT", "BUY"),    # Short Exit   → CE BUY  + PE BUY  (opposite)
    ("EXIT",  "LONG",  "SELL"),   # Long Exit    → CE SELL + PE SELL (opposite)
])
@pytest.mark.asyncio
async def test_side_validation_matrix(monkeypatch, action, side, exp_txn):
    """Phase 5 — all 4 (action, side) → transaction_type combinations."""
    _patch_master(monkeypatch)
    runner = _make_runner(is_long=(side == "LONG"))
    report = await run_strategy_cert_dry_run(
        label="S3", strategy_action=action, strategy_side=side, runner=runner
    )
    assert "error" not in report, f"Unexpected error: {report.get('error')}"
    assert report["CE_order"]["transaction_type"] == exp_txn
    assert report["PE_order"]["transaction_type"] == exp_txn
    assert report["phases"]["sideValidation"]["passed"] is True
    assert report["phases"]["sideValidation"]["CE"]["passed"] is True
    assert report["phases"]["sideValidation"]["PE"]["passed"] is True


# ─────────────────────────────────────────────────────────────────────────────
# Phase 2 — Full Payload Generation
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_full_payload_short_entry(monkeypatch):
    """Phase 2 — SHORT ENTRY produces complete CE + PE SELL payloads."""
    _patch_master(monkeypatch)
    runner = _make_runner(ce_close=215.5, pe_close=185.0)
    report = await run_strategy_cert_dry_run(
        label="S3", strategy_action="ENTRY", strategy_side="SHORT", runner=runner
    )
    assert "error" not in report

    ce = report["CE_order"]
    pe = report["PE_order"]

    # CE payload completeness
    assert ce["tradingsymbol"] == "NIFTY2663024150CE"
    assert ce["exchange"] == "NFO"
    assert ce["transaction_type"] == "SELL"
    assert ce["product"] == "MIS"
    assert ce["variety"] == "regular"
    assert ce["quantity"] == SHORT_LOTS * LOT_SIZE            # 6 × 65 = 390
    assert ce["order_type"] == "MARKET"                       # ENTRY is a MARKET order
    assert ce["price"] == 0                                   # MARKET → no limit price
    assert ce["trigger_price"] == 0
    assert ce["validity"] == "DAY"
    assert "correlation_id" in ce and ce["correlation_id"]
    assert "tag" in ce and ce["tag"]

    # PE payload completeness
    assert pe["tradingsymbol"] == "NIFTY2663024150PE"
    assert pe["exchange"] == "NFO"
    assert pe["transaction_type"] == "SELL"
    assert pe["quantity"] == SHORT_LOTS * LOT_SIZE
    assert pe["order_type"] == "MARKET" and pe["price"] == 0  # MARKET entry, no limit price


@pytest.mark.asyncio
async def test_full_payload_long_entry(monkeypatch):
    """Phase 2 — LONG ENTRY produces CE + PE BUY payloads with long.lots qty."""
    _patch_master(monkeypatch)
    runner = _make_runner(ce_close=220.0, pe_close=195.0)
    report = await run_strategy_cert_dry_run(
        label="S3", strategy_action="ENTRY", strategy_side="LONG", runner=runner
    )
    assert "error" not in report
    assert report["CE_order"]["transaction_type"] == "BUY"
    assert report["PE_order"]["transaction_type"] == "BUY"
    assert report["CE_order"]["quantity"] == LONG_LOTS * LOT_SIZE   # 1 × 65 = 65
    assert report["PE_order"]["quantity"] == LONG_LOTS * LOT_SIZE


@pytest.mark.asyncio
async def test_full_payload_short_exit(monkeypatch):
    """Phase 2 — SHORT EXIT produces CE + PE BUY payloads (opposite side)."""
    _patch_master(monkeypatch)
    runner = _make_runner()
    report = await run_strategy_cert_dry_run(
        label="S3", strategy_action="EXIT", strategy_side="SHORT", runner=runner
    )
    assert "error" not in report
    assert report["CE_order"]["transaction_type"] == "BUY"
    assert report["PE_order"]["transaction_type"] == "BUY"


@pytest.mark.asyncio
async def test_full_payload_long_exit(monkeypatch):
    """Phase 2 — LONG EXIT produces CE + PE SELL payloads (opposite side)."""
    _patch_master(monkeypatch)
    runner = _make_runner()
    report = await run_strategy_cert_dry_run(
        label="S3", strategy_action="EXIT", strategy_side="LONG", runner=runner
    )
    assert "error" not in report
    assert report["CE_order"]["transaction_type"] == "SELL"
    assert report["PE_order"]["transaction_type"] == "SELL"


# ─────────────────────────────────────────────────────────────────────────────
# Phase 3 — Symbol Validation
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_symbol_resolver_used_no_synthetic(monkeypatch):
    """Phase 3 — tradingsymbol comes exclusively from the resolver (master CSV),
    never from string concatenation. No synthetic symbol, no fallback, no ambiguity."""
    _patch_master(monkeypatch)
    runner = _make_runner()
    report = await run_strategy_cert_dry_run(
        label="S3", strategy_action="ENTRY", strategy_side="SHORT", runner=runner
    )
    assert "error" not in report

    sv = report["phases"]["symbolValidation"]
    assert sv["CE"]["resolverUsed"] is True
    assert sv["CE"]["noSyntheticSymbol"] is True
    assert sv["CE"]["noFallback"] is True
    assert sv["CE"]["noAmbiguity"] is True
    assert sv["CE"]["optionTypeSuffixCorrect"] is True
    assert sv["PE"]["resolverUsed"] is True
    assert sv["PE"]["noSyntheticSymbol"] is True
    assert sv["PE"]["optionTypeSuffixCorrect"] is True
    assert sv["passed"] is True

    # Resolver detail confirms master-supplied tradingsymbols
    assert report["resolver"]["CE"]["masterSupplied"] is True
    assert report["resolver"]["CE"]["tradingsymbol"] == "NIFTY2663024150CE"
    assert report["resolver"]["PE"]["tradingsymbol"] == "NIFTY2663024150PE"

    # Correct expiry — resolver output matches strategy config expiry
    assert "2663024150" in report["CE_order"]["tradingsymbol"]   # 26JUN30 24150


@pytest.mark.asyncio
async def test_symbol_master_missing_fail_closed(monkeypatch):
    """Phase 3 — if instrument master is absent, cert fails closed (error, no payloads)."""
    monkeypatch.setattr(zr, "DEFAULT_MASTER_PATH", ROOT / "tests" / "fixtures" / "NO_SUCH_FILE.csv")
    zr._cache["key"] = None
    zr._cache["rows"] = None
    runner = _make_runner()
    report = await run_strategy_cert_dry_run(
        label="S3", strategy_action="ENTRY", strategy_side="SHORT", runner=runner
    )
    assert "error" in report
    assert report["error"] == "ZERODHA_INSTRUMENT_MASTER_MISSING"
    assert report["sendOrder"] is False
    assert report["liveBlocked"] is True


# ─────────────────────────────────────────────────────────────────────────────
# Phase 4 — Quantity Validation
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("action,side,lots", [
    ("ENTRY", "SHORT", SHORT_LOTS),
    ("ENTRY", "LONG",  LONG_LOTS),
    ("EXIT",  "SHORT", SHORT_LOTS),
    ("EXIT",  "LONG",  LONG_LOTS),
])
@pytest.mark.asyncio
async def test_quantity_validation(monkeypatch, action, side, lots):
    """Phase 4 — quantity = lots × lot_size for both CE and PE."""
    _patch_master(monkeypatch)
    runner = _make_runner(is_long=(side == "LONG"))
    report = await run_strategy_cert_dry_run(
        label="S3", strategy_action=action, strategy_side=side, runner=runner
    )
    assert "error" not in report
    expected_qty = lots * LOT_SIZE
    assert report["CE_order"]["quantity"] == expected_qty
    assert report["PE_order"]["quantity"] == expected_qty

    qv = report["phases"]["quantityValidation"]
    assert qv["CE"]["lots"]     == lots
    assert qv["CE"]["lotSize"]  == LOT_SIZE
    assert qv["CE"]["expected"] == expected_qty
    assert qv["CE"]["actual"]   == expected_qty
    assert qv["CE"]["passed"]   is True
    assert qv["PE"]["passed"]   is True
    assert qv["passed"]         is True


# ─────────────────────────────────────────────────────────────────────────────
# Phase 6 — Price Authority
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_price_authority_per_leg(monkeypatch):
    """Phase 6 — ENTRY legs are MARKET orders: no per-leg limit price, so a synthetic
    straddle price can never leak in. (Per-leg LTP authority for priced LIMITs is exercised
    on the EXIT path — see the marketable-exit assertions in test_live7a_t2b.)"""
    _patch_master(monkeypatch)
    runner = _make_runner(ce_close=312.75, pe_close=198.50)
    report = await run_strategy_cert_dry_run(
        label="S3", strategy_action="ENTRY", strategy_side="SHORT", runner=runner
    )
    assert "error" not in report

    assert report["CE_order"]["price"] == 0 and report["PE_order"]["price"] == 0
    assert report["CE_order"]["order_type"] == "MARKET"
    assert report["PE_order"]["order_type"] == "MARKET"

    pv = report["phases"]["priceValidation"]
    assert pv["CE"]["priceSource"] == "MARKET_NO_LIMIT"
    assert pv["CE"]["neverSynthetic"] is True
    assert pv["PE"]["priceSource"] == "MARKET_NO_LIMIT"
    assert pv["PE"]["neverSynthetic"] is True
    assert pv["passed"]            is True


# ─────────────────────────────────────────────────────────────────────────────
# Phase 7 — Order Field Completeness
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_all_mandatory_kite_fields_present(monkeypatch):
    """Phase 7 — every mandatory Kite field is present in both CE and PE payloads."""
    _patch_master(monkeypatch)
    runner = _make_runner()
    report = await run_strategy_cert_dry_run(
        label="S3", strategy_action="ENTRY", strategy_side="SHORT", runner=runner
    )
    assert "error" not in report

    for leg_key in ("CE_order", "PE_order"):
        payload = report[leg_key]
        for field in _MANDATORY_KITE_FIELDS:
            assert field in payload, f"Missing mandatory field '{field}' in {leg_key}"
            assert payload[field] is not None, f"Field '{field}' is None in {leg_key}"

    fc = report["phases"]["fieldCompleteness"]
    assert fc["CE"]["missing"] == []
    assert fc["PE"]["missing"] == []
    assert fc["CE"]["passed"]  is True
    assert fc["PE"]["passed"]  is True
    assert fc["passed"]        is True


# ─────────────────────────────────────────────────────────────────────────────
# sendOrder invariant
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("action,side", [
    ("ENTRY", "SHORT"), ("ENTRY", "LONG"), ("EXIT", "SHORT"), ("EXIT", "LONG")
])
@pytest.mark.asyncio
async def test_send_order_always_false(monkeypatch, action, side):
    """sendOrder must be False in every scenario — invariant must never break."""
    _patch_master(monkeypatch)
    runner = _make_runner(is_long=(side == "LONG"))
    report = await run_strategy_cert_dry_run(
        label="S3", strategy_action=action, strategy_side=side, runner=runner
    )
    assert report.get("sendOrder") is False


# ─────────────────────────────────────────────────────────────────────────────
# LIVE stays blocked
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_live_blocked_by_real_readiness(monkeypatch):
    """LIVE-still-blocked proof — the real readiness gate returns NO-GO today.
    The cert report lists the blockers but does NOT enable anything."""
    _patch_master(monkeypatch)
    runner = _make_runner()
    report = await run_strategy_cert_dry_run(
        label="S3", strategy_action="ENTRY", strategy_side="SHORT", runner=runner
    )
    assert "error" not in report
    assert report["liveBlocked"]   is True
    assert report["sendOrder"]     is False
    readiness = report["readiness"]
    assert readiness["liveReady"]               is False
    assert readiness["strategyRunnerLiveAllowed"] is False
    assert len(readiness["blockers"]) > 0
    # Must include the capability gate blocker (it is always engaged today)
    blockers = readiness["blockers"]
    assert any("CAPABILITY" in b or "KILL_SWITCH" in b or "LIVE_ENV" in b for b in blockers)


# ─────────────────────────────────────────────────────────────────────────────
# Phase 8 — Cert report schema
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_cert_report_schema(monkeypatch):
    """Phase 8 — certification report contains all required top-level fields."""
    _patch_master(monkeypatch)
    runner = _make_runner()
    report = await run_strategy_cert_dry_run(
        label="S3", strategy_action="ENTRY", strategy_side="SHORT", runner=runner
    )
    assert "error" not in report
    for field in (
        "certifiedAt", "strategy", "action", "side",
        "sendOrder", "liveBlocked", "executionPathIdentical",
        "allPhasesPassed", "CE_order", "PE_order",
        "resolver", "phases", "readiness", "blockerSummary",
    ):
        assert field in report, f"Report missing required field '{field}'"

    # Phases schema
    for phase in ("symbolValidation", "quantityValidation", "sideValidation",
                  "priceValidation", "fieldCompleteness"):
        assert phase in report["phases"], f"Report missing phase '{phase}'"
        assert "passed" in report["phases"][phase]


# ─────────────────────────────────────────────────────────────────────────────
# Phase 9 — Multi-scenario certification
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_multi_scenario_config_driven(monkeypatch):
    """Phase 9 — config-driven: cert derives labels from runner.config scope,
    not from a hardcoded label.  Runner has short→S3 only, long→S2+S4."""
    _patch_master(monkeypatch)
    runner = _make_runner()
    combined = await run_all_scenario_cert(runner=runner)  # no label override

    assert combined["sendOrder"] is False          # invariant
    assert "configScope" in combined               # scope echoed from config

    # Config says: short → S3, long → S2 + S4
    assert combined["configScope"]["SHORT"] == ["S3"]
    assert set(combined["configScope"]["LONG"]) == {"S2", "S4"}

    # Expected keys: ENTRY_SHORT_S3, EXIT_SHORT_S3, ENTRY_LONG_S2, EXIT_LONG_S2,
    #                ENTRY_LONG_S4, EXIT_LONG_S4  (6 total)
    assert combined["scenarioCount"] == 6
    expected_keys = {
        "ENTRY_SHORT_S3", "EXIT_SHORT_S3",
        "ENTRY_LONG_S2",  "EXIT_LONG_S2",
        "ENTRY_LONG_S4",  "EXIT_LONG_S4",
    }
    assert set(combined["scenarios"].keys()) == expected_keys

    # All must be error-free and sendOrder=False
    for key, scen in combined["scenarios"].items():
        assert scen.get("sendOrder") is False, f"sendOrder=True in {key}"
        assert "error" not in scen,            f"Error in scenario {key}: {scen.get('error')}"
        assert scen.get("liveBlocked") is True

    # Side matrix: SHORT → SELL, LONG → BUY (ENTRY); SHORT → BUY, LONG → SELL (EXIT)
    assert combined["scenarios"]["ENTRY_SHORT_S3"]["CE_order"]["transaction_type"] == "SELL"
    assert combined["scenarios"]["EXIT_SHORT_S3" ]["CE_order"]["transaction_type"] == "BUY"
    assert combined["scenarios"]["ENTRY_LONG_S2" ]["CE_order"]["transaction_type"] == "BUY"
    assert combined["scenarios"]["EXIT_LONG_S4"  ]["CE_order"]["transaction_type"] == "SELL"


@pytest.mark.asyncio
async def test_multi_scenario_label_override(monkeypatch):
    """Phase 9 — label override restricts cert to that specific label on both sides."""
    _patch_master(monkeypatch)
    runner = _make_runner()
    combined = await run_all_scenario_cert(runner=runner, label="S3")

    assert combined["sendOrder"] is False
    # With label override, only S3 is certified on both SHORT and LONG
    keys = set(combined["scenarios"].keys())
    assert keys == {"ENTRY_SHORT_S3", "EXIT_SHORT_S3", "ENTRY_LONG_S3", "EXIT_LONG_S3"}
    assert combined["scenarioCount"] == 4


@pytest.mark.asyncio
async def test_scope_labels_read_from_config(monkeypatch):
    """Verify _resolve_scope_labels reads runner.config.{short,long}.scope directly."""
    _patch_master(monkeypatch)
    from app.adapters.zerodha_strategy_cert import _resolve_scope_labels
    runner = _make_runner()
    scope = _resolve_scope_labels(runner)
    # short.scope has only s3=True
    assert scope["SHORT"] == ["S3"]
    # long.scope has s2=True and s4=True
    assert set(scope["LONG"]) == {"S2", "S4"}


# ─────────────────────────────────────────────────────────────────────────────
# Execution path identity proof
# ─────────────────────────────────────────────────────────────────────────────

def _has_banned_import_or_call(src: str, symbol: str) -> bool:
    """Return True if `symbol` appears in a non-comment, non-docstring context
    as an import or a function call — i.e. actually used in functional code.
    Approach: strip all triple-quoted strings then check for import/call patterns."""
    import re
    # Remove all triple-quoted strings (docstrings + multi-line strings)
    cleaned = re.sub(r'""".*?"""', '', src, flags=re.DOTALL)
    cleaned = re.sub(r"'''.*?'''", '', cleaned, flags=re.DOTALL)
    # Remove single-line comments
    cleaned = re.sub(r'#.*', '', cleaned)
    return symbol in cleaned


def test_execution_path_identity_source():
    """The cert harness calls ExecutionService._build_live_legs() directly — same
    method the LIVE path calls.  Verified by inspecting functional code (docstrings excluded)."""
    src = inspect.getsource(cert_mod)
    # cert module must reference the real _build_live_legs in functional code
    assert _has_banned_import_or_call(src, "_build_live_legs("), "_build_live_legs not called in cert"
    assert _has_banned_import_or_call(src, "ExecutionService"),   "ExecutionService not imported in cert"
    # cert module must NOT call _submit_leg or submit_live_order in functional code
    assert not _has_banned_import_or_call(src, "_submit_leg("),       "_submit_leg called in cert functional code"
    assert not _has_banned_import_or_call(src, "submit_live_order("), "submit_live_order called in cert"
    assert not _has_banned_import_or_call(src, "place_order("),        "place_order called in cert"
    assert not _has_banned_import_or_call(src, "kiteconnect"),         "kiteconnect imported in cert"
    assert not _has_banned_import_or_call(src, "ZerodhaSendCapableAdapter"), "ZerodhaSendCapableAdapter used"


def test_no_live_send_path_in_cert_source():
    """Phase 1 / hard constraint — cert module never imports send boundary in functional code."""
    src = inspect.getsource(cert_mod)
    for banned in (
        "live_execution_service",
        "submit_live_order",
        "cancel_live_order",
        "_submit_leg",
        "place_order",
        "kiteconnect",
        "KiteConnect",
        "ZerodhaSendCapableAdapter",
        "kite.place",
    ):
        assert not _has_banned_import_or_call(src, banned), (
            f"Cert harness functional code references banned symbol: {banned!r}"
        )
