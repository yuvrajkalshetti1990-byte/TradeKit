"""Per-strike session counters must survive a mid-session config save (RCA 2026-08-11).

Production incident: S2 and S4 were configured `shortMaxTrades=2`, yet each took a
3rd trade. The entry gate was never wrong — the counter it reads was zeroed.

  09:15:00  opening entries on S2/S3/S4 (short) + S5 (long)
  09:33:55  config save → hot_reload_config() → `self.strikes[label] = StrikeState(...)`
            for all five labels: cnt_short/cnt_long/banked/forced_entry_used = 0
  after     the limit was enforced correctly from a false zero baseline → 2 more each

Two defects, both covered here:

  1. hot_reload_config() never re-seeded the counters (the full-restart path does).
  2. The route's "pre-market only" gate called `is_market_open(dt)` — the function takes
     no argument — so the TypeError was swallowed into market_open_now=False and the
     hot-reload branch was reachable at any hour.

Also pinned: the re-seed is keyed by STRIKE PRICE. That same save shifted the whole
ladder 100 points, so the trade recorded under label S2 (24500) belongs to what is now
S3. Label matching would credit it to the wrong instrument.

Offline; no DB, no broker call, no real order.
"""
from __future__ import annotations

import inspect
from types import SimpleNamespace

from app.strategy.config import StrategyConfig
from app.strategy.recovery_service import RecoveryService
from app.strategy.strike_state import StrikeState
from app.strategy.types import StrikeLabel

LOT_SIZE = 65


def _runner(prices: dict[str, float], *, short_ignore=False, long_ignore=False):
    """Minimal runner stand-in: only what _seed_strike_session_state touches."""
    config = StrategyConfig()
    config.short.ignore_logic = short_ignore
    config.long.ignore_logic = long_ignore
    strikes = {}
    for label, price in prices.items():
        lbl = StrikeLabel(label)
        st = StrikeState(label=lbl)
        st.strike_price = price
        strikes[lbl] = st
    return SimpleNamespace(
        config=config,
        strikes=strikes,
        index_name="NIFTY",
        _index_config=SimpleNamespace(lot_size=LOT_SIZE),
    )


def _trade(price, direction="SHORT", status="CLOSED", pnl=0.0, lots=2, label="S2"):
    return {
        "strike_price": price, "strike_label": label, "direction": direction,
        "status": status, "realized_pnl": pnl, "lots": lots,
        "index_name": "NIFTY", "source": "LIVE",
    }


# ── The incident ─────────────────────────────────────────────────────────────

def test_reseed_restores_the_count_a_hot_reload_would_have_dropped():
    """S2 traded once at 09:15; after the reload its counter must read 1, not 0."""
    r = _runner({"S2": 24400.0})
    RecoveryService(r)._seed_strike_session_state([_trade(24400.0)], reason="TEST")
    assert r.strikes[StrikeLabel.S2].cnt_short == 1


def test_third_trade_is_blocked_once_the_counter_is_restored():
    """End-to-end with the frozen entry gate: max=2, two trades today → no 3rd."""
    from app.strategy.entry_engine import can_enter_short

    r = _runner({"S2": 24400.0})
    RecoveryService(r)._seed_strike_session_state(
        [_trade(24400.0), _trade(24400.0)], reason="TEST"
    )
    strike = r.strikes[StrikeLabel.S2]
    assert strike.cnt_short == 2
    allowed, reason = can_enter_short(
        sell_cond=True, lSig=0, lSigLong=0, cnt_short=strike.cnt_short,
        short_en=True, strike_en=True, max_short_trades=2,
        restrict_scope=False, scope_allowed=True, in_session=True,
        can_short_start=True, day_enabled=True,
        ignore_logic=False, forced_entry_used=strike.forced_entry_used,
    )
    assert not allowed
    assert "max_short_trades" in reason


# ── Price keying, not label keying ───────────────────────────────────────────

