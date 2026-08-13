"""C6 Phase 3C — the strategy dry-run certification is shape-aware.

Before this, `run_strategy_cert_dry_run` called `_build_live_legs` WITHOUT
`option_type`, so it always defaulted to STR and always certified a CE+PE straddle.
With `openingTradeMode = CE_ONLY` configured, production sends ONE leg while the cert
reported two and still claimed `executionPathIdentical: True`.

That is not a blocked cert — `CERT_MISSING_LEG` could never fire, because the builder
always produced both legs. It is FALSE ASSURANCE on the exact tool used to authorise
LIVE, and it is live today: `strategy_config_nifty.json` already carries
`long.openingTradeMode = "CE_ONLY"`.

Covers BOTH / CE_ONLY / PE_ONLY, the false-certification scenario (cert payload ==
production payload), and the two shape guards. LIVE stays blocked; sendOrder is never
True; no broker is contacted.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.adapters import zerodha_resolver as zr  # noqa: E402
from app.adapters import zerodha_strategy_cert as cert_mod  # noqa: E402
from app.adapters.zerodha_strategy_cert import (  # noqa: E402
    run_all_scenario_cert,
    run_strategy_cert_dry_run,
)
from app.strategy.types import OptionType  # noqa: E402

CERT_FIXTURE = Path(__file__).parent / "fixtures" / "zerodha_instruments_cert.csv"
S3_STRIKE = 24150.0
PHASES = ("symbolValidation", "quantityValidation", "sideValidation",
          "priceValidation", "fieldCompleteness")


def _s(price: float, ce: float = 210.0, pe: float = 190.0, is_long: bool = False):
    return SimpleNamespace(strike_price=price, ce_close=ce, pe_close=pe, is_long=is_long)


def _runner(*, short_mode="BOTH", long_mode="BOTH", is_long=False):
    cfg = SimpleNamespace(
        index=SimpleNamespace(value="NIFTY"),
        expiry_yy=26, expiry_mm=6, expiry_dd=30,
        short=SimpleNamespace(
            lots=6, opening_trade_mode=short_mode,
            scope=SimpleNamespace(s1=False, s2=False, s3=True, s4=False, s5=False)),
        long=SimpleNamespace(
            lots=1, opening_trade_mode=long_mode,
            scope=SimpleNamespace(s1=False, s2=False, s3=True, s4=False, s5=False)),
        index_config=SimpleNamespace(lot_size=65),
        execution_mode="PAPER",
    )
    return SimpleNamespace(
        config=cfg,
        strikes={"S3": _s(S3_STRIKE, is_long=is_long)},
        paper_execution_adapter=None)


@pytest.fixture(autouse=True)
def _master(monkeypatch):
    monkeypatch.setattr(zr, "DEFAULT_MASTER_PATH", CERT_FIXTURE)
    zr._cache["key"] = None
    zr._cache["rows"] = None


async def _cert(runner, *, side="SHORT", action="ENTRY", option_type=None):
    return await run_strategy_cert_dry_run(
        label="S3", strategy_action=action, strategy_side=side,
        runner=runner, option_type=option_type)


# ══ BOTH — unchanged (the I1 gate) ══════════════════════════════════════════

@pytest.mark.asyncio
@pytest.mark.parametrize("side,action", [
    ("SHORT", "ENTRY"), ("SHORT", "EXIT"), ("LONG", "ENTRY"), ("LONG", "EXIT")])
async def test_both_certifies_two_legs_unchanged(side, action):
    r = await _cert(_runner(is_long=(side == "LONG")), side=side, action=action)
    assert r["optionType"] == "STR"
    assert r["legsCertified"] == ["CE", "PE"]
    assert r["CE_order"] is not None and r["PE_order"] is not None
    assert r["allPhasesPassed"] is True
    for p in PHASES:
        assert set(r["phases"][p]) >= {"CE", "PE", "passed"}
    assert r["sendOrder"] is False and r["liveBlocked"] is True


@pytest.mark.asyncio
async def test_absent_opening_trade_mode_is_straddle():
    """A config without the field at all (legacy) must behave exactly as BOTH."""
    runner = _runner()
    del runner.config.short.opening_trade_mode
    r = await _cert(runner)
    assert r["optionType"] == "STR" and r["legsCertified"] == ["CE", "PE"]


# ══ CE_ONLY / PE_ONLY ═══════════════════════════════════════════════════════

@pytest.mark.asyncio
@pytest.mark.parametrize("mode,leg,absent", [
    ("CE_ONLY", "CE", "PE"),
    ("PE_ONLY", "PE", "CE"),
])
@pytest.mark.parametrize("action", ["ENTRY", "EXIT"])
async def test_single_leg_certifies_one_leg(mode, leg, absent, action):
    r = await _cert(_runner(short_mode=mode), action=action)
    assert r["optionType"] == leg
    assert r["openingTradeMode"] == mode
    assert r["legsCertified"] == [leg]
    assert r[f"{leg}_order"] is not None
    assert r[f"{absent}_order"] is None, "the cert must not report a leg it does not send"
    assert set(r["orders"]) == {leg}
    assert r["allPhasesPassed"] is True
    # every phase is keyed by the certified leg only — the absent leg is not a key
    for p in PHASES:
        assert leg in r["phases"][p]
        assert absent not in r["phases"][p]
        assert r["phases"][p]["passed"] is True
    assert r["sendOrder"] is False and r["liveBlocked"] is True


@pytest.mark.asyncio
async def test_long_side_reads_its_own_mode():
    """SHORT=BOTH, LONG=CE_ONLY — each side certifies its own configured shape."""
    runner = _runner(short_mode="BOTH", long_mode="CE_ONLY", is_long=True)
    assert (await _cert(runner, side="SHORT"))["legsCertified"] == ["CE", "PE"]
    assert (await _cert(runner, side="LONG"))["legsCertified"] == ["CE"]


@pytest.mark.asyncio
async def test_single_leg_payload_is_correct_not_merely_present():
    """A one-leg cert still proves symbol, qty, side and price — not just leg count."""
    entry = await _cert(_runner(short_mode="PE_ONLY"), side="SHORT", action="ENTRY")
    pe = entry["PE_order"]
    assert pe["tradingsymbol"].endswith("PE")
    assert pe["quantity"] == 6 * 65
    assert pe["transaction_type"] == "SELL"
    # ENTRY legs are MARKET (no limit price); the per-leg price authority shows up on
    # the EXIT leg, which is a marketable LIMIT derived from pe_close — never the
    # synthetic straddle sum.
    assert entry["phases"]["priceValidation"]["PE"]["priceSource"] == "MARKET_NO_LIMIT"
    exit_r = await _cert(_runner(short_mode="PE_ONLY"), side="SHORT", action="EXIT")
    price = exit_r["phases"]["priceValidation"]["PE"]
    assert price["priceSource"] == "pe_close"
    assert price["neverSynthetic"] is True
    assert price["passed"] is True


# ══ THE false-certification scenario ════════════════════════════════════════

@pytest.mark.asyncio
@pytest.mark.parametrize("mode,leg", [("CE_ONLY", "CE"), ("PE_ONLY", "PE")])
async def test_cert_payload_equals_what_production_would_send(mode, leg):
    """The defect this phase exists for.

    Build the legs the production path would send for this config, and assert the
    cert certifies exactly those. Before 3C the cert produced CE+PE here while
    production would send one leg — a passing cert for a payload that never ships."""
    from app.services.execution_service import ExecutionService

    runner = _runner(short_mode=mode)
    prod = ExecutionService(runner)._build_live_legs(
        label="S3", is_long=False, intent="ENTRY", time_tag="T",
        option_type=OptionType.CE if leg == "CE" else OptionType.PE)
    prod_symbols = [l["broker_symbol"] for l in prod]

    r = await _cert(runner, action="ENTRY")
    cert_symbols = [o["tradingsymbol"] for o in r["orders"].values()]

    assert cert_symbols == prod_symbols
    assert len(cert_symbols) == 1
    assert r["orders"][leg]["quantity"] == prod[0]["qty"]
    assert r["orders"][leg]["transaction_type"] == prod[0]["side"]


@pytest.mark.asyncio
async def test_cert_no_longer_claims_a_leg_production_would_never_send():
    """Explicit statement of the old behaviour, so a regression is unmistakable."""
    r = await _cert(_runner(short_mode="CE_ONLY"))
    assert r["executionPathIdentical"] is True
    # the old report populated BOTH of these regardless of config
    assert r["PE_order"] is None
    assert "PE" not in r["orders"]
    assert r["legsCertified"] != ["CE", "PE"]


# ══ Explicit override ═══════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_explicit_option_type_overrides_config():
    """An operator can certify the STR signal-entry path while the opening mode is
    CE_ONLY — both paths exist in the same session."""
    runner = _runner(short_mode="CE_ONLY")
    r = await _cert(runner, option_type=OptionType.STR)
    assert r["legsCertified"] == ["CE", "PE"] and r["optionType"] == "STR"
    assert r["openingTradeMode"] == "CE_ONLY", "config is still reported honestly"
    assert r["allPhasesPassed"] is True


# ══ Shape guards ════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_cert_missing_leg_fires_for_an_absent_expected_leg(monkeypatch):
    """CERT_MISSING_LEG now means a builder/resolver failure on an EXPECTED leg.

    (It was dead code before: option_type was never passed, so the builder always
    produced both legs and the old `ce_leg is None or pe_leg is None` never tripped.)"""
    from app.services.execution_service import ExecutionService
    real = ExecutionService._build_live_legs

    def _drop_pe(self, **kw):
        return [l for l in real(self, **kw) if l["leg"] != "PE"]
    monkeypatch.setattr(ExecutionService, "_build_live_legs", _drop_pe)

    r = await _cert(_runner(short_mode="BOTH"))
    assert r["error"] == "CERT_MISSING_LEG"
    assert r["expectedLegs"] == ["CE", "PE"] and r["builtLegs"] == ["CE"]
    assert r["sendOrder"] is False and r["liveBlocked"] is True


@pytest.mark.asyncio
async def test_cert_unexpected_leg_fires_when_builder_over_produces(monkeypatch):
    """A leg the configured shape would never send must fail the cert — the
    false-assurance defect in reverse."""
    from app.services.execution_service import ExecutionService
    real = ExecutionService._build_live_legs

    def _force_pair(self, **kw):
        kw["option_type"] = None
        kw["leg_set"] = None
        return real(self, **kw)
    monkeypatch.setattr(ExecutionService, "_build_live_legs", _force_pair)

    r = await _cert(_runner(short_mode="CE_ONLY"))
    assert r["error"] == "CERT_UNEXPECTED_LEG"
    assert r["expectedLegs"] == ["CE"] and r["builtLegs"] == ["CE", "PE"]
    assert r["sendOrder"] is False and r["liveBlocked"] is True


# ══ All-scenario cert ═══════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_all_scenario_cert_honours_the_configured_shape():
    out = await run_all_scenario_cert(runner=_runner(short_mode="CE_ONLY",
                                                     long_mode="BOTH"), label="S3")
    assert out["sendOrder"] is False
    for key, rep in out["scenarios"].items():
        if "error" in rep:
            continue
        expected = ["CE"] if key.split("_")[1] == "SHORT" else ["CE", "PE"]
        assert rep["legsCertified"] == expected, key


# ══ Invariants ══════════════════════════════════════════════════════════════

@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["BOTH", "CE_ONLY", "PE_ONLY"])
async def test_invariants_hold_for_every_shape(mode):
    r = await _cert(_runner(short_mode=mode))
    assert r["sendOrder"] is False
    assert r["liveBlocked"] is True


# The "cert module never calls place_order / _submit_leg / submit_live_order" proof
# already exists, and does it properly (functional-code scan, not a raw substring —
# the module's own docstring says it STOPS before place_order()):
#   test_live11a_strategy_cert_dry_run.py::test_no_send_path_in_cert_source
# Not duplicated here.
