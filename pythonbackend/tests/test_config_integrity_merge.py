"""LIVE-10E — Strategy configuration integrity (merge-only persistence).

`PUT /api/v1/strategy/config` (Strategy Settings) must modify ONLY
Strategy-owned sections. A save that changes one Strategy field must leave
every non-owned section — MTM, broker, execution mode, risk — byte-identical.

This is the permanent guard against the wholesale-replace corruption where a
Strategy Settings save silently reset MTM (kill-switch OFF), broker (→ FYERS),
and risk limits to defaults.

No runner, no broker calls, no real disk: the config path is redirected to a
tmp file and get_runner is forced to None (save-only branch).
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.routes import strategy_routes  # noqa: E402
from app.routes.strategy_routes import ConfigUpdateRequest, update_config  # noqa: E402
from app.strategy.config import StrategyConfig  # noqa: E402
from app.strategy.types import BrokerType, IndexType  # noqa: E402


@pytest.fixture
def isolated_config(monkeypatch, tmp_path):
    """Redirect config persistence to a tmp file and disable the runner."""
    cfg_path = tmp_path / "strategy_config_nifty.json"
    monkeypatch.setattr(
        StrategyConfig, "_get_path", staticmethod(lambda index: str(cfg_path))
    )
    # No runner → update_config takes the save-only branch (no broker adapter).
    monkeypatch.setattr(strategy_routes, "get_runner", lambda idx: None)
    return cfg_path


def _seed_full_config() -> StrategyConfig:
    """A complete config with NON-default MTM, broker, risk, execution."""
    cfg = StrategyConfig(index=IndexType.NIFTY)
    cfg.broker = BrokerType.ZERODHA
    cfg.execution_mode = "PAPER"
    # Non-default MTM (account kill-switch ENABLED with custom values).
    cfg.mtm.account.enabled = True
    cfg.mtm.account.mtm_target = 61000.0
    cfg.mtm.account.trail_trigger = 61000.0
    cfg.mtm.account.trail_jump = 12345.0
    cfg.mtm.account.mtm_sl = 21000.0
    cfg.mtm.strategy.enabled = True
    cfg.mtm.strategy.mtm_sl = 5000.0
    # Non-default risk kill switches.
    cfg.risk.max_daily_loss = 77777.0
    cfg.risk.max_consecutive_losses = 9
    # Strategy-owned baseline we will partially change.
    cfg.long.enabled = False
    cfg.short.start_time = "09:15"
    cfg.short.lots = 4
    return cfg


@pytest.mark.asyncio
async def test_strategy_save_preserves_unowned_sections(isolated_config):
    # Arrange: seed disk with the full config.
    original = _seed_full_config()
    original.save_to_disk()
    before = original.to_dict()

    # Act: a Strategy Settings save that changes ONLY the short entry time.
    payload = {"index": "NIFTY", "short": {"startTime": "10:30"}}
    result = await update_config(ConfigUpdateRequest(config=payload))
    assert result["status"] == "success", result

    # Assert: reload from disk and compare section-by-section.
    after = StrategyConfig.load_from_disk(IndexType.NIFTY).to_dict()

    # The one intended change.
    assert after["short"]["startTime"] == "10:30"

    # Unowned sections must be byte-identical to before.
    assert after["mtm"] == before["mtm"], "MTM config must be preserved"
    assert after["broker"] == before["broker"] == "ZERODHA", "broker must be preserved"
    assert after["executionMode"] == before["executionMode"] == "PAPER"
    assert after["risk"] == before["risk"], "risk config must be preserved"

    # Strategy-owned fields not touched by the payload must also survive
    # (merge, not wholesale replace of the `short` block).
    assert after["short"]["lots"] == before["short"]["lots"] == 4

    # Nothing else in `short` changed except startTime.
    before_short = dict(before["short"])
    after_short = dict(after["short"])
    before_short.pop("startTime")
    after_short.pop("startTime")
    assert after_short == before_short


@pytest.mark.asyncio
async def test_payload_cannot_modify_unowned_sections(isolated_config):
    """Even if a payload SMUGGLES mtm/broker/risk, they are ignored."""
    original = _seed_full_config()
    original.save_to_disk()
    before = original.to_dict()

    # Hostile payload: tries to disable MTM, flip broker, and weaken risk.
    payload = {
        "index": "NIFTY",
        "short": {"startTime": "11:00"},
        "mtm": {"account": {"enabled": False, "mtmSl": 0.0}},
        "broker": "FYERS",
        "risk": {"maxDailyLoss": 1.0},
    }
    result = await update_config(ConfigUpdateRequest(config=payload))
    assert result["status"] == "success", result

    after = StrategyConfig.load_from_disk(IndexType.NIFTY).to_dict()
    assert after["short"]["startTime"] == "11:00"          # owned change applied
    assert after["mtm"] == before["mtm"]                    # smuggled mtm ignored
    assert after["broker"] == "ZERODHA"                     # smuggled broker ignored
    assert after["risk"] == before["risk"]                  # smuggled risk ignored


@pytest.mark.asyncio
async def test_trade_days_round_trip(isolated_config):
    """Short/Long trade days persist through a Strategy Settings save."""
    original = _seed_full_config()
    original.save_to_disk()

    payload = {
        "index": "NIFTY",
        "short": {"days": {"mon": True, "tue": False, "wed": True, "thu": False, "fri": True}},
        "long": {"days": {"mon": False, "tue": True, "wed": False, "thu": True, "fri": False}},
    }
    result = await update_config(ConfigUpdateRequest(config=payload))
    assert result["status"] == "success", result

    after = StrategyConfig.load_from_disk(IndexType.NIFTY)
    assert (after.short.days.mon, after.short.days.tue, after.short.days.wed,
            after.short.days.thu, after.short.days.fri) == (True, False, True, False, True)
    assert (after.long.days.mon, after.long.days.tue, after.long.days.wed,
            after.long.days.thu, after.long.days.fri) == (False, True, False, True, False)