def test_keyed_by_price_not_label_across_a_ladder_shift():
    """The 24500 trade was labelled S2 before the shift; S2 is now 24400.

    It must land on the strike that is 24500 today (S3), not on the label it was
    written under.
    """
    r = _runner({"S2": 24400.0, "S3": 24500.0})
    RecoveryService(r)._seed_strike_session_state(
        [_trade(24500.0, label="S2")], reason="TEST"
    )
    assert r.strikes[StrikeLabel.S2].cnt_short == 0
    assert r.strikes[StrikeLabel.S3].cnt_short == 1


def test_unconfigured_strike_is_skipped():
    r = _runner({"S1": 0.0})
    RecoveryService(r)._seed_strike_session_state([_trade(0.0)], reason="TEST")
    assert r.strikes[StrikeLabel.S1].cnt_short == 0


# ── The other three fields ───────────────────────────────────────────────────

def test_banked_counts_closed_trades_only():
    r = _runner({"S2": 24400.0})
    RecoveryService(r)._seed_strike_session_state(
        [_trade(24400.0, pnl=5973.5, lots=2), _trade(24400.0, status="ACTIVE", pnl=None)],
        reason="TEST",
    )
    assert r.strikes[StrikeLabel.S2].banked == 5973.5 / (2 * LOT_SIZE)


def test_long_trades_count_on_the_long_counter():
    r = _runner({"S5": 24700.0})
    RecoveryService(r)._seed_strike_session_state(
        [_trade(24700.0, direction="LONG")], reason="TEST"
    )
    s = r.strikes[StrikeLabel.S5]
    assert (s.cnt_long, s.cnt_short) == (1, 0)


def test_forced_entry_one_shot_is_restored_when_ignore_logic_is_on():
    """Otherwise a reload inside the market-open window could re-fire the opening entry."""
    r = _runner({"S2": 24400.0}, short_ignore=True)
    RecoveryService(r)._seed_strike_session_state([_trade(24400.0)], reason="TEST")
    assert r.strikes[StrikeLabel.S2].forced_entry_used is True


def test_forced_entry_stays_unused_when_ignore_logic_is_off():
    r = _runner({"S2": 24400.0}, short_ignore=False)
    RecoveryService(r)._seed_strike_session_state([_trade(24400.0)], reason="TEST")
    assert r.strikes[StrikeLabel.S2].forced_entry_used is False


def test_idempotent_second_call_does_not_double_count():
    """Startup seeds, then a hot reload seeds again — the count must not stack."""
    r = _runner({"S2": 24400.0})
    svc = RecoveryService(r)
    trades = [_trade(24400.0), _trade(24400.0)]
    svc._seed_strike_session_state(trades, reason="STARTUP")
    svc._seed_strike_session_state(trades, reason="HOT_RELOAD")
    assert r.strikes[StrikeLabel.S2].cnt_short == 2


def test_no_trades_today_leaves_a_clean_slate():
    r = _runner({"S2": 24400.0})
    RecoveryService(r)._seed_strike_session_state([], reason="TEST")
    s = r.strikes[StrikeLabel.S2]
    assert (s.cnt_short, s.cnt_long, s.banked, s.forced_entry_used) == (0, 0, 0.0, False)


# ── Defect 2: the gate that was dead code ────────────────────────────────────

def test_is_market_open_takes_no_argument():
    from app.models.market_model import is_market_open
    assert len(inspect.signature(is_market_open).parameters) == 0


def test_config_update_calls_is_market_open_with_no_argument():
    """Regression pin: passing a datetime raised TypeError, and the swallowed error
    made the pre-market gate permanently False."""
    from app.routes.strategy_routes import update_config
    src = inspect.getsource(update_config)
    assert "market_open_now = is_market_open()" in src
    assert "is_market_open(datetime" not in src


# ── Wiring ───────────────────────────────────────────────────────────────────

def test_hot_reload_config_reseeds_before_swapping_the_websocket():
    """A tick arriving on the new subscription must never see zeroed counters."""
    from app.strategy.strategy_runner import StrategyRunner
    src = inspect.getsource(StrategyRunner.hot_reload_config)
    assert "reseed_strike_session_state" in src
    assert src.index("reseed_strike_session_state") < src.index("_start_ws()")
