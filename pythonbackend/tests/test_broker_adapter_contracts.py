"""
BA-2 tests — canonical instrument identity + adapter contracts + resolver.

Proves:
  - CanonicalInstrument serialization round-trips.
  - NIFTY option canonical creation.
  - FYERS symbol mapping round-trip (weekly + monthly).
  - Zerodha/DHAN resolvers raise a clear NOT_IMPLEMENTED.
  - ExecutionAdapter models can represent a strategy order to Zerodha.
  - QTP/Manual orders can represent a selectable broker.
  - No import from StrategyRunner; no broker order method is called.
"""

from __future__ import annotations

from datetime import date, datetime

import pytest

from app.adapters.instruments import (
    Broker,
    BrokerInstrumentRef,
    CanonicalInstrument,
    InstrumentRole,
    OptionType,
    Segment,
)
from app.adapters.contracts import (
    ExecutionAdapter,
    InstrumentResolver,
    MarketDataAdapter,
    OrderRequest,
    OrderSide,
    OrderSource,
    OrderType,
    ProductType,
)
from app.adapters.resolver import (
    BROKER_SYMBOL_RESOLUTION_NOT_IMPLEMENTED,
    BrokerSymbolResolutionNotImplemented,
    DhanInstrumentResolver,
    FyersInstrumentResolver,
    ZerodhaInstrumentResolver,
    get_resolver,
)


def _nifty_ce() -> CanonicalInstrument:
    return CanonicalInstrument(
        exchange="NSE",
        underlying="NIFTY",
        segment=Segment.OPTIDX.value,
        expiry=date(2026, 6, 9),
        strike=23300,
        option_type=OptionType.CE.value,
        lot_size=75,
        tick_size=0.05,
    )


# ── Case 1 + 2: canonical creation + serialization ───────────────────────────
def test_canonical_creation_and_str():
    inst = _nifty_ce()
    assert inst.underlying == "NIFTY"
    assert inst.option_type == "CE"
    assert str(inst) == "NIFTY 2026-06-09 23300 CE"
    assert inst.key() == "NSE:NIFTY:OPTIDX:2026-06-09:23300:CE"


def test_canonical_serialization_roundtrip():
    inst = _nifty_ce()
    d = inst.to_dict()
    assert d["expiry"] == "2026-06-09"          # date serialized to ISO string
    assert isinstance(d["expiry"], str)
    restored = CanonicalInstrument.from_dict(d)
    assert restored == inst                      # frozen dataclass equality


# ── Case 3: FYERS symbol mapping round-trip ──────────────────────────────────
def test_fyers_resolver_weekly_symbol():
    r = FyersInstrumentResolver()
    inst = _nifty_ce()  # 2026-06-09 is a Tuesday weekly (not last of month)
    ref = r.resolve_for_broker(inst, Broker.FYERS.value, InstrumentRole.MARKET_DATA)
    assert ref.broker == "FYERS"
    # FYERS uses the same symbol for data and execution
    assert ref.data_symbol == ref.execution_symbol
    assert ref.data_symbol == "NSE:NIFTY2660923300CE"
    # broker-specific exec fields stay empty for FYERS
    assert ref.instrument_token is None
    assert ref.security_id is None


def test_fyers_resolver_monthly_symbol():
    r = FyersInstrumentResolver()
    # 2026-06-30 is the last Tuesday of June 2026 → monthly format
    inst = CanonicalInstrument(
        exchange="NSE", underlying="NIFTY", segment="OPTIDX",
        expiry=date(2026, 6, 30), strike=23300, option_type="PE",
    )
    ref = r.resolve_for_broker(inst, "FYERS", InstrumentRole.EXECUTION)
    assert ref.execution_symbol == "NSE:NIFTY26JUN23300PE"


def test_fyers_to_canonical():
    r = FyersInstrumentResolver()
    inst = r.to_canonical(
        underlying="nifty", strike=23300, option_type="ce", expiry="2026-06-09"
    )
    assert inst.exchange == "NSE"
    assert inst.underlying == "NIFTY"
    assert inst.option_type == "CE"
    assert inst.segment == Segment.OPTIDX.value


