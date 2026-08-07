"""Per-strike lot size and max-trade-count overrides (R1 + R2).

Each strike S1..S5 may override the leg-wide `lots` / `max_trades`. Unset (None)
inherits the leg value, so a config with no overrides behaves exactly as before —
which is what makes the replay cert byte-identical.

The sharp edge these tests exist to protect:

  * `None` (inherit) and `0` are DIFFERENT. For max_trades, 0 already means
    "unlimited" (Pine semantics), so 0 must survive as a real override and can
    never double as the not-set sentinel.
  * A settings save must not silently wipe overrides — PUT /config replaces the
    strikes list wholesale (_deep_merge replaces lists), so a to_dict→from_dict
    round-trip has to carry the fields.
  * An invalid override must never break config load.

Offline; no broker call; no real order.
"""
from __future__ import annotations

import pytest

from app.strategy.config import (
    StrategyConfig, resolve_lots, resolve_max_trades,
)
from app.strategy.entry_engine import can_enter_short


def _cfg() -> StrategyConfig:
    return StrategyConfig()


def _s(config: StrategyConfig, label: str):
    return next(s for s in config.strikes if s.label == label)


# ── Inherit ──────────────────────────────────────────────────────────────────

def test_unset_inherits_leg_values():
    c = _cfg()
    for label in ("S1", "S2", "S3", "S4", "S5"):
        assert resolve_lots(c, label, False) == c.short.lots
        assert resolve_lots(c, label, True) == c.long.lots
        assert resolve_max_trades(c, label, False) == c.short.max_trades
        assert resolve_max_trades(c, label, True) == c.long.max_trades


def test_unknown_label_inherits():
    c = _cfg()
    assert resolve_lots(c, "S9", False) == c.short.lots


def test_accepts_strike_label_enum():
    from app.strategy.types import StrikeLabel
    c = _cfg()
    _s(c, "S3").short_lots = 9
    assert resolve_lots(c, StrikeLabel.S3, False) == 9


# ── Override ─────────────────────────────────────────────────────────────────

def test_override_applies_only_to_its_own_strike_and_side():
    c = _cfg()
    _s(c, "S3").short_lots = 11
    assert resolve_lots(c, "S3", False) == 11        # overridden
    assert resolve_lots(c, "S3", True) == c.long.lots  # other side untouched
    assert resolve_lots(c, "S2", False) == c.short.lots  # other strike untouched


def test_max_trades_zero_is_a_real_override_meaning_unlimited():
    """The reason the sentinel is None and not 0."""
    c = _cfg()
    c.short.max_trades = 3
    _s(c, "S3").short_max_trades = 0
    assert resolve_max_trades(c, "S3", False) == 0     # unlimited, NOT the leg's 3
    assert resolve_max_trades(c, "S2", False) == 3     # still inherits


def test_out_of_range_override_inherits_rather_than_sizing_an_order():
    c = _cfg()
    _s(c, "S3").short_lots = 0        # lots must be >= 1
    _s(c, "S3").short_max_trades = -1  # max_trades must be >= 0
    assert resolve_lots(c, "S3", False) == c.short.lots
    assert resolve_max_trades(c, "S3", False) == c.short.max_trades


# ── Serialization: the silent-wipe hazard ────────────────────────────────────

def test_old_shape_json_loads_as_all_none():
    """Config files written before this feature must load unchanged."""
    c = _cfg()
    d = c.to_dict()
    d["strikes"] = [
        {"label": s["label"], "enabled": s["enabled"], "chart": s["chart"],
         "show_index": s["show_index"], "price": s["price"]}
        for s in d["strikes"]
    ]
    loaded = StrategyConfig.from_dict(d)
    for s in loaded.strikes:
        assert (s.short_lots, s.long_lots, s.short_max_trades, s.long_max_trades) == (None,) * 4


def test_to_dict_emits_the_override_keys_as_null_when_inheriting():
    for s in _cfg().to_dict()["strikes"]:
        for k in ("shortLots", "longLots", "shortMaxTrades", "longMaxTrades"):
            assert k in s and s[k] is None


def test_round_trip_preserves_overrides_including_zero():
    """PUT /config replaces the strikes list wholesale — a to_dict→from_dict
    round-trip must not drop overrides, or every save would wipe them."""
    c = _cfg()
    _s(c, "S2").short_lots = 4
    _s(c, "S2").short_max_trades = 0      # 0 must survive, not collapse to inherit
    _s(c, "S4").long_lots = 8
    _s(c, "S4").long_max_trades = 2

    back = StrategyConfig.from_dict(c.to_dict())
    assert _s(back, "S2").short_lots == 4
    assert _s(back, "S2").short_max_trades == 0
    assert _s(back, "S4").long_lots == 8
    assert _s(back, "S4").long_max_trades == 2
    assert _s(back, "S1").short_lots is None      # untouched strikes still inherit
    assert resolve_max_trades(back, "S2", False) == 0


