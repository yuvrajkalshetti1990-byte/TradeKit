"""Project A6 — fail-closed SIDE_AWARE_RECON_REQUIRED guardrail.

Pins the guardrail (NOT reconciliation, NOT Project B): the LIVE submit gate
(`ExecutionService._readiness_ok`, which PAPER never reaches) blocks LIVE entries
with SIDE_AWARE_RECON_REQUIRED whenever BOTH LONG and SHORT are enabled — because
account-level reconciliation cannot attribute a broker order/position to a side
until Project B ships. Single-side LIVE does NOT get this blocker. Fail-closed: an
unreadable config blocks.

The gate adds ONLY this blocker + its explanatory reason; no reconciliation logic.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.execution_service import ExecutionService  # noqa: E402
from app.strategy.config import StrategyConfig, IndexType  # noqa: E402


def _runner(short_en: bool, long_en: bool):
    cfg = StrategyConfig(index=IndexType.NIFTY)
    cfg.short.enabled = short_en
    cfg.long.enabled = long_en
    r = type("R", (), {})()
    r.config = cfg
    return r


def _has_side_aware(reasons):
    return any("SIDE_AWARE_RECON_REQUIRED" in r for r in reasons)


@pytest.mark.asyncio
async def test_both_sides_enabled_blocks_live_with_side_aware_recon():
    svc = ExecutionService(_runner(short_en=True, long_en=True))
    allowed, reasons = await svc._readiness_ok()
    assert allowed is False
    assert _has_side_aware(reasons)


@pytest.mark.asyncio
async def test_single_side_does_not_add_side_aware_recon():
    # SHORT-only: the A6 blocker must NOT be present (other gates may still block,
    # but SIDE_AWARE_RECON_REQUIRED specifically does not apply to single-side LIVE).
    svc = ExecutionService(_runner(short_en=True, long_en=False))
    _allowed, reasons = await svc._readiness_ok()
    assert not _has_side_aware(reasons)
    # LONG-only: symmetric.
    svc2 = ExecutionService(_runner(short_en=False, long_en=True))
    _allowed2, reasons2 = await svc2._readiness_ok()
    assert not _has_side_aware(reasons2)


@pytest.mark.asyncio
async def test_unreadable_config_fails_closed():
    class _BadCfg:
        @property
        def short(self):
            raise RuntimeError("boom")
        long = None
    r = type("R", (), {})()
    r.config = _BadCfg()
    svc = ExecutionService(r)
    allowed, reasons = await svc._readiness_ok()
    assert allowed is False
    assert _has_side_aware(reasons)
