"""Phase 1C — single execution-mode authority (audit P0-3).

`PUT /api/v1/strategy/config` must fail closed on any non-PAPER
``executionMode`` BEFORE the config is parsed/saved or the runner is touched.
Broker Registry / readiness remains the single LIVE authority.

No broker calls. No disk writes: the PAPER pass-through case is proven with a
sentinel monkeypatch on ``StrategyConfig.from_dict`` so the handler never
reaches the save/restart path.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.routes import strategy_routes  # noqa: E402
from app.routes.strategy_routes import ConfigUpdateRequest, update_config  # noqa: E402


class _SentinelReached(Exception):
    """Raised by the patched from_dict — proves the guard let the request through."""


@pytest.fixture
def parse_sentinel(monkeypatch):
    def _boom(_data):
        raise _SentinelReached()

    monkeypatch.setattr(
        strategy_routes.StrategyConfig, "from_dict", staticmethod(_boom)
    )


def _req(execution_mode=None) -> ConfigUpdateRequest:
    cfg = {"index": "NIFTY"}
    if execution_mode is not None:
        cfg["executionMode"] = execution_mode
    return ConfigUpdateRequest(config=cfg)


# ── LIVE (and any non-PAPER) is rejected fail-closed ─────────────


@pytest.mark.asyncio
async def test_live_mode_rejected(parse_sentinel):
    # Sentinel active: if the guard failed, from_dict would raise.
    result = await update_config(_req("LIVE"))
    assert result["status"] == "error"
    assert result["code"] == "LIVE_MODE_BLOCKED_BY_BROKER_REGISTRY"
    assert "Broker Readiness" in result["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["live", "Live", " LIVE ", "FOO", "PAPER_LIVE", ""])
async def test_non_paper_variants_rejected(parse_sentinel, mode):
    result = await update_config(_req(mode))
    assert result["code"] == "LIVE_MODE_BLOCKED_BY_BROKER_REGISTRY", mode


@pytest.mark.asyncio
async def test_rejection_happens_before_parsing(parse_sentinel):
    # Explicit: guard returns BEFORE StrategyConfig.from_dict — no config
    # object is constructed, nothing can be saved.
    result = await update_config(_req("LIVE"))
    assert result["code"] == "LIVE_MODE_BLOCKED_BY_BROKER_REGISTRY"


# ── PAPER (and absent mode) passes the guard ─────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["PAPER", "paper", " Paper "])
async def test_paper_passes_guard(parse_sentinel, mode):
    with pytest.raises(_SentinelReached):
        await update_config(_req(mode))


@pytest.mark.asyncio
async def test_absent_mode_passes_guard(parse_sentinel):
    # No executionMode in payload → defaults to PAPER downstream; guard
    # must not block it.
    with pytest.raises(_SentinelReached):
        await update_config(_req(None))


# ── single-authority invariants (source-level) ───────────────────


def test_from_dict_live_branch_unchanged():
    # Broker-registry remains the LIVE authority; this phase did NOT touch
    # strategy/config.py. The from_dict LIVE branch still exists (used by
    # disk load), but is unreachable from the API route for LIVE payloads.
    src = (
        Path(__file__).resolve().parents[1] / "app" / "strategy" / "config.py"
    ).read_text()
    assert '"LIVE" if data["executionMode"] == "LIVE" else "PAPER"' in src


def test_route_guard_precedes_from_dict_call():
    src = (
        Path(__file__).resolve().parents[1]
        / "app"
        / "routes"
        / "strategy_routes.py"
    ).read_text()
    guard_pos = src.find("LIVE_MODE_BLOCKED_BY_BROKER_REGISTRY")
    # LIVE-10E changed parsing to merge-only persistence; the guard must still
    # precede the (now merge-based) config construction.
    parse_pos = src.find("new_config = StrategyConfig.from_dict(merged_cfg)")
    assert guard_pos != -1 and parse_pos != -1
    assert guard_pos < parse_pos
