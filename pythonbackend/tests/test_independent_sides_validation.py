"""Project A1 — independent LONG/SHORT strike-selection validation.

Permanent regression tests documenting the INTENDED "only one side enabled"
behavior: the disjoint-restricted-scope assumption is enforced ONLY when BOTH
LONG and SHORT are enabled. When exactly one side is enabled there is no
cross-side collision possible, so validation must PASS even if the (disabled)
other side's scope would overlap — and a config SAVE must succeed.

Scope guardrail (operator decision, A1): validation is config-time only. These
tests deliberately do NOT touch runtime, rehydration, or execution logic.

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
from app.strategy.types import IndexType  # noqa: E402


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


def _default_overlapping() -> StrategyConfig:
    """Default NIFTY config. Enabled strikes = {S2,S3,S4}; default scopes are
    short={S2,S3,S4}, long={S2,S4} — i.e. they OVERLAP on {S2,S4}. This overlap
    is exactly what must be IGNORED when only one side is enabled."""
    return StrategyConfig(index=IndexType.NIFTY)


@pytest.mark.asyncio
async def test_only_short_enabled_ignores_overlap(isolated_config):
    """LONG disabled → the short/long scope overlap is irrelevant. Validation
    passes and a Strategy Settings save succeeds (no SIDE_STRIKE_OVERLAP)."""
    cfg = _default_overlapping()
    # Contrast (documents the single-side rule): with BOTH sides enabled this
    # exact config is REJECTED for overlapping on {S2,S4}.
    assert cfg.validate_independent_sides() == (
        False, "SIDE_STRIKE_OVERLAP", {"sharedStrikes": ["S2", "S4"]}
    )
    # Disable LONG → only SHORT is active → the overlap can no longer collide,
    # so validation must PASS on the same otherwise-overlapping scopes.
    cfg.long.enabled = False
    assert cfg.validate_independent_sides() == (True, "", {})

    cfg.save_to_disk()
    # A save that changes only a SHORT field must succeed while LONG stays off.
    result = await update_config(
        ConfigUpdateRequest(config={"index": "NIFTY", "short": {"startTime": "10:30"}})
    )
    assert result["status"] == "success", result


@pytest.mark.asyncio
async def test_only_long_enabled_ignores_overlap(isolated_config):
    """SHORT disabled → symmetric to the above. Validation passes and save
    succeeds even though the two sides' scopes would overlap if both were on."""
    cfg = _default_overlapping()
    assert cfg.validate_independent_sides() == (
        False, "SIDE_STRIKE_OVERLAP", {"sharedStrikes": ["S2", "S4"]}
    )
    # Disable SHORT → only LONG is active → validation must PASS.
    cfg.short.enabled = False
    assert cfg.validate_independent_sides() == (True, "", {})

    cfg.save_to_disk()
    result = await update_config(
        ConfigUpdateRequest(config={"index": "NIFTY", "long": {"startTime": "10:30"}})
    )
    assert result["status"] == "success", result
