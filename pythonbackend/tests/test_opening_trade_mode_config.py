"""Opening Trade Mode — Phase 1 (config model + API validation).

Feature: docs/AUDIT_SINGLE_LEG_STRIKE_SELECTION.md (v2.1) + docs/IMPL_PLAN_OPENING_TRADE_MODE.md.

`openingTradeMode` (BOTH | CE_ONLY | PE_ONLY, default BOTH) on the short/long
sections selects the instrument of the ignore_logic OPENING entry only.
Phase 1 covers: dataclass defaults, to_dict/from_dict round-trip, disk
persistence, defense-in-depth normalization, and PUT /strategy/config enum
validation (invalid value -> explicit error, config NOT saved).

No runner, no broker calls, no real disk: config path redirected to tmp,
get_runner forced to None (same harness as test_config_integrity_merge.py).
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.routes import strategy_routes  # noqa: E402
from app.routes.strategy_routes import ConfigUpdateRequest, update_config  # noqa: E402
from app.strategy.config import (  # noqa: E402
    OPENING_TRADE_MODES,
    StrategyConfig,
    opening_option_type,
)
from app.strategy.types import IndexType, OptionType  # noqa: E402


@pytest.fixture
def isolated_config(monkeypatch, tmp_path):
    """Redirect config persistence to a tmp file and disable the runner."""
    cfg_path = tmp_path / "strategy_config_nifty.json"
    monkeypatch.setattr(
        StrategyConfig, "_get_path", staticmethod(lambda index: str(cfg_path))
    )
    monkeypatch.setattr(strategy_routes, "get_runner", lambda idx: None)
    return cfg_path


def _seed_config() -> StrategyConfig:
    """Baseline config that passes validate_independent_sides (long disabled)."""
    cfg = StrategyConfig(index=IndexType.NIFTY)
    cfg.long.enabled = False
    return cfg


# ── Dataclass / serialization ──────────────────────────────────────────────


def test_default_is_both():
    cfg = StrategyConfig()
    assert cfg.short.opening_trade_mode == "BOTH"
    assert cfg.long.opening_trade_mode == "BOTH"
    assert OPENING_TRADE_MODES == ("BOTH", "CE_ONLY", "PE_ONLY")


def test_round_trip():
    cfg = StrategyConfig()
    cfg.short.opening_trade_mode = "CE_ONLY"
    cfg.long.opening_trade_mode = "PE_ONLY"
    d = cfg.to_dict()
    assert d["short"]["openingTradeMode"] == "CE_ONLY"
    assert d["long"]["openingTradeMode"] == "PE_ONLY"
    back = StrategyConfig.from_dict(d)
    assert back.short.opening_trade_mode == "CE_ONLY"
    assert back.long.opening_trade_mode == "PE_ONLY"


def test_old_json_loads_as_both():
    """A pre-feature config dict (no openingTradeMode keys) loads as BOTH."""
    d = StrategyConfig().to_dict()
    d["short"].pop("openingTradeMode")
    d["long"].pop("openingTradeMode")
    back = StrategyConfig.from_dict(d)
    assert back.short.opening_trade_mode == "BOTH"
    assert back.long.opening_trade_mode == "BOTH"


def test_unknown_value_normalizes_to_both():
    d = StrategyConfig().to_dict()
    d["short"]["openingTradeMode"] = "CE"        # invalid (must be CE_ONLY)
    d["long"]["openingTradeMode"] = "SINGLE"     # invalid
    back = StrategyConfig.from_dict(d)
    assert back.short.opening_trade_mode == "BOTH"
    assert back.long.opening_trade_mode == "BOTH"


def test_case_insensitive_parse():
    d = StrategyConfig().to_dict()
    d["short"]["openingTradeMode"] = "ce_only"
    d["long"]["openingTradeMode"] = " Pe_Only "
    back = StrategyConfig.from_dict(d)
    assert back.short.opening_trade_mode == "CE_ONLY"
    assert back.long.opening_trade_mode == "PE_ONLY"


def test_opening_option_type_mapping():
    assert opening_option_type("BOTH") is OptionType.STR
    assert opening_option_type("CE_ONLY") is OptionType.CE
    assert opening_option_type("PE_ONLY") is OptionType.PE
    assert opening_option_type("garbage") is OptionType.STR
    assert opening_option_type(None) is OptionType.STR
    assert opening_option_type("ce_only") is OptionType.CE  # normalizes case


def test_save_load_disk_round_trip(isolated_config):
    cfg = _seed_config()
    cfg.short.opening_trade_mode = "CE_ONLY"
    cfg.save_to_disk()
    loaded = StrategyConfig.load_from_disk(IndexType.NIFTY)
    assert loaded.short.opening_trade_mode == "CE_ONLY"
    assert loaded.long.opening_trade_mode == "BOTH"


# ── PUT /api/v1/strategy/config ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_put_rejects_invalid(isolated_config):
    seed = _seed_config()
    seed.save_to_disk()

    payload = {"index": "NIFTY", "short": {"openingTradeMode": "SINGLE"}}
    result = await update_config(ConfigUpdateRequest(config=payload))
    assert result["status"] == "error", result
    assert result["code"] == "OPENING_TRADE_MODE_INVALID"
    assert result["section"] == "short"

    # Config on disk unchanged.
    loaded = StrategyConfig.load_from_disk(IndexType.NIFTY)
    assert loaded.short.opening_trade_mode == "BOTH"


@pytest.mark.asyncio
async def test_put_accepts_and_persists(isolated_config):
    seed = _seed_config()
    seed.save_to_disk()

    payload = {"index": "NIFTY", "short": {"openingTradeMode": "CE_ONLY"}}
    result = await update_config(ConfigUpdateRequest(config=payload))
    assert result["status"] == "success", result

    loaded = StrategyConfig.load_from_disk(IndexType.NIFTY)
    assert loaded.short.opening_trade_mode == "CE_ONLY"
    # GET path serializes the key.
    assert loaded.to_dict()["short"]["openingTradeMode"] == "CE_ONLY"


@pytest.mark.asyncio
async def test_stale_client_preserves_mode(isolated_config):
    """LIVE-10E merge-only persistence: a stale client that omits the key
    PRESERVES the saved mode (key-wise dict merge). Only an explicit
    openingTradeMode in the payload can change it.

    NOTE: this supersedes the audit R4 'resets to BOTH' expectation — the
    merge-only PUT gives strictly safer behavior (no silent reset), pinned here.
    """
    seed = _seed_config()
    seed.short.opening_trade_mode = "CE_ONLY"
    seed.save_to_disk()

    # Stale client: touches startTime, never heard of openingTradeMode.
    payload = {"index": "NIFTY", "short": {"startTime": "10:00"}}
    result = await update_config(ConfigUpdateRequest(config=payload))
    assert result["status"] == "success", result

    loaded = StrategyConfig.load_from_disk(IndexType.NIFTY)
    assert loaded.short.opening_trade_mode == "CE_ONLY"
    assert loaded.short.start_time == "10:00"


@pytest.mark.asyncio
async def test_put_case_insensitive_accept(isolated_config):
    seed = _seed_config()
    seed.save_to_disk()

    payload = {"index": "NIFTY", "long": {"openingTradeMode": "pe_only"}}
    result = await update_config(ConfigUpdateRequest(config=payload))
    assert result["status"] == "success", result
    loaded = StrategyConfig.load_from_disk(IndexType.NIFTY)
    assert loaded.long.opening_trade_mode == "PE_ONLY"
