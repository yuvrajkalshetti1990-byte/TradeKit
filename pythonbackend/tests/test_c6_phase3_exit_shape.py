"""C6 Phase 3 (PR 1) — the LIVE exit leg set is PROVEN, never guessed.

Before this change `_live_exit` read `option_type` off the in-memory
`state.active_trades` entry and, when the trade was not found, fell back to
`OptionType.STR` — building a leg the position never opened. `exit_qty_by_leg` had no
entry for it, so the quantity fell through to the config recompute and a full-size
marketable-LIMIT order was sent for an instrument we did not hold. Exiting a SHORT that
way opens a new long; exiting a LONG opens a NAKED SHORT.

Covers:
  * resolve_exit_leg_set precedence (pure)
  * _live_exit builds only proven legs — the phantom-leg regression
  * fail-closed when nothing is provable, with NO order submitted
  * ENTRY path byte-identical (the I1 gate)
  * PAPER resolve_exit_price no longer settles a leg at the combined close

LIVE stays blocked throughout; nothing here submits to a broker.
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
from app.services.execution_service import ExecutionService  # noqa: E402
from app.strategy.leg_pricing import resolve_exit_price  # noqa: E402
from app.strategy.position_shape import (  # noqa: E402
    EXIT_SRC_BROKER_ORDERS,
    EXIT_SRC_OVERRIDE,
    EXIT_SRC_TRADE_ROW,
    EXIT_SRC_UNKNOWN,
    legs_of_shape,
    resolve_exit_leg_set,
)
from app.strategy.types import OptionType  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "zerodha_instruments_min.csv"
CE_SYM = "NIFTY2662324000CE"
PE_SYM = "NIFTY2662324000PE"


# ══ 1. Pure leg-set resolution ══════════════════════════════════════════════

@pytest.mark.parametrize("shape,legs", [
    ("STR", ("CE", "PE")), ("CE", ("CE",)), ("PE", ("PE",)),
    ("BOTH", ("CE", "PE")), ("CE_ONLY", ("CE",)), ("PE_ONLY", ("PE",)),
    ("", ()), ("XX", ()), (None, ()),
])
def test_legs_of_shape(shape, legs):
    assert legs_of_shape(shape) == legs


@pytest.mark.parametrize("opened,ot,expect_legs,expect_src", [
    # broker truth available → it wins
    ({"CE": 390, "PE": 390}, "STR", ("CE", "PE"), EXIT_SRC_BROKER_ORDERS),
    ({"CE": 390}, "CE", ("CE",), EXIT_SRC_BROKER_ORDERS),
    ({"PE": 390}, "PE", ("PE",), EXIT_SRC_BROKER_ORDERS),
    # THE regression: trade row missing, broker orders still prove the shape
    ({"CE": 390}, None, ("CE",), EXIT_SRC_BROKER_ORDERS),
    ({"PE": 390}, None, ("PE",), EXIT_SRC_BROKER_ORDERS),
    ({"CE": 390, "PE": 390}, None, ("CE", "PE"), EXIT_SRC_BROKER_ORDERS),
    # no orders → trade row is the fallback
    ({}, "CE", ("CE",), EXIT_SRC_TRADE_ROW),
    ({}, "STR", ("CE", "PE"), EXIT_SRC_TRADE_ROW),
    # neither → fail closed
    ({}, None, (), EXIT_SRC_UNKNOWN),
    ({}, "XX", (), EXIT_SRC_UNKNOWN),
    # disagreement → broker truth wins, loudly
    ({"CE": 390}, "STR", ("CE",), EXIT_SRC_OVERRIDE),
    ({"CE": 390, "PE": 390}, "CE", ("CE", "PE"), EXIT_SRC_OVERRIDE),
])
def test_resolve_exit_leg_set(opened, ot, expect_legs, expect_src):
    assert resolve_exit_leg_set(opened_legs=opened, trade_option_type=ot) \
        == (expect_legs, expect_src)


def test_resolver_accepts_option_type_enum():
    assert resolve_exit_leg_set(opened_legs={}, trade_option_type=OptionType.CE) \
        == (("CE",), EXIT_SRC_TRADE_ROW)


def test_resolver_ignores_junk_leg_keys():
    assert resolve_exit_leg_set(opened_legs={"XX": 5}, trade_option_type="CE") \
        == (("CE",), EXIT_SRC_TRADE_ROW)


def test_module_selfcheck():
    from app.strategy.position_shape import demo
    demo()


# ══ 2. _live_exit — the phantom-leg regression ══════════════════════════════

def _runner(*, is_long=False, ce_close=210.0, pe_close=190.0, active_trades=None):
    cfg = SimpleNamespace(
        index=SimpleNamespace(value="NIFTY"),
        expiry_yy=26, expiry_mm=6, expiry_dd=23,
        short=SimpleNamespace(lots=2), long=SimpleNamespace(lots=6),
        index_config=SimpleNamespace(lot_size=65), execution_mode="LIVE",
    )
    strike = SimpleNamespace(strike_price=24000.0, ce_close=ce_close,
                             pe_close=pe_close, is_long=is_long)
    return SimpleNamespace(
        config=cfg, strikes={"S3": strike}, paper_execution_adapter=None,
        state=SimpleNamespace(active_trades=list(active_trades or [])))


def _svc(monkeypatch, runner):
    monkeypatch.setattr(zr, "DEFAULT_MASTER_PATH", FIXTURE)
    return ExecutionService(runner)


@pytest.fixture
def captured_exit(monkeypatch):
    """Drive _live_exit to the leg-building boundary and capture the legs.

    Stubs only what sits BELOW the code under test: the readiness gate, the DB
    lookups and the submit. Nothing reaches a broker.
    """
    seen: dict = {}

    async def _two_leg(**kw):
        seen["kw"] = kw
        # Mirror the real _live_two_leg: an empty leg_set is refused BEFORE any leg is
        # built (the real one does it after the readiness gate). Building here would
        # raise EMPTY_LEG_SET and hide what the caller actually handed down.
        if kw.get("leg_set") is not None and not kw["leg_set"]:
            return SimpleNamespace(accepted=False, raw={}, error_code="EXIT_SHAPE_UNKNOWN")
        svc: ExecutionService = seen["svc"]
        seen["legs"] = svc._build_live_legs(
            label=kw["label"], is_long=kw["is_long"], intent=kw["intent"],
            time_tag=kw["time_tag"], exit_qty_by_leg=kw.get("exit_qty_by_leg"),
            option_type=kw.get("option_type"), leg_set=kw.get("leg_set"))
        return SimpleNamespace(accepted=True, raw={"legs": []}, error_code=None)

    return seen, _two_leg


async def _run_exit(monkeypatch, captured, *, opened, active_trades, is_long=False):
    seen, two_leg = captured
    runner = _runner(is_long=is_long, active_trades=active_trades)
    svc = _svc(monkeypatch, runner)
    seen["svc"] = svc

    async def _opened_qty(trade_id, *, opening_side):
        return dict(opened)

    monkeypatch.setattr(svc, "_opened_qty_by_leg", _opened_qty)
    monkeypatch.setattr(svc, "_live_two_leg", two_leg)
    monkeypatch.setattr(svc, "_read_trade_execution_id",
                        staticmethod(lambda _t: _noop_none()))
    monkeypatch.setattr(svc, "_link_legs_to_trade", lambda *a, **k: _noop_none())
    monkeypatch.setattr(svc, "_mark_exit_pending", lambda *a, **k: None)
    return await svc._live_exit(label="S3", trade_id="T1", exit_time="T",
                                exit_reason="TEST")


async def _noop_none():
    return None


def _trade(option_type):
    return SimpleNamespace(trade_id="T1", option_type=option_type)


@pytest.mark.asyncio
@pytest.mark.parametrize("is_long", [False, True], ids=["SHORT", "LONG"])
@pytest.mark.parametrize("leg,sym", [("CE", CE_SYM), ("PE", PE_SYM)])
async def test_single_leg_exit_never_builds_the_unopened_leg(
        monkeypatch, captured_exit, is_long, leg, sym):
    """THE regression. active_trades is EMPTY — the exact condition that used to
    coerce option_type to STR and submit a phantom opposite leg."""
    seen = captured_exit[0]
    res = await _run_exit(monkeypatch, captured_exit,
                          opened={leg: 390}, active_trades=[], is_long=is_long)
    assert getattr(res, "accepted", False) is True

    legs = seen["legs"]
    assert len(legs) == 1, f"expected 1 leg, got {[l['leg'] for l in legs]}"
    assert legs[0]["leg"] == leg
    assert legs[0]["broker_symbol"] == sym
    assert legs[0]["qty"] == 390          # broker-fill truth, not lots x lot_size
    # the never-opened leg appears in NO payload — the core assertion
    other = "PE" if leg == "CE" else "CE"
    assert not [l for l in legs if l["leg"] == other]
    assert other not in {l["broker_symbol"][-2:] for l in legs}
    # exit side is the opposite of the entry side
    assert legs[0]["side"] == ("SELL" if is_long else "BUY")


@pytest.mark.asyncio
@pytest.mark.parametrize("leg", ["CE", "PE"])
async def test_single_leg_exit_with_trade_present_agrees(monkeypatch, captured_exit, leg):
    seen = captured_exit[0]
    ot = OptionType.CE if leg == "CE" else OptionType.PE
    await _run_exit(monkeypatch, captured_exit,
                    opened={leg: 390}, active_trades=[_trade(ot)])
    assert [l["leg"] for l in seen["legs"]] == [leg]


@pytest.mark.asyncio
async def test_straddle_exit_unchanged(monkeypatch, captured_exit):
    """I1 control: STR still exits both legs, with or without the trade in memory."""
    seen = captured_exit[0]
    await _run_exit(monkeypatch, captured_exit,
                    opened={"CE": 130, "PE": 130},
                    active_trades=[_trade(OptionType.STR)])
    assert sorted(l["leg"] for l in seen["legs"]) == ["CE", "PE"]
    assert all(l["qty"] == 130 for l in seen["legs"])

    seen.clear()
    await _run_exit(monkeypatch, captured_exit,
                    opened={"CE": 130, "PE": 130}, active_trades=[])
    assert sorted(l["leg"] for l in seen["legs"]) == ["CE", "PE"]


@pytest.mark.asyncio
async def test_exit_shape_unknown_is_signalled_as_an_empty_leg_set(monkeypatch, captured_exit):
    """Neither broker orders nor a trade row → _live_exit hands down an EMPTY leg set.

    The refusal itself lives in _live_two_leg, deliberately AFTER the readiness gate so
    readiness keeps its precedence as the reported blocker (see the two
    `*_exit_blocked_by_readiness_default` tests). Here we pin the signal."""
    seen = captured_exit[0]
    res = await _run_exit(monkeypatch, captured_exit, opened={}, active_trades=[])
    assert seen["kw"]["leg_set"] == ()
    assert res.accepted is False and res.error_code == "EXIT_SHAPE_UNKNOWN"
    assert "legs" not in seen, "no order legs may be constructed"


@pytest.mark.asyncio
async def test_live_two_leg_refuses_an_empty_leg_set_after_readiness(monkeypatch):
    """The real rejection: readiness passes, then the exit is refused and nothing is built."""
    svc = _svc(monkeypatch, _runner())
    submitted = []

    async def _ok(self=None):
        return True, []
    monkeypatch.setattr(svc, "_exit_readiness_ok", _ok)
    monkeypatch.setattr(svc, "_submit_leg", lambda leg: submitted.append(leg))

    res = await svc._live_two_leg(label="S3", is_long=False, intent="EXIT",
                                  time_tag="T", leg_set=())
    assert res.accepted is False
    assert res.error_code == "EXIT_SHAPE_UNKNOWN"
    assert submitted == [], "no order may be submitted for an unprovable position"


def test_builder_refuses_an_explicit_empty_leg_set(monkeypatch):
    """Defence in depth: an explicit () must never mean 'build the default pair'."""
    svc = _svc(monkeypatch, _runner())
    with pytest.raises(ValueError, match="EMPTY_LEG_SET"):
        svc._build_live_legs(label="S3", is_long=False, intent="EXIT",
                             time_tag="T", leg_set=())


@pytest.mark.asyncio
async def test_trade_row_fallback_when_no_broker_orders(monkeypatch, captured_exit):
    """No entry rows (legacy/pre-LIVE trade) → the trade record still resolves it."""
    seen = captured_exit[0]
    await _run_exit(monkeypatch, captured_exit,
                    opened={}, active_trades=[_trade(OptionType.CE)])
    assert [l["leg"] for l in seen["legs"]] == ["CE"]
    # qty falls back to the config recompute here — legitimately, nothing else exists
    assert seen["legs"][0]["qty"] == 2 * 65


@pytest.mark.asyncio
async def test_broker_orders_override_a_stale_trade_row(monkeypatch, captured_exit):
    """Trade row says STR but only CE was ever opened → close CE only."""
    seen = captured_exit[0]
    await _run_exit(monkeypatch, captured_exit,
                    opened={"CE": 390}, active_trades=[_trade(OptionType.STR)])
    assert [l["leg"] for l in seen["legs"]] == ["CE"]


@pytest.mark.asyncio
async def test_held_leg_is_never_dropped(monkeypatch, captured_exit):
    """Trade row says CE_ONLY but the broker holds both → close BOTH.

    Never leave a real leg open because a record disagrees."""
    seen = captured_exit[0]
    await _run_exit(monkeypatch, captured_exit,
                    opened={"CE": 390, "PE": 390}, active_trades=[_trade(OptionType.CE)])
    assert sorted(l["leg"] for l in seen["legs"]) == ["CE", "PE"]


# ══ 3. ENTRY path byte-identical (I1 gate) ══════════════════════════════════

@pytest.mark.parametrize("is_long,exp_side", [(False, "SELL"), (True, "BUY")])
def test_entry_legs_unchanged_for_straddle(monkeypatch, is_long, exp_side):
    svc = _svc(monkeypatch, _runner(is_long=is_long))
    legs = svc._build_live_legs(label="S3", is_long=is_long, intent="ENTRY", time_tag="T")
    assert [l["leg"] for l in legs] == ["CE", "PE"]
    assert {l["broker_symbol"] for l in legs} == {CE_SYM, PE_SYM}
    assert all(l["side"] == exp_side and l["order_type"] == "MARKET" for l in legs)
    assert all(l["qty"] == (6 if is_long else 2) * 65 for l in legs)


@pytest.mark.parametrize("ot,leg", [(OptionType.CE, "CE"), (OptionType.PE, "PE")])
def test_entry_option_type_still_selects_one_leg(monkeypatch, ot, leg):
    svc = _svc(monkeypatch, _runner())
    legs = svc._build_live_legs(label="S3", is_long=False, intent="ENTRY",
                                time_tag="T", option_type=ot)
    assert [l["leg"] for l in legs] == [leg]


def test_unresolvable_option_type_still_defaults_to_pair(monkeypatch):
    """Legacy/None/garbage keeps the pre-feature CE+PE default."""
    svc = _svc(monkeypatch, _runner())
    for ot in (None, "junk", 7):
        legs = svc._build_live_legs(label="S3", is_long=False, intent="ENTRY",
                                    time_tag="T", option_type=ot)
        assert [l["leg"] for l in legs] == ["CE", "PE"]


def test_explicit_leg_set_wins_over_option_type(monkeypatch):
    svc = _svc(monkeypatch, _runner())
    legs = svc._build_live_legs(label="S3", is_long=False, intent="EXIT", time_tag="T",
                                option_type=OptionType.STR, leg_set=("PE",))
    assert [l["leg"] for l in legs] == ["PE"]


# ══ 4. PAPER — resolve_exit_price no longer settles a leg at the combined close ══

def _strike(ce=210.0, pe=190.0, shape="STR"):
    return SimpleNamespace(ce_close=ce, pe_close=pe, close=ce + pe,
                           active_option_type=shape)


@pytest.mark.parametrize("shape,expect", [("CE", 210.0), ("PE", 190.0)])
def test_paper_exit_price_uses_shape_hint_when_trade_missing(shape, expect):
    s = _strike(shape=shape)
    assert resolve_exit_price(s, None, s.close, fallback_option_type=shape) == expect
    # the pre-fix behaviour, for contrast: the COMBINED close (~2x the leg)
    assert resolve_exit_price(s, None, s.close) == 400.0


def test_paper_exit_price_str_is_byte_identical():
    s = _strike()
    assert resolve_exit_price(s, None, s.close, fallback_option_type="STR") == 400.0
    assert resolve_exit_price(s, None, s.close, fallback_option_type=None) == 400.0
    assert resolve_exit_price(s, _trade(OptionType.STR), s.close) == 400.0


def test_paper_exit_price_trade_wins_over_hint():
    s = _strike(shape="PE")
    assert resolve_exit_price(s, _trade(OptionType.CE), s.close,
                              fallback_option_type="PE") == 210.0


def test_paper_exit_price_falls_through_when_leg_price_unavailable():
    s = SimpleNamespace(ce_close=0.0, pe_close=190.0, close=190.0,
                        active_option_type="CE")
    # no trade → no current_price → default, never a bogus 0
    assert resolve_exit_price(s, None, s.close, fallback_option_type="CE") == 190.0