@pytest.mark.parametrize("bad", ["abc", -5, None, ""])
def test_invalid_override_never_breaks_config_load(bad):
    c = _cfg()
    d = c.to_dict()
    for s in d["strikes"]:
        s["shortLots"] = bad
    loaded = StrategyConfig.from_dict(d)          # must not raise
    assert all(s.short_lots is None for s in loaded.strikes)


# ── PUT /config merge: overrides survive ANY client, not just the current UI ──

def _put(existing: StrategyConfig, payload: dict) -> StrategyConfig:
    """Exactly what PUT /api/v1/strategy/config does to a payload."""
    from app.routes.strategy_routes import _deep_merge, _STRATEGY_OWNED_KEYS
    owned = {k: v for k, v in payload.items() if k in _STRATEGY_OWNED_KEYS}
    return StrategyConfig.from_dict(_deep_merge(existing.to_dict(), owned))


def _with_overrides() -> StrategyConfig:
    c = _cfg()
    _s(c, "S2").short_lots = 4
    _s(c, "S2").short_max_trades = 0     # 0 = unlimited, a real override
    return StrategyConfig.from_dict(c.to_dict())


def test_legacy_client_omitting_override_keys_does_not_wipe_them():
    """The original hazard: strikes is a list, and lists used to replace wholesale,
    so any client that didn't know about overrides erased them on every save."""
    saved = _with_overrides()
    legacy = {"strikes": [
        {"label": f"S{i}", "enabled": True, "chart": False, "show_index": True, "price": 25000.0}
        for i in range(1, 6)]}
    after = _put(saved, legacy)
    assert resolve_lots(after, "S2", False) == 4
    assert resolve_max_trades(after, "S2", False) == 0


def test_partial_client_sending_only_label_and_price_keeps_overrides():
    saved = _with_overrides()
    after = _put(saved, {"strikes": [{"label": "S2", "price": 26000.0}]})
    assert resolve_lots(after, "S2", False) == 4
    assert _s(after, "S2").price == 26000.0          # the sent field still applies


def test_explicit_null_clears_an_override_back_to_inherit():
    """Omitted means 'unchanged'; null means 'inherit'. The UI relies on this to
    let a user blank a box and actually clear the override."""
    saved = _with_overrides()
    after = _put(saved, {"strikes": [{"label": "S2", "shortLots": None}]})
    assert _s(after, "S2").short_lots is None
    assert resolve_lots(after, "S2", False) == after.short.lots


def test_explicit_value_still_wins():
    after = _put(_with_overrides(), {"strikes": [{"label": "S2", "shortLots": 9}]})
    assert resolve_lots(after, "S2", False) == 9


def test_payload_still_defines_strike_membership():
    """Merging by label must not resurrect strikes the payload dropped."""
    after = _put(_with_overrides(), {"strikes": [{"label": "S1"}, {"label": "S3"}]})
    assert [s.label for s in after.strikes] == ["S1", "S3"]


def test_merge_tolerates_rows_without_a_label():
    from app.routes.strategy_routes import _merge_strike_list
    out = _merge_strike_list([{"label": "S1", "shortLots": 3}], [{"price": 1.0}, "junk"])
    assert out == [{"price": 1.0}, "junk"]


# ── Effect on the frozen entry gate ──────────────────────────────────────────

def _can_short(config, label, cnt):
    allowed, reason = can_enter_short(
        sell_cond=True, lSig=0, lSigLong=0, cnt_short=cnt,
        short_en=True, strike_en=True,
        max_short_trades=resolve_max_trades(config, label, False),
        restrict_scope=False, scope_allowed=True,
        in_session=True, can_short_start=True, day_enabled=True,
        ignore_logic=False, forced_entry_used=False,
    )
    return allowed, reason


def test_per_strike_limit_blocks_one_strike_while_another_still_enters():
    c = _cfg()
    c.short.max_trades = 5          # leg-wide default
    _s(c, "S2").short_max_trades = 1  # S2 capped at a single trade

    # S2 has already taken its one trade → blocked at its own limit.
    allowed, reason = _can_short(c, "S2", cnt=1)
    assert allowed is False and "max_short_trades (1/1)" in reason

    # S3 inherits the leg limit of 5 → same count is still fine.
    allowed, _ = _can_short(c, "S3", cnt=1)
    assert allowed is True


def test_entry_engine_is_not_config_aware():
    """The frozen engine must stay a pure function of its parameters."""
    import inspect
    import app.strategy.entry_engine as ee
    src = inspect.getsource(ee)
    assert "StrategyConfig" not in src
    assert "resolve_max_trades" not in src
