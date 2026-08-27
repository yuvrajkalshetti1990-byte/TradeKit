"""
Strategy API routes — control endpoints for the strategy engine.

These are ADDITIVE routes — they do NOT modify any existing endpoints.
They are mounted alongside the existing api_routes.py and auth_routes.py.
"""

from __future__ import annotations

import logging
import pytz
from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.strategy.config import StrategyConfig
from app.strategy.strategy_runner import (
    get_all_runners,
    get_runner,
    start_runner,
    stop_runner,
)
from app.strategy.types import IndexType
from app.models.market_model import is_market_open

logger = logging.getLogger(__name__)
from app.services.snapshot_service import build_table_snapshot
from app.services.chart_label_service import (  # noqa: F401  (chart-data/candle-debug consume these)
    _snap_to_candle_iso, _visuals_from_config, _build_chart_labels, _r,
)

router = APIRouter(prefix="/api/v1/strategy", tags=["strategy"])


# ---------------------------------------------------------------------------
# Request/Response models
# ---------------------------------------------------------------------------

class StartRequest(BaseModel):
    index: str = "NIFTY"
    config: dict[str, Any] | None = None


class StopRequest(BaseModel):
    index: str = "NIFTY"
    squareOff: bool = True
    # Recommendation #2 — explicit, audited override to stop the engine even while a LIVE
    # position is open (leaves the position unmanaged). Never defaults on.
    force: bool = False


class SquareOffAllRequest(BaseModel):
    index: str = "NIFTY"
    # ALL = strategy + manual/QTP (the operator default — "flatten everything").
    # STRATEGY = auto strategy trades only; manual/QTP positions are left open.
    scope: str = "ALL"


class ConfigUpdateRequest(BaseModel):
    config: dict[str, Any]


# ---------------------------------------------------------------------------
# LIVE-10E — Strategy configuration ownership + merge-only persistence
# ---------------------------------------------------------------------------
# Strategy Settings owns ONLY these top-level config keys. MTM (mtm.*), Broker
# (broker / executionMode / tradingMode), Risk (risk.*), and simulation
# (slippage.*) are owned by other surfaces and MUST be preserved byte-for-byte
# across a Strategy Settings save. A PUT /config payload may therefore only
# modify the keys below; every other section is carried over from disk.
_STRATEGY_OWNED_KEYS = frozenset({
    "index",
    "expiry_dd", "expiry_mm", "expiry_yy",
    "start_dd", "start_mm", "start_yy", "end_dd", "end_mm", "end_yy",
    "strikes", "logic", "short", "long", "visuals",
    "strategyTag", "timeframeMinutes", "initialCapital",
})

# `risk` is deliberately NOT strategy-owned (test_config_integrity_merge pins that a
# payload cannot smuggle mtm/broker/risk). Exactly ONE field inside it is operator-
# editable from Strategy Settings — the consecutive-loss kill switch — so it is
# allowlisted by name rather than opening the whole section. Everything else in
# config.risk stays unreachable from this route.
_RISK_FIELDS_EDITABLE_FROM_STRATEGY_SETTINGS = frozenset({"maxConsecutiveLosses"})