# ── Case 4: Zerodha now master-backed (LIVE-2); DHAN still NOT_IMPLEMENTED ───
def test_zerodha_resolver_master_backed(tmp_path, monkeypatch):
    # LIVE-2: Zerodha resolves from a local instruments master. With no master
    # present it raises a clear ZERODHA_INSTRUMENT_MASTER_MISSING — it never
    # returns a guessed symbol.
    # Phase 1D (P0-5): hermetic — the resolver is pointed at a temp path so
    # the test no longer depends on whether a real master file exists locally.
    import app.adapters.zerodha_resolver as zr
    from app.adapters.zerodha_resolver import (
        ZerodhaResolutionError, ZERODHA_INSTRUMENT_MASTER_MISSING,
    )
    monkeypatch.setattr(zr, "DEFAULT_MASTER_PATH", tmp_path / "instruments.csv")
    r = ZerodhaInstrumentResolver()
    with pytest.raises(ZerodhaResolutionError) as ei:
        r.resolve_for_broker(_nifty_ce(), "ZERODHA", InstrumentRole.EXECUTION)
    assert ei.value.code == ZERODHA_INSTRUMENT_MASTER_MISSING


def test_dhan_resolver_not_implemented():
    r = DhanInstrumentResolver()
    with pytest.raises(BrokerSymbolResolutionNotImplemented) as ei:
        r.resolve_for_broker(_nifty_ce(), "DHAN", InstrumentRole.MARKET_DATA)
    assert ei.value.code == BROKER_SYMBOL_RESOLUTION_NOT_IMPLEMENTED


def test_factory_returns_resolvers():
    assert isinstance(get_resolver("FYERS"), FyersInstrumentResolver)
    assert isinstance(get_resolver("ZERODHA"), ZerodhaInstrumentResolver)
    assert isinstance(get_resolver("DHAN"), DhanInstrumentResolver)
    with pytest.raises(ValueError):
        get_resolver("UNKNOWN")


# ── Case 5: strategy order to Zerodha can be represented ─────────────────────
def test_execution_model_strategy_order_to_zerodha():
    inst = _nifty_ce()
    # Strategy execution broker is Zerodha; broker ref would come from the (future)
    # Zerodha resolver. Here we hand-build a ref to prove the model can carry it.
    zref = BrokerInstrumentRef(
        broker=Broker.ZERODHA.value,
        canonical=inst,
        tradingsymbol="NIFTY2660923300CE",
        instrument_token="12345678",
        exchange_segment="NFO",
    )
    req = OrderRequest(
        canonical=inst,
        broker_ref=zref,
        side=OrderSide.SELL.value,
        quantity=75,
        order_type=OrderType.MARKET.value,
        product_type=ProductType.MARGIN.value,
        source=OrderSource.STRATEGY.value,
        execution_account_id="acct-zerodha-1",
        client_order_id="strat-0001",
    )
    assert req.source == "STRATEGY"
    assert req.broker_ref.broker == "ZERODHA"
    assert req.broker_ref.tradingsymbol == "NIFTY2660923300CE"
    assert req.quantity == 75


# ── Case 6: QTP/manual order can carry a selectable broker ───────────────────
@pytest.mark.parametrize("broker", ["FYERS", "DHAN", "ZERODHA"])
def test_qtp_manual_order_selectable_broker(broker):
    inst = _nifty_ce()
    ref = BrokerInstrumentRef(broker=broker, canonical=inst, data_symbol="X")
    for source in (OrderSource.QTP.value, OrderSource.MANUAL.value):
        req = OrderRequest(
            canonical=inst, broker_ref=ref, side=OrderSide.BUY.value,
            quantity=75, source=source, execution_account_id=f"acct-{broker}",
        )
        assert req.broker_ref.broker == broker
        assert req.source == source


# ── Protocol shape sanity ────────────────────────────────────────────────────
def test_protocols_are_runtime_checkable():
    r = FyersInstrumentResolver()
    assert isinstance(r, InstrumentResolver)
    # FyersInstrumentResolver is NOT a MarketDataAdapter/ExecutionAdapter
    assert not isinstance(r, MarketDataAdapter)
    assert not isinstance(r, ExecutionAdapter)


# ── Case 7/8: no StrategyRunner import, no order calls in adapter modules ─────
def test_no_strategy_runner_or_order_calls_in_adapter_modules():
    import inspect
    import app.adapters.contracts as contracts
    import app.adapters.instruments as instruments
    import app.adapters.resolver as resolver

    for mod in (contracts, instruments, resolver):
        src = inspect.getsource(mod)
        assert "strategy_runner" not in src, f"{mod.__name__} imports strategy_runner"
        assert ".place_order(" not in src, f"{mod.__name__} calls place_order"
        assert "kite.place_order" not in src
