"""Project B3D — the A6 `SIDE_AWARE_RECON_REQUIRED` guardrail is REMOVED.

This file previously pinned the A6 fence (both-legs-enabled → hard block). B3D removes
that fence: side-aware reconciliation now exists, and both-side LIVE is gated PER SIDE at
the submit boundary (see test_b3d_per_side_submit_gate.py), not by a config-level block in
ExecutionService._readiness_ok. These tests assert the fence is gone — enabling both LONG
and SHORT must NEVER produce SIDE_AWARE_RECON_REQUIRED anymore.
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
async def test_both_sides_enabled_no_longer_blocks_with_side_aware_recon():
    # The A6 fence is gone: enabling BOTH sides must not append the A6 reason. (Other
    # readiness gates may still block, but never with SIDE_AWARE_RECON_REQUIRED.)
    svc = ExecutionService(_runner(short_en=True, long_en=True))
    _allowed, reasons = await svc._readiness_ok()
    assert not _has_side_aware(reasons)


@pytest.mark.asyncio
async def test_single_side_also_has_no_side_aware_recon():
    svc = ExecutionService(_runner(short_en=True, long_en=False))
    _allowed, reasons = await svc._readiness_ok()
    assert not _has_side_aware(reasons)
    svc2 = ExecutionService(_runner(short_en=False, long_en=True))
    _allowed2, reasons2 = await svc2._readiness_ok()
    assert not _has_side_aware(reasons2)


def test_side_aware_reason_string_removed_from_block_map():
    # The explanatory reason mapping was removed with the fence.
    import app.services.execution_service as es
    assert "SIDE_AWARE_RECON_REQUIRED" not in es._LIVE_BLOCK_REASON