def _merge_strike_list(
    base: list[Any] | None, override: list[Any] | None
) -> list[Any]:
    """Merge the ``strikes`` list BY LABEL instead of replacing it wholesale.

    Why this is not the generic list rule: a strike row is an identified record
    (``label`` = S1..S5), not an anonymous list element. Replacing the list meant a
    client that omitted any strike field silently ERASED it — and after per-strike
    lots/max-trades overrides were added, a legacy or partial client doing a normal
    settings save would wipe every override on disk without an error. Merge-only
    persistence is already the documented contract for this endpoint
    (see _STRATEGY_OWNED_KEYS); this extends it inside the strikes list so it holds
    for ANY client, not just the current UI.

    Semantics:
      * the OVERRIDE list defines membership and order — a strike absent from the
        payload is still dropped, so replacing the strike set stays possible;
      * for each payload row, fields are merged onto the saved row with the same
        label, so an OMITTED key keeps its stored value;
      * an EXPLICIT key always wins, including ``None`` — that is how the UI clears
        an override back to "inherit". Omitted ≠ null: omitted means "unchanged",
        null means "inherit".
      * rows without a usable label are passed through untouched (nothing to match).
    """
    if not isinstance(override, list):
        return override  # type: ignore[return-value]
    by_label: dict[Any, dict[str, Any]] = {}
    for row in base or ():
        if isinstance(row, dict) and row.get("label") is not None:
            by_label[row["label"]] = row

    merged: list[Any] = []
    for row in override:
        if not isinstance(row, dict):
            merged.append(row)
            continue
        saved = by_label.get(row.get("label"))
        merged.append({**saved, **row} if saved else row)
    return merged


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge ``override`` into a copy of ``base``.

    Dicts merge key-wise; lists and scalars replace — EXCEPT ``strikes``, which is a
    list of label-identified records and is merged per-label by _merge_strike_list so
    an omitted field cannot silently erase stored per-strike state. Used to apply a
    partial, Strategy-owned config payload onto the existing saved config without
    dropping unrelated (MTM / broker / risk) sections.
    """
    out = dict(base)
    for k, v in override.items():
        if k == "strikes" and isinstance(v, list) and isinstance(out.get(k), list):
            out[k] = _merge_strike_list(out[k], v)
            continue
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

def _merge_execution_orchestrator(data: dict[str, Any]) -> dict[str, Any]:
    """Overlay the execution-mode state onto a status payload.

    ``executionMode`` reports the SELECTED mode — the honest execution ROUTING
    authority — so the UI never implies PAPER while the operator has LIVE selected (and
    vice versa). Readiness is surfaced separately as ``liveReady`` +
    ``executionStatus`` / ``executionReason`` / ``executionWarnings``. (LIVE-27: the
    duplicated ``effectiveMode`` field was removed; ``executionStatus`` is the only
    readiness status surface.)"""
    try:
        from app.services import execution_orchestrator as orch
        st = orch.get_state()
        data["selectedMode"] = st["selectedMode"]
        data["executionMode"] = st["selectedMode"]         # routing authority = SELECTED
        data["liveReady"] = (st["status"] == orch.STATUS_LIVE_ACTIVE)
        data["executionStatus"] = st["status"]
        data["executionReason"] = st["reason"]
        data["executionWarnings"] = st["warnings"]
        data["executionPreparation"] = st["preparation"]
        data["emergencyStop"] = st["emergencyStop"]
    except Exception as exc:  # status must never fail on orchestrator hiccup
        logger.warning(f"EXEC_ORCH_STATUS_MERGE_FAILED | {type(exc).__name__}")
    return data


@router.get("/status")
async def strategy_status(index: str = "NIFTY") -> dict[str, Any]:
    """Get the current strategy engine status."""
    try:
        idx = IndexType(index)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid index: {index}")

    runner = get_runner(idx)
    if runner is None:
        # Load config from disk to provide context even when stopped
        from app.strategy.config import StrategyConfig
        config = StrategyConfig.load_from_disk(idx)
        return {
            "status": "success",
            "data": _merge_execution_orchestrator({
                "engineRunning": False,
                "lastDataReceivedAt": None,
                "marketOpen": is_market_open(),
                "index": index,
                "message": "Engine not started",
                "config": config.to_dict(),
                "strikes": {},
                "executionMode": "PAPER",
                "account": {
                    "initialCapital": config.initial_capital,
                    "currentCapital": config.initial_capital,
                    "realizedPnl": 0,
                    "floatingPnl": 0,
                    "totalPnl": 0
                }
            }),
        }

    status = runner.get_status()
    status["marketOpen"] = is_market_open()
    status = _merge_execution_orchestrator(status)
    return {"status": "success", "data": status}


async def _preflight_symbols(config: StrategyConfig) -> tuple[bool, list[str]]:
    """Validate CE+PE symbols via Fyers REST before engine start.

    Returns (True, []) when all symbols are valid or Fyers is offline (can't check).
    Returns (False, [<rejected>]) when Fyers is connected and rejects symbols (-300).
    Never blocks startup when the token is missing or the quote call fails for
    a non-symbol reason (rate-limit, auth error, network).
    """
    import asyncio
    from app.models import fyers_model as _fm
    from app.strategy.data_engine import build_fyers_symbol

    if not _fm._access_token:
        return True, []

    symbols: list[str] = []
    for sc in config.strikes:
        if not sc.enabled or sc.price <= 0:
            continue
        for opt in ("CE", "PE"):
            sym = build_fyers_symbol(
                config.index.value, sc.price, opt,
                config.expiry_yy, config.expiry_mm, config.expiry_dd,
            )
            symbols.append(sym)

    if not symbols:
        return True, []

    try:
        resp = await asyncio.to_thread(_fm.fetch_quotes, symbols, False)
    except Exception as exc:
        logger.warning(f"PREFLIGHT_SYMBOL_SKIP | error={exc}")
        return True, []

    if not resp:
        return True, []

    if resp.get("s") == "error" and resp.get("code") == -300:
        rejected: list[str] = resp.get("invalid_symbols") or symbols
        logger.warning(f"PREFLIGHT_SYMBOL_FAIL | rejected={rejected}")
        return False, rejected

    return True, []


@router.post("/start")
async def strategy_start(request: StartRequest) -> dict[str, Any]:
    """Start the strategy engine for a given index."""
    try:
        idx = IndexType(request.index)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid index: {request.index}")

    config = StrategyConfig.load_from_disk(idx)
    if request.config:
        config = StrategyConfig.from_dict({**request.config, "index": request.index})

    ok, rejected = await _preflight_symbols(config)
    if not ok:
        msg = f"Invalid expiry/strike. Fyers rejected: {rejected}"
        logger.error(f"ENGINE_START_BLOCKED | {msg}")
        return {"status": "error", "message": msg}

    try:
        runner = await start_runner(config)
        logger.info(f"Strategy engine started for {request.index}")
        return {
            "status": "success",
            "data": {
                "engineRunning": True,
                "index": request.index,
                "message": f"Engine started for {request.index}",
            },
        }
    except RuntimeError as e:
        logger.error(f"Failed to start strategy: {e}")
        return {
            "status": "error",
            "message": str(e)
        }
    except Exception as e:
        logger.error(f"Unexpected error starting strategy: {e}")
        return {
            "status": "error",
            "message": "Internal server error"
        }


@router.post("/stop")
async def strategy_stop(request: StopRequest) -> dict[str, Any]:
    """Stop the strategy engine for a given index."""
    try:
        idx = IndexType(request.index)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid index: {request.index}")

    runner = get_runner(idx)
    if runner is None:
        return {
            "status": "success",
            "data": {"message": f"Engine not running for {request.index}"},
        }

    # Recommendation #2 (2026-07-16 RCA) — do NOT let an operator stop churn a LIVE
    # session. While LIVE is the selected mode AND unresolved LIVE exposure exists (open
    # broker position / pending order / reconciliation-required), refuse the stop:
    # stopping would leave the real position unmanaged AND the orchestrator would
    # auto-restart the engine on its next tick (ensure_engine_running), resetting runner
    # state around the open position — the exact stop→auto-restart churn that orphaned
    # trades and left a naked leg. Steer the operator to Emergency Stop (freezes new
    # entries, keeps exits transmittable) or an explicit, audited force. Uses the single
    # exposure authority (unresolved_live_exposure); no new logic.
    if request.force:
        logger.critical(
            "STRATEGY_STOP_FORCED | index=%s | operator override — LIVE-exposure stop "
            "guard bypassed; any open position is left unmanaged", request.index)
    else:
        try:
            from app.services.execution_orchestrator import get_selected_mode
            _live_selected = str(get_selected_mode()).upper() == "LIVE"
        except Exception:
            _live_selected = True  # fail-closed: unreadable mode → apply the guard
        if _live_selected:
            from app.services.live_preparation import unresolved_live_exposure
            exposure = await unresolved_live_exposure(idx.value)
            if exposure.get("blocked"):
                logger.warning(
                    "STRATEGY_STOP_REJECTED_LIVE_EXPOSURE | index=%s | reasons=%s | evidence=%s",
                    request.index, exposure.get("reasons"), exposure.get("evidence"))
                return {
                    "status": "rejected",
                    "message": (
                        "Cannot stop the engine while a LIVE position is open. Use "
                        "Emergency Stop to freeze new entries (open positions keep being "
                        "managed and exits still execute), or close the position first. "
                        "To override anyway, resend with force=true — this leaves the "
                        "open position unmanaged."),
                    "data": {
                        "engineRunning": True,
                        "index": request.index,
                        "reasons": exposure.get("reasons"),
                        "evidence": exposure.get("evidence"),
                    },
                }

    await stop_runner(idx, square_off=request.squareOff, shutdown_reason="CLEAN_STOP")
    logger.info(f"Strategy engine stopped for {request.index}")

    return {
        "status": "success",
        "data": {
            "engineRunning": False,
            "index": request.index,
            "squaredOff": request.squareOff,
            "message": f"Engine stopped for {request.index}",
        },
    }


@router.post("/square-off-all")
async def square_off_all_endpoint(request: SquareOffAllRequest) -> dict[str, Any]:
    """Flatten open positions on demand WITHOUT stopping the engine.

    This is the backend owner the dashboard's disabled "Square Off All" button was
    waiting for. It does not stop the engine, does not touch Emergency Stop, and
    does not set any MTM halt flag — it only closes positions. Delegates to the
    runner's existing scope square-off (see app/services/square_off_service).

    LIVE responses carry resultSemantics=EXIT_SUBMITTED: exit legs are sent to the
    broker and the close is booked from fills by the poller, so the API must not
    claim the position is already closed.
    """
    from app.services.square_off_service import SquareOffError, square_off_all

    try:
        idx = IndexType(request.index)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid index: {request.index}")

    runner = get_runner(idx)
    try:
        result = await square_off_all(runner, request.scope)
    except SquareOffError as e:
        raise HTTPException(status_code=400, detail=f"{e.code} — {e.message}")

    if result["isPartial"]:
        return {
            "status": "partial",
            "message": (
                f"Square off partially completed for {request.index}: "
                f"{result['strategyFailed']} strategy trade(s) failed, "
                f"{result['manualSkipped']} manual trade(s) skipped "
                "(typically no valid market price). Re-check open positions."
            ),
            "data": result,
        }

    return {
        "status": "success",
        "message": (
            f"Square off {'submitted to broker' if result['mode'] == 'LIVE' else 'completed'} "
            f"for {request.index} (scope {result['scope']})."
        ),
        "data": result,
    }


@router.get("/config")
async def get_config(index: str = "NIFTY") -> dict[str, Any]:
    """Get the current strategy configuration."""
    try:
        idx = IndexType(index)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid index: {index}")

    # Try loading from disk first
    config = StrategyConfig.load_from_disk(idx)
    resp: dict[str, Any] = {"status": "success", "data": config.to_dict()}
    # Project A1: existing configs that violate the independent-sides assumption LOAD
    # unchanged (never auto-corrected, engine keeps running) but are surfaced as a
    # NON-BLOCKING warning so the operator knows the next SAVE will be blocked.
    _ok, _code, _detail = config.validate_independent_sides()
    if not _ok:
        resp["warnings"] = [{"code": _code, **_detail}]
    return resp


@router.put("/config")
async def update_config(request: ConfigUpdateRequest) -> dict[str, Any]:
    """Update strategy configuration. Hot-reloads or restarts engine if running.

    Phase B1 — active-trade guard:
      * Block ANY save+restart while runner has active SIGNAL strategy trades.
      * Block index/expiry/strike changes while active manual/QTP trades exist.
      * When blocked, the config is NOT saved and the runner is NOT stopped.

    Phase B2 — pre-market hot reload:
      * If runner is running, B1 guards pass, market is NOT open, and the change is
        structural (strike prices / expiry — same index, same timeframe), call
        runner.hot_reload_config() instead of stop+start. Engine process stays alive,
        WS resubscribes to new symbols, backfill runs in background.
      * Index / timeframe changes still go through the full stop+start path.
      * When market is open, the original stop+start path is preserved unchanged.
    """
    index_str = request.config.get("index", "NIFTY")
    try:
        idx = IndexType(index_str)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid index: {index_str}")

    # ── Phase 1C: single execution-mode authority (audit P0-3) ──────────────
    # LIVE can never be enabled from Strategy Settings. The Broker Registry /
    # readiness flow is the single authority for LIVE enablement. Fail closed
    # on ANY non-PAPER executionMode (case-insensitive) BEFORE parsing — the
    # config is not constructed, not saved, and the runner is not touched.
    requested_mode = request.config.get("executionMode")
    if requested_mode is not None and str(requested_mode).strip().upper() != "PAPER":
        logger.warning(
            f"LIVE_MODE_BLOCKED_BY_BROKER_REGISTRY | index={index_str} | "
            f"requested={str(requested_mode)!r} | config NOT saved, runner NOT touched"
        )
        return {
            "status": "error",
            "code": "LIVE_MODE_BLOCKED_BY_BROKER_REGISTRY",
            "message": (
                "LIVE mode cannot be enabled from Strategy Settings. "
                "Use Broker Readiness/LIVE approval flow."
            ),
        }

    # ── Opening Trade Mode: enum validation (audit v2.1 / IMPL_PLAN Phase 1) ──
    # openingTradeMode applies ONLY to the ignore_logic opening entry. Invalid
    # values are rejected explicitly: config NOT saved, runner NOT touched.
    # (from_dict additionally normalizes unknown values to BOTH as defense-in-depth.)
    from app.strategy.config import OPENING_TRADE_MODES
    for _sec in ("short", "long"):
        _otm = (request.config.get(_sec) or {}).get("openingTradeMode")
        if _otm is not None and str(_otm).strip().upper() not in OPENING_TRADE_MODES:
            logger.warning(
                f"OPENING_TRADE_MODE_INVALID | index={index_str} | section={_sec} | "
                f"value={_otm!r} | config NOT saved, runner NOT touched"
            )
            return {
                "status": "error",
                "code": "OPENING_TRADE_MODE_INVALID",
                "message": (
                    f"Invalid openingTradeMode {_otm!r} in '{_sec}'. "
                    f"Allowed: {', '.join(OPENING_TRADE_MODES)}."
                ),
                "section": _sec,
                "value": _otm,
            }

    # ── LIVE-10E: merge-only persistence (configuration integrity) ──────────
    # Strategy Settings may modify ONLY Strategy-owned sections. Load the
    # existing saved config and overlay ONLY the owned keys from the payload, so
    # MTM, broker, execution mode, and risk configuration are preserved exactly.
    # Do NOT save yet.
    existing_cfg = StrategyConfig.load_from_disk(idx)
    owned_payload = {k: v for k, v in request.config.items() if k in _STRATEGY_OWNED_KEYS}
    # Narrow, per-field risk allowlist (see above). Validated here so a bad value can
    # never disable the kill switch: must be an int >= 1.
    _risk_in = request.config.get("risk")
    if isinstance(_risk_in, dict):
        _risk_owned = {}
        for _k in _RISK_FIELDS_EDITABLE_FROM_STRATEGY_SETTINGS:
            if _k in _risk_in:
                try:
                    _v = int(_risk_in[_k])
                except (TypeError, ValueError):
                    continue
                if _v >= 1:
                    _risk_owned[_k] = _v
        if _risk_owned:
            owned_payload["risk"] = _risk_owned
    merged_cfg = _deep_merge(existing_cfg.to_dict(), owned_payload)
    new_config = StrategyConfig.from_dict(merged_cfg)

    # ── Project A1: independent LONG/SHORT strike assumption ─────────────────
    # When BOTH sides are enabled they must have explicit, non-empty, DISJOINT
    # restricted scopes (PLAN §3.1 / A1). Reject-explicitly: config NOT saved, runner
    # NOT touched, nothing auto-corrected — the operator resolves it. Existing saved
    # overlapping configs keep running; only this SAVE is blocked.
    _ind_ok, _ind_code, _ind_detail = new_config.validate_independent_sides()
    if not _ind_ok:
        if _ind_code == "SIDE_STRIKE_OVERLAP":
            _shared = _ind_detail.get("sharedStrikes", [])
            _msg = (f"SHORT and LONG select the same strike(s): {', '.join(_shared)}. "
                    "Each side must select different strikes. Change one side and save again.")
        elif _ind_code == "RESTRICT_SCOPE_REQUIRED":
            _sides = _ind_detail.get("sides", [])
            _msg = (f"Restrict Scope must be enabled for {', '.join(_sides)} when both "
                    "SHORT and LONG are enabled (independent strategies require explicit strikes).")
        else:  # EMPTY_STRIKE_SELECTION
            _sides = _ind_detail.get("sides", [])
            _msg = f"{', '.join(_sides)} must select at least one strike."
        logger.warning(
            f"{_ind_code} | index={index_str} | detail={_ind_detail} | "
            f"config NOT saved, runner NOT touched"
        )
        return {"status": "error", "code": _ind_code, "message": _msg, **_ind_detail}

    runner = get_runner(idx)
    runner_running = bool(runner and runner.state.engine_running)

    if runner_running:
        # ── Active strategy SIGNAL trades (runtime state) ────────────────────
        def _is_signal_active(t: Any) -> bool:
            if not getattr(t, "is_active", False):
                return False
            origin = getattr(t, "origin_type", None)
            origin_val = origin.value if hasattr(origin, "value") else str(origin)
            return origin_val == "SIGNAL"
        active_signal = [t for t in runner.state.active_trades if _is_signal_active(t)]

        # ── Active manual/QTP trades (read-only — no DB mutation) ───────────
        active_manual_count = 0
        try:
            from db.manual_models import list_manual_trades as _list_manual
            _manual_active, _ = await _list_manual(idx.value)
            active_manual_count = len(_manual_active)
        except Exception as exc:
            logger.warning(f"CONFIG_GUARD_MANUAL_LOOKUP_FAILED | non-fatal | {exc}")

        # ── 1. Block ALL config changes when an active SIGNAL trade exists ──
        if active_signal:
            logger.warning(
                f"ACTIVE_TRADES_BLOCK_CONFIG_UPDATE | index={index_str} | "
                f"activeStrategy={len(active_signal)} | activeManual={active_manual_count} | "
                "save and restart skipped"
            )
            return {
                "status": "error",
                "code": "ACTIVE_TRADES_BLOCK_CONFIG_UPDATE",
                "message": (
                    "Cannot update strategy config while active strategy trades exist. "
                    "Close or Book active trades first."
                ),
                "details": {
                    "activeStrategyTrades": len(active_signal),
                    "activeManualTrades": active_manual_count,
                },
            }

        # ── Detect structural change vs the runner's current in-memory config ──
        # (Same definition used by B1 manual guard and B2 hot-reload eligibility.)
        current_config = runner.config
        cur_strikes = sorted([(sc.label, float(sc.price)) for sc in current_config.strikes if sc.enabled])
        cmp_new_strikes = sorted([(sc.label, float(sc.price)) for sc in new_config.strikes if sc.enabled])
        index_changed = (new_config.index != current_config.index)
        expiry_changed = (
            (new_config.expiry_yy, new_config.expiry_mm, new_config.expiry_dd) !=
            (current_config.expiry_yy, current_config.expiry_mm, current_config.expiry_dd)
        )
        strikes_changed = (cur_strikes != cmp_new_strikes)
        timeframe_changed = (new_config.timeframe_minutes != current_config.timeframe_minutes)
        structural_change = index_changed or expiry_changed or strikes_changed

        # ── 2. Block structural (index/expiry/strikes) changes when active manual/QTP exists ──
        if active_manual_count > 0 and structural_change:
            logger.warning(
                f"ACTIVE_MANUAL_BLOCKS_STRUCTURAL_CHANGE | index={index_str} | "
                f"activeManual={active_manual_count} | index/expiry/strikes changed"
            )
            return {
                "status": "error",
                "code": "ACTIVE_MANUAL_BLOCKS_STRUCTURAL_CHANGE",
                "message": (
                    "Cannot change index, expiry, or strikes while active manual/QTP trades exist. "
                    "Close manual/QTP trades first."
                ),
                "details": {
                    "activeStrategyTrades": 0,
                    "activeManualTrades": active_manual_count,
                },
            }

        # ── 3. Phase B2 — pre-market hot reload (no full engine restart) ────
        # Conditions: structural change + market NOT open + same index + same timeframe.
        # Index / timeframe changes still go through the full stop+start path below.
        # is_market_open() takes NO argument. Passing one raised TypeError, which the
        # old bare `except` swallowed into market_open_now=False — making this gate dead
        # code and routing EVERY mid-session config save into the pre-market hot-reload
        # path (2026-08-11 production, 09:33:55). Call it correctly and let a genuine
        # failure surface: a config save that cannot determine market state must not
        # silently pick the pre-market branch.
        market_open_now = is_market_open()
        if structural_change and not market_open_now and not index_changed and not timeframe_changed:
            # Save BEFORE hot reload so the persisted config matches the runtime config.
            new_config.save_to_disk()
            ok, rejected = await _preflight_symbols(new_config)
            if not ok:
                msg = f"Config saved but hot reload blocked: Fyers rejected symbols: {rejected}"
                logger.error(f"HOT_RELOAD_PREFLIGHT_BLOCKED | {msg}")
                return {"status": "error", "code": "HOT_RELOAD_PREFLIGHT_FAILED", "message": msg}

            hr = await runner.hot_reload_config(new_config, reason="CONFIG_UPDATE_PREMARKET")
            if hr.get("ok"):
                logger.info(
                    f"HOT_RELOAD_APPLIED | index={index_str} | subscribed={hr.get('subscribed_symbols')} | "
                    f"elapsed={hr.get('elapsed_sec')}s"
                )
                return {
                    "status": "success",
                    "message": "Strategy config hot-reloaded without engine restart",
                    "data": {
                        "hotReloadApplied": True,
                        "engineRestarted": False,
                        "marketDataResubscribed": True,
                        "strategyWarmupPending": bool(hr.get("strategy_warmup_pending", True)),
                        "subscribedSymbols": hr.get("subscribed_symbols", 0),
                        "elapsedSec": hr.get("elapsed_sec"),
                        "config": new_config.to_dict(),
                    },
                }
            # Hot reload failed — return structured error; do NOT silently fall back to stop/start.
            logger.error(
                f"HOT_RELOAD_FAILED | index={index_str} | code={hr.get('code')} | "
                f"message={hr.get('message')}"
            )
            return {
                "status": "error",
                "code": hr.get("code", "HOT_RELOAD_FAILED"),
                "message": hr.get("message", "Hot reload failed"),
                "details": {
                    "hotReloadApplied": False,
                    "engineRestarted": False,
                    **(hr.get("details") or {}),
                },
            }

        # ── 4. Fall through: existing save + stop+start path (preserves prior behavior) ──
        # Hit when market is open, or change is non-structural, or index/timeframe changed.
        new_config.save_to_disk()
        ok, rejected = await _preflight_symbols(new_config)
        if not ok:
            msg = f"Config saved but engine restart blocked: Fyers rejected symbols: {rejected}"
            logger.error(f"CONFIG_RESTART_BLOCKED | {msg}")
            return {"status": "error", "message": msg}

        await stop_runner(idx, square_off=False)
        await start_runner(new_config)
        logger.info(f"Strategy engine restarted with new config for {index_str}")
        return {
            "status": "success",
            "data": {
                "message": f"Config updated and engine restarted for {index_str}",
                "config": new_config.to_dict(),
                "hotReloadApplied": False,
                "engineRestarted": True,
            },
        }

    # Runner not running — preserve original behavior (save, no restart).
    new_config.save_to_disk()
    return {
        "status": "success",
        "data": {
            "message": f"Config updated for {index_str} (engine not running)",
            "config": new_config.to_dict(),
        },
    }


# ── LIVE request flow (LIVE-13: consolidated into the single orchestrator) ───────
# The former heavily-gated manual request-live flow (confirmation phrase + UI
# approval + fresh readiness) is REPLACED by automatic orchestration. This route is
# now a thin, backward-compatible shim that delegates to the single selected-mode
# authority (``execution_orchestrator``). There is exactly ONE selected-mode entry
# point of record — ``POST /api/v1/live/execution-mode`` — and this shim funnels into
# the same orchestrator so no parallel LIVE-enable path remains. It places NO order;
# the submit boundary still re-gates every signal.
class RequestLiveBody(BaseModel):
    index: str = "NIFTY"
    requestedMode: str
    confirmationText: str | None = None
    uiLiveApproved: bool = False
    clientEvidenceId: str | None = None


@router.post("/request-live")
async def request_live(body: RequestLiveBody) -> dict[str, Any]:
    """DEPRECATED shim → delegates to the execution orchestrator (single authority).
    Kept only so existing callers do not break. No confirmation phrase, no broker
    call. Use POST /api/v1/live/execution-mode going forward."""
    mode = (body.requestedMode or "").strip().upper()
    if mode not in ("PAPER", "LIVE"):
        return {"status": "error", "code": "BAD_REQUESTED_MODE",
                "message": "requestedMode must be PAPER or LIVE."}

    from app.services import execution_orchestrator as orch
    logger.warning("LIVE_REQUEST_VIA_SHIM | index=%s | mode=%s | evidenceId=%s",
                   body.index, mode, body.clientEvidenceId)
    # Same guarded entry as the primary route — the LIVE→PAPER invariant is enforced
    # here too (no parallel unguarded mode-change path).
    try:
        await orch.request_selected_mode(mode, index=body.index,
                                         reason="request-live shim", updated_by="OPERATOR")
    except orch.ModeSwitchRejected as exc:
        return {"status": "rejected", "code": exc.code, "message": str(exc),
                "reasons": exc.reasons, "evidence": exc.evidence, "data": orch.get_state()}
    try:
        await orch.evaluate(body.index)
    except Exception:
        pass
    return {"status": "success", "mode": mode, "data": orch.get_state(),
            "message": "Selected mode recorded; effective routing decided automatically."}


@router.get("/trades")
async def get_trades(
    index: str = "NIFTY",
    active: bool | None = None,
) -> dict[str, Any]:
    """Get trade history."""
    try:
        idx = IndexType(index)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid index: {index}")

    from app.services.pnl_view import get_trades_view
    return {"status": "success", "data": await get_trades_view(idx, active)}


@router.get("/pnl")
async def get_pnl(index: str = "NIFTY") -> dict[str, Any]:
    """Get P&L summary."""
    try:
        idx = IndexType(index)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid index: {index}")

    from app.services.pnl_view import get_pnl_view
    return {"status": "success", "data": get_pnl_view(idx)}

class TimeframeRequest(BaseModel):
    index: str = "NIFTY"
    timeframe: int = 5

@router.post("/config/timeframe")
async def update_timeframe(request: TimeframeRequest) -> dict[str, Any]:
    """Update timeframe for an index safely."""
    try:
        idx = IndexType(request.index)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid index: {request.index}")

    runner = get_runner(idx)
    if not runner:
        raise HTTPException(status_code=400, detail="Engine not running")

    # Safety lock: Reject if active trades exist on any strike
    for label, strike in runner.strikes.items():
        if not strike.is_flat:
            raise HTTPException(
                status_code=400, 
                detail="Cannot switch timeframe while positions are active. Please close open trades first."
            )

    # Re-initialize safely
    config = runner.config
    config.timeframe_minutes = request.timeframe
    
    # Restart the runner to trigger warmup correctly
    await stop_runner(idx, square_off=False)
    await start_runner(config)
    
    return {
        "status": "success",
        "message": f"Timeframe changed to {request.timeframe}m. Engine restarted."
    }

class BookTradeRequest(BaseModel):
    index: str = "NIFTY"


@router.post("/trades/{trade_id}/book")
async def book_strategy_trade(trade_id: str, request: BookTradeRequest) -> dict[str, Any]:
    """User-initiated PAPER square-off of an active SIGNAL strategy trade at current backend market price."""
    try:
        idx = IndexType(request.index)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid index: {request.index}")

    runner = get_runner(idx)
    if runner is None:
        raise HTTPException(status_code=404, detail="Engine not running — cannot book trade.")

    # Phase 4: route PAPER Book through the execution adapter. square_off() delegates
    # to runner.book_trade() unchanged and preserves the original dict in OrderResult.raw.
    # We return result.raw so the API response stays byte-identical to the prior path.
    adapter_result = await runner.paper_execution_adapter.square_off(trade_id)
    result = adapter_result.raw

    if not result:
        # Defensive: adapter not initialized (set_runner never called). Never happens
        # for a live runner — book_trade() always populates raw. Surface as 500.
        raise HTTPException(
            status_code=500,
            detail=adapter_result.message or "Book execution adapter not initialized",
        )

    if result["status"] == "error":
        code = result.get("code", "BOOK_ERROR")
        if code == "LIVE_BOOK_REQUIRES_BROKER_EXECUTION":
            raise HTTPException(status_code=422, detail=result["message"])
        if code == "TRADE_NOT_FOUND":
            raise HTTPException(status_code=404, detail=result["message"])
        raise HTTPException(status_code=400, detail=result["message"])

    return result


# ---------------------------------------------------------------------------
# PNL-B: per-row (trade-keyed) PAPER-only SL/TARGET risk controls endpoints.
# Hard reject for unknown / non-SIGNAL / non-ACTIVE (CLOSED) trade_id.
# Units = RUPEES (compared directly to trade.floating_pnl by the tick loop).
# No broker calls. No LIVE enablement.
# ---------------------------------------------------------------------------

class RowRiskControlsRequest(BaseModel):
    sl: float | None = None
    target: float | None = None


async def _load_trade_row(trade_id: str) -> dict | None:
    """Fetch a single trades row by trade_id (or None)."""
    from db.database import get_db_connection
    async with get_db_connection() as db:
        async with db.execute(
            "SELECT trade_id, origin_type, status FROM trades WHERE trade_id = ?",
            (trade_id,),
        ) as cursor:
            row = await cursor.fetchone()
    return dict(row) if row else None


async def _require_active_signal_trade(trade_id: str) -> dict:
    """Hard-reject guard: trade must exist, be origin_type SIGNAL and status ACTIVE.
    Raises HTTPException otherwise. Returns the trade row dict."""
    trade = await _load_trade_row(trade_id)
    if trade is None:
        raise HTTPException(status_code=404, detail=f"Trade not found: {trade_id}")
    if trade.get("origin_type") != "SIGNAL":
        raise HTTPException(
            status_code=400,
            detail="Row risk controls are only allowed on SIGNAL strategy trades.",
        )
    if trade.get("status") != "ACTIVE":
        raise HTTPException(
            status_code=400,
            detail="Row risk controls are only allowed on ACTIVE trades.",
        )
    return trade


def _validate_risk_value(value: float | None, *, field: str, positive_only: bool) -> float | None:
    """Reject NaN/Infinity/non-numeric. For target, reject <= 0. None passes through."""
    if value is None:
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail=f"{field} must be a number.")
    import math
    if not math.isfinite(v):
        raise HTTPException(status_code=400, detail=f"{field} must be finite.")
    if positive_only and v <= 0:
        raise HTTPException(status_code=400, detail=f"{field} must be greater than 0.")
    return v


@router.get("/trades/{trade_id}/risk-controls")
async def get_trade_risk_controls(trade_id: str) -> dict[str, Any]:
    """Return stored PAPER row SL/TARGET for an ACTIVE SIGNAL trade."""
    from db.models import get_row_risk_controls
    await _require_active_signal_trade(trade_id)
    controls = await get_row_risk_controls(trade_id)
    if controls is None:
        return {"tradeId": trade_id, "sl": None, "target": None, "updatedAt": None}
    return {
        "tradeId": trade_id,
        "sl": controls["sl"],
        "target": controls["target"],
        "updatedAt": controls["updated_at"],
    }


@router.put("/trades/{trade_id}/risk-controls")
async def put_trade_risk_controls(trade_id: str, request: RowRiskControlsRequest) -> dict[str, Any]:
    """Set/replace PAPER row SL/TARGET for an ACTIVE SIGNAL trade. Values in RUPEES."""
    from db.models import upsert_row_risk_controls
    await _require_active_signal_trade(trade_id)
    sl = _validate_risk_value(request.sl, field="sl", positive_only=False)
    target = _validate_risk_value(request.target, field="target", positive_only=True)
    result = await upsert_row_risk_controls(trade_id, sl, target)
    return {
        "tradeId": trade_id,
        "sl": result["sl"],
        "target": result["target"],
        "updatedAt": result["updated_at"],
    }


@router.delete("/trades/{trade_id}/risk-controls")
async def delete_trade_risk_controls(trade_id: str) -> dict[str, Any]:
    """Clear PAPER row SL/TARGET for an ACTIVE SIGNAL trade."""
    from db.models import delete_row_risk_controls
    await _require_active_signal_trade(trade_id)
    await delete_row_risk_controls(trade_id)
    return {"tradeId": trade_id, "sl": None, "target": None, "updatedAt": None}


@router.get("/history")
async def strategy_history(index: str = "NIFTY", strike_price: float = None) -> dict[str, Any]:
    """Get the trade history ledger."""
    from db.models import load_trade_history
    history = await load_trade_history(strike_price)
    return {
        "status": "success",
        "data": history
    }


@router.get("/runners")
async def list_runners() -> dict[str, Any]:
    """List all active strategy runners."""
    runners = get_all_runners()
    return {
        "status": "success",
        "data": {
            "runners": [
                {
                    "index": key,
                    "running": runner.state.engine_running,
                    "barIndex": runner.state.bar_index,
                    "regime": runner.state.regime.value,
                    "activeTrades": len(
                        [t for t in runner.state.active_trades if t.is_active]
                    ),
                }
                for key, runner in runners.items()
            ],
        },
    }


@router.get("/performance")
async def get_performance(index: str = "NIFTY") -> dict[str, Any]:
    """Get advanced performance analytics for a strategy."""
    try:
        idx = IndexType(index)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid index: {index}")

    runner = get_runner(idx)
    if runner is None:
        return {"status": "success", "data": {}}

    from app.strategy.stats_engine import calculate_strategy_metrics
    from db.models import load_trade_history
    
    # Load historical trades from DB for this index
    trades = await load_trade_history() # For simplicity, loading all for now
    
    # Filter by index
    trades = [t for t in trades if t["index_name"] == index]
    
    metrics = calculate_strategy_metrics(trades, runner.config.initial_capital)
    
    return {
        "status": "success",
        "data": metrics
    }

@router.get("/validation-summary")
async def get_validation_summary(index: str = "NIFTY") -> dict[str, Any]:
    """Get operational validation metrics for the dashboard."""
    from app.strategy.validation_engine import get_validation_metrics
    try:
        data = await get_validation_metrics(index)
        return {
            "status": "success",
            "data": data
        }
    except Exception as e:
        logger.exception(f"Error fetching validation metrics: {e}")
        return {
            "status": "error",
            "message": str(e)
        }


@router.get("/table-snapshot")
async def get_table_snapshot(index: str = "NIFTY"):
    """Thin controller (Phase 8): validation-free passthrough — assembly lives
    in services/snapshot_service.build_table_snapshot (single snapshot owner)."""
    return await build_table_snapshot(index)


@router.get("/parity-diff")
async def parity_diff(index: str = "NIFTY", bars: int = 10) -> dict[str, Any]:
    """
    Bar-by-bar parity diff engine.

    Returns the last N bars of engine state for each strike:
      timestamp | pine_expected | python_value | delta | source_ref

    For: regime, tMode, tType, vwap, vwma, supertrend, lSig, signals.
    Used to verify parity against Pine Script ground truth.
    """
    try:
        idx = IndexType(index)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid index: {index}")

    from app.strategy.parity_diff import get_parity_diff
    try:
        result = await get_parity_diff(idx, bars)
        return {"status": "success", "data": result}
    except Exception as e:
        logger.exception(f"Parity diff error: {e}")
        return {"status": "error", "message": str(e)}


@router.get("/candle-debug")
async def candle_debug(
    index: str = "NIFTY",
    label: str = "S3",
    bars: int = 20,
    from_ts: str | None = None,
    to_ts: str | None = None,
) -> dict[str, Any]:
    """
    Dump the raw candle buffer and indicator input windows for a single strike.

    Query params:
      from_ts  — IST timestamp lower bound, inclusive: "2026-05-15 14:00:00"
      to_ts    — IST timestamp upper bound, inclusive: "2026-05-15 15:00:00"
                 When both are provided, `bars` is ignored and the exact range is returned.

    Returns per candle:
      date, open, high, low, close (synthetic), ce_open, ce_close, pe_open, pe_close,
      is_live (True if this bar == current engine processing time — may be partial)

    Also returns:
      gap_flags, duplicate_flags, last_candle_is_live,
      roc_buffer, chop_buffer, rsi_state, dmi_state
    """
    from datetime import datetime

    try:
        idx = IndexType(index)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid index: {index}")

    runner = get_runner(idx)
    if runner is None:
        raise HTTPException(status_code=404, detail="Engine not running")

    from app.strategy.types import StrikeLabel
    try:
        lbl = StrikeLabel(label)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid label: {label}. Valid: S1-S5")

    buf = runner._strike_buffers.get(lbl, [])
    strike = runner.strikes.get(lbl)
    current_iso = runner.state.current_time.isoformat() if runner.state.current_time else None

    # --- timestamp-range filter (exact boundaries) ---
    if from_ts or to_ts:
        from zoneinfo import ZoneInfo
        IST = ZoneInfo("Asia/Kolkata")
        try:
            dt_from = datetime.fromisoformat(from_ts).replace(tzinfo=IST) if from_ts else None
            dt_to   = datetime.fromisoformat(to_ts).replace(tzinfo=IST)   if to_ts   else None
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid timestamp: {exc}")

        def _in_range(c: dict) -> bool:
            raw = c.get("date", "")
            try:
                dt = datetime.fromisoformat(raw)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=IST)
            except Exception:
                return False
            if dt_from and dt < dt_from:
                return False
            if dt_to   and dt > dt_to:
                return False
            return True

        tail = [c for c in buf if _in_range(c)]
    else:
        tail = buf[-bars:] if len(buf) >= bars else buf[:]

    # --- per-candle output — synthetic + CE + PE + closedness ---
    candles_out = [
        {
            "date":     c.get("date"),
            # synthetic straddle
            "open":     _r(c.get("open")),
            "high":     _r(c.get("high")),
            "low":      _r(c.get("low")),
            "close":    _r(c.get("close")),
            # CE leg
            "ce_open":  _r(c.get("ce_open")),
            "ce_close": _r(c.get("ce_close")),
            # PE leg
            "pe_open":  _r(c.get("pe_open")),
            "pe_close": _r(c.get("pe_close")),
            # closedness: True = this bar is the current engine tick (may be partial/live)
            "is_live":  (c.get("date") == current_iso),
        }
        for c in tail
    ]

    # --- gap / duplicate detection across the FULL buffer ---
    tf_sec = runner.config.timeframe_minutes * 60
    gap_flags: list[dict] = []
    seen_dates: dict[str, int] = {}
    duplicate_flags: list[str] = []

    for i, c in enumerate(buf):
        d = c.get("date", "")
        seen_dates[d] = seen_dates.get(d, 0) + 1
        if i > 0:
            prev_d = buf[i - 1].get("date", "")
            try:
                dt_curr = datetime.fromisoformat(d)
                dt_prev = datetime.fromisoformat(prev_d)
                gap_s = (dt_curr - dt_prev).total_seconds()
                if abs(gap_s - tf_sec) > 30:
                    gap_flags.append({
                        "bar_index": i,
                        "prev_date": prev_d,
                        "curr_date": d,
                        "gap_seconds": gap_s,
                        "expected_seconds": tf_sec,
                    })
            except Exception:
                pass

    duplicate_flags = [d for d, cnt in seen_dates.items() if cnt > 1]

    # --- last candle vs current_time ---
    last_candle_is_live: bool | None = None
    if buf and current_iso:
        last_candle_is_live = (buf[-1].get("date") == current_iso)

    # --- indicator windows ---
    roc_buffer: list[float | None] = []
    chop_buffer: list[dict] = []
    rsi_state: dict = {}
    dmi_state: dict = {}

    if strike and strike.indicators:
        rs = strike.indicators.recursive_state
        roc_buffer = [_r(v) for v in rs.roc_buffer]
        chop_buffer = [
            {"high": _r(h), "low": _r(l), "tr": _r(tr)}
            for h, l, tr in rs.chop_buffer
        ]
        rsi_state = {
            "avg_gain":   _r(rs.rsi_avg_gain),
            "avg_loss":   _r(rs.rsi_avg_loss),
            "current_rsi": _r(strike.indicators.rsi),
        }
        dmi_state = {
            "adx_tr_rma":    _r(rs.adx_tr_rma),
            "adx_plus_rma":  _r(rs.adx_plus_rma),
            "adx_minus_rma": _r(rs.adx_minus_rma),
            "plus_di":       _r(strike.indicators.plus_di),
            "minus_di":      _r(strike.indicators.minus_di),
            "adx":           _r(strike.indicators.adx),
        }

    return {
        "status": "success",
        "data": {
            "index":               index,
            "label":               label,
            "total_buffer_bars":   len(buf),
            "bars_returned":       len(candles_out),
            "tf_minutes":          runner.config.timeframe_minutes,
            "current_time":        runner.state.current_time.isoformat() if runner.state.current_time else None,
            "last_candle_is_live": last_candle_is_live,
            "gap_count":           len(gap_flags),
            "duplicate_count":     len(duplicate_flags),
            "candles":             candles_out,
            "gap_flags":           gap_flags,
            "duplicate_flags":     duplicate_flags,
            "roc_buffer":          roc_buffer,
            "chop_buffer":         chop_buffer,
            "rsi_state":           rsi_state,
            "dmi_state":           dmi_state,
        },
    }


@router.get("/chart-data")
async def chart_data(
    index: str = "NIFTY",
    label: str = "S3",
    bars: int = 125,
) -> dict[str, Any]:
    """
    Per-bar straddle candle + indicator series for chart rendering.

    Read-only — does not mutate live strategy state, write DB, or alter runner buffers.
    Returns the last `bars` candles with a per-candle indicator snapshot computed by
    replaying the full buffer through the same incremental engine used by the live runner.
    """
    try:
        idx = IndexType(index)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid index: {index}")

    runner = get_runner(idx)
    if runner is None:
        raise HTTPException(status_code=404, detail="Engine not running")

    from app.strategy.types import StrikeLabel
    try:
        lbl = StrikeLabel(label)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid label: {label}. Valid: S1-S5")

    buf = runner._strike_buffers.get(lbl, [])
    visuals = _visuals_from_config(runner.config)
    strike_cfg = next((s for s in runner.config.strikes if s.label == lbl.value), None)
    strike_price = strike_cfg.price if strike_cfg and strike_cfg.price > 0 else None

    if not buf:
        return {
            "status": "success",
            "data": {
                "index": index,
                "label": label,
                "strikePrice": strike_price,
                "timeframeMins": runner.config.timeframe_minutes,
                "totalBars": 0,
                "candles": [],
                "indicators": [],
                "labels": [],
                "tradeMarkers": [],
                "visuals": visuals,
            },
        }

    from app.strategy.incremental_engine import replay_indicator_series
    ema_length = runner.config.visuals.ema_period
    vwma_length = runner.config.visuals.vwma_length
    all_snaps = replay_indicator_series(buf, ema_length=ema_length, vwma_length=vwma_length)

    tail_start_idx = max(0, len(all_snaps) - bars)
    tail_candles = buf[-bars:] if len(buf) > bars else buf[:]
    tail_snaps = all_snaps[-bars:] if len(all_snaps) > bars else all_snaps[:]

    labels_out = _build_chart_labels(
        all_snaps=all_snaps,
        all_candles=buf,
        tail_start_idx=tail_start_idx,
        show_momentum=runner.config.visuals.show_momentum_labels,
        show_directional=runner.config.visuals.show_directional_labels,
    )

    candles_out = [
        {
            "timestamp": c.get("date"),
            "open":   _r(c.get("open")),
            "high":   _r(c.get("high")),
            "low":    _r(c.get("low")),
            "close":  _r(c.get("close")),
            "volume": c.get("volume", c.get("total_volume", 0)),
        }
        for c in tail_candles
    ]

    indicators_out = [
        {
            "timestamp":     tail_candles[i].get("date"),
            "ema":           _r(s.ema),
            "vwap":          _r(s.vwap),
            "vwma":          _r(s.vwma),
            "supertrend":    _r(s.supertrend),
            "supertrendDir": s.supertrend_direction,
            "rsi":           _r(s.rsi),
            "roc":           _r(s.roc),
            "plusDI":        _r(s.plus_di),
            "minusDI":       _r(s.minus_di),
            "adx":           _r(s.adx),
            "chop":          _r(s.chop),
        }
        for i, s in enumerate(tail_snaps)
    ]

    # --- EXECUTED TRADE MARKERS ---
    # Query same-day strategy (origin_type=SIGNAL) trades for this index + label.
    # QTP/MANUAL trades are excluded by the origin_type filter.
    # Only closed exits get an exit marker; active trades get entry marker only.
    trade_date = runner.state.daily.date or datetime.now(_IST).strftime("%Y-%m-%d")
    tf_min = runner.config.timeframe_minutes
    lot_size: int = getattr(runner._index_config, "lot_size", 1)
    trade_markers_out: list[dict] = []
    try:
        import json as _json
        from db.database import get_db_connection
        async with get_db_connection() as _db:
            async with _db.execute(
                "SELECT trade_id, direction, entry_time, entry_price, "
                "exit_time, exit_price, exit_reason, "
                "lots, lot_size, realized_pnl, signal_type, prev_regime, "
                "execution_score, source, strike_price, status, "
                "entry_snapshot_json, exit_snapshot_json "
                "FROM trades "
                "WHERE index_name = ? AND strike_label = ? AND origin_type = ? AND date = ? "
                "ORDER BY entry_time ASC",
                (index, label, "SIGNAL", trade_date),
            ) as _cur:
                _db_trades = [dict(r) for r in await _cur.fetchall()]

        def _parse_snap(raw: str | None) -> dict | None:
            if not raw:
                return None
            try:
                return _json.loads(raw)
            except Exception:
                return None

        for t in _db_trades:
            direction = t["direction"]
            _entry_snap = _parse_snap(t.get("entry_snapshot_json"))
            _exit_snap  = _parse_snap(t.get("exit_snapshot_json"))

            if t["entry_time"] and t["entry_price"] is not None:
                if _entry_snap:
                    _cond_summary = (
                        f"{direction} entry — signal={_entry_snap.get('signalType','?')} "
                        f"trig={_entry_snap.get('trig','?')} "
                        f"regime={_entry_snap.get('prevRegime','?')} "
                        f"tMode={_entry_snap.get('tMode','?')} "
                        f"tType={_entry_snap.get('tType','?')}."
                    )
                    _conditions = [
                        {"name": "In trading session",  "passed": _entry_snap.get("gates", {}).get("inSession", True),    "source": "execution_guard"},
                        {"name": f"Signal ({_entry_snap.get('trig','?')})", "passed": _entry_snap.get("gates", {}).get("signalSell", False) or _entry_snap.get("gates", {}).get("signalBuy", False), "source": "signal_engine"},
                    ]
                else:
                    _parts: list[str] = []
                    if t.get("signal_type") and t["signal_type"] not in (None, "NONE"):
                        _parts.append(f"signal_type={t['signal_type']}")
                    if t.get("prev_regime"):
                        _parts.append(f"prev_regime={t['prev_regime']}")
                    _cond_summary = (". ".join(_parts) + ". " if _parts else "") + "Full condition snapshot not stored for this trade."
                    _conditions = []

                trade_markers_out.append({
                    "time":      _snap_to_candle_iso(t["entry_time"], tf_min),
                    "type":      "SHORT_ENTRY" if direction == "SHORT" else "LONG_ENTRY",
                    "text":      "Sell" if direction == "SHORT" else "Buy",
                    "price":     t["entry_price"],
                    "direction": direction,
                    "reason":    None,
                    "tradeId":   t["trade_id"],
                    "details": {
                        "event":            "ENTRY",
                        "side":             direction,
                        "label":            label,
                        "strike":           t.get("strike_price"),
                        "entryTime":        t["entry_time"],
                        "entryPrice":       t["entry_price"],
                        "signalType":       t.get("signal_type"),
                        "prevRegime":       t.get("prev_regime"),
                        "lots":             t.get("lots"),
                        "lotSize":          t.get("lot_size") or lot_size,
                        "source":           t.get("source"),
                        "executionScore":   t.get("execution_score"),
                        "conditionSummary": _cond_summary,
                        "conditions":       _conditions,
                        "snapshot":         _entry_snap,
                    },
                })

            if t["exit_time"] and t["exit_price"] is not None:
                _ep = t["entry_price"] or 0.0
                _xp = t["exit_price"]
                _pts = round(_ep - _xp, 2) if direction == "SHORT" else round(_xp - _ep, 2)
                _er = t.get("exit_reason") or "unknown"

                if _exit_snap:
                    _exit_cond_summary = (
                        f"{direction} exit — reason={_exit_snap.get('exitReason', _er)} "
                        f"points={_exit_snap.get('points', _pts):+.2f}."
                    )
                    _exit_conditions = [
                        {"name": f"Exit reason: {_exit_snap.get('exitReason', _er)}", "passed": True, "source": "exit_engine"},
                    ]
                else:
                    _exit_cond_summary = f"Exited by backend exit_reason={_er}. Full condition snapshot not stored for this trade."
                    _exit_conditions = []

                trade_markers_out.append({
                    "time":      _snap_to_candle_iso(t["exit_time"], tf_min),
                    "type":      "SHORT_EXIT" if direction == "SHORT" else "LONG_EXIT",
                    "text":      "Exit",
                    "price":     _xp,
                    "direction": direction,
                    "reason":    _er,
                    "tradeId":   t["trade_id"],
                    "details": {
                        "event":            "EXIT",
                        "side":             direction,
                        "label":            label,
                        "strike":           t.get("strike_price"),
                        "exitTime":         t["exit_time"],
                        "exitPrice":        _xp,
                        "exitReason":       _er,
                        "realizedPnl":      t.get("realized_pnl"),
                        "points":           _pts,
                        "conditionSummary": _exit_cond_summary,
                        "conditions":       _exit_conditions,
                        "snapshot":         _exit_snap,
                    },
                })

    except Exception as _e:
        logger.warning(f"trade_markers query failed (non-fatal): {_e}")

    return {
        "status": "success",
        "data": {
            "index": index,
            "label": label,
            "strikePrice": strike_price,
            "timeframeMins": runner.config.timeframe_minutes,
            "totalBars": len(tail_candles),
            "candles": candles_out,
            "indicators": indicators_out,
            "labels": labels_out,
            "tradeMarkers": trade_markers_out,
            "visuals": visuals,
        },
    }


_IST = pytz.timezone("Asia/Kolkata")










# ── LIVE-11A — Zerodha Strategy Order Dry-Run Certification ──────────────────
class _CertRequest(BaseModel):
    label: str | None = None        # None = use config scope; set = single-label override
    strategyAction: str = "ENTRY"   # ENTRY | EXIT  (used only when allScenarios=False)
    strategySide: str = "SHORT"     # SHORT | LONG  (used only when allScenarios=False)
    allScenarios: bool = False      # True → cert ALL scope-enabled (label, action, side)
                                    #         combinations from trade settings config


@router.get("/zerodha-cert-scope")
async def zerodha_cert_scope() -> dict[str, Any]:
    """LIVE-11A — Return which strike labels will be certified for SHORT and LONG,
    derived directly from the live runner's trade-settings scope config.

    Read-only. No cert runs. Useful to confirm what the trade settings page has
    enabled before running the full cert.
    """
    runner = get_runner("NIFTY")
    if runner is None:
        raise HTTPException(
            status_code=404,
            detail={"error": "RUNNER_NOT_FOUND", "sendOrder": False},
        )
    from app.adapters.zerodha_strategy_cert import _resolve_scope_labels
    scope = _resolve_scope_labels(runner)
    return {
        "configScope": scope,
        "description": (
            "SHORT labels come from config.short.scope; "
            "LONG labels come from config.long.scope — same values as trade settings page."
        ),
    }


@router.post("/zerodha-cert-dry-run")
async def zerodha_strategy_cert_dry_run(req: _CertRequest) -> dict[str, Any]:
    """LIVE-11A — Strategy order dry-run certification (read-only, NO-SEND).

    Drives the EXACT production execution path:
        ExecutionService._build_live_legs()
          → _canonical() → resolve_zerodha_instrument() → BrokerInstrumentRef
          → Kite-identical order payload builder
          → STOP (no broker order transmitted)

    allScenarios=false (default):
        Certifies the single (label, strategyAction, strategySide) you specify.

    allScenarios=true:
        Reads runner.config.short.scope and runner.config.long.scope — exactly
        the same fields as the trade settings page — and certs every enabled
        (label, action, side) combination automatically. label is ignored.

    sendOrder is always False. LIVE stays blocked. PAPER is untouched.
    """
    runner = get_runner("NIFTY")
    if runner is None:
        raise HTTPException(
            status_code=404,
            detail={
                "error": "RUNNER_NOT_FOUND",
                "message": "No NIFTY runner is loaded — start the engine first.",
                "sendOrder": False,
            },
        )

    from app.adapters.zerodha_strategy_cert import (
        run_strategy_cert_dry_run,
        run_all_scenario_cert,
    )

    if req.allScenarios:
        # Config-driven: reads scope from runner config, not from request body.
        # label=None means "use all scope-enabled labels"; label=X restricts to X.
        report = await run_all_scenario_cert(runner=runner, label=req.label)
    else:
        # Single-scenario cert: label defaults to S3 if not provided.
        label = req.label or "S3"
        report = await run_strategy_cert_dry_run(
            label=label,
            strategy_action=req.strategyAction,
            strategy_side=req.strategySide,
            runner=runner,
        )

    # Hard guard: if cert harness ever returns sendOrder=True, abort with 500.
    if report.get("sendOrder") is True:
        logger.critical("LIVE_11A_CERT_INVARIANT_VIOLATION sendOrder=True — cert harness bug")
        raise HTTPException(
            status_code=500,
            detail={"error": "CERT_INVARIANT_VIOLATION", "sendOrder": True},
        )

    return report

