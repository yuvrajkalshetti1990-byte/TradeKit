"""
LIVE-5E — StrategyRunner shadow harness for Zerodha dry-run payloads (NO-SEND).

When explicitly enabled (env ENABLE_ZERODHA_SHADOW_DRY_RUN=true, default false),
this observes strategy ENTRY/EXIT intents and produces equivalent Zerodha dry-run
payloads via the LIVE-5C builder — one per option leg (CE + PE) — storing dry-run
live_orders/live_order_events.

HARD GUARANTEES:
  - DISABLED BY DEFAULT. When disabled: zero work, zero rows, no per-tick logs.
  - NEVER sends an order; never marks SUBMITTED/FILLED; never writes broker_fills.
  - NEVER raises into the StrategyRunner execution path (all paths return a result).
  - NEVER changes a strategy decision or blocks/affects PAPER trade creation/closure.
  - No Zerodha SDK / order / order-book / trade-book / position call.

This module is import-light: heavy imports (the dry-run builder) are lazy and only
happen when shadow mode is enabled.
"""

from __future__ import annotations

import logging
import os
from datetime import date
from typing import Any
from uuid import uuid4
from app.strategy.config import resolve_lots

logger = logging.getLogger(__name__)

_ENV_FLAG = "ENABLE_ZERODHA_SHADOW_DRY_RUN"

# Shadow currently only mirrors NIFTY (matches the dry-run builder's scope).
_SHADOW_SUPPORTED_INDICES = {"NIFTY"}
# Both straddle legs are option-SELL on a SHORT entry, etc. Side is per (action,side),
# identical for both legs; the builder resolves CE vs PE symbols separately.
_LEGS = ("CE", "PE")
_EXPECTED_TXN = {
    ("ENTRY", "SHORT"): "SELL", ("ENTRY", "LONG"): "BUY",
    ("EXIT", "SHORT"): "BUY", ("EXIT", "LONG"): "SELL",
}


def is_shadow_enabled() -> bool:
    """Read the disabled-by-default feature flag. Cheap; safe to call per intent."""
    return os.getenv(_ENV_FLAG, "false").strip().lower() in ("1", "true", "yes", "on")


def _skipped(reason: str) -> dict[str, Any]:
    return {"status": "SKIPPED", "reason": reason, "dryRunOrderId": None, "sendOrder": False}


def _expiry_iso(config: Any) -> str | None:
    try:
        yy = int(config.expiry_yy)
        full_year = yy if yy >= 2000 else 2000 + yy
        return date(full_year, int(config.expiry_mm), int(config.expiry_dd)).isoformat()
    except Exception:
        return None


async def maybe_shadow_zerodha_strategy_order(intent: dict[str, Any]) -> list[dict[str, Any]]:
    """Core entry point. Produces a dry-run per leg for one strategy intent.

    Returns a list of result dicts ({status, reason, dryRunOrderId, sendOrder}).
    Never raises. Disabled-by-default short-circuits before any work or import.
    """
    if not is_shadow_enabled():
        return [_skipped("SKIPPED_DISABLED")]

    action = (intent.get("strategyAction") or "").upper()
    side = (intent.get("strategySide") or "").upper()
    index = (intent.get("index") or "").upper()
    expiry = intent.get("expiry")
    strike = intent.get("strike")
    lots = intent.get("lots")

    # Incomplete/unsupported intent → skip silently (never block PAPER).
    if (action, side) not in _EXPECTED_TXN:
        return [_skipped("SKIPPED_INCOMPLETE_INTENT")]
    if index not in _SHADOW_SUPPORTED_INDICES:
        return [_skipped("SKIPPED_UNSUPPORTED_INDEX")]
    if not expiry or not strike or not lots:
        return [_skipped("SKIPPED_INCOMPLETE_INTENT")]

    txn = _EXPECTED_TXN[(action, side)]
    correlation = intent.get("correlationId") or ("SHADOW-" + uuid4().hex[:12])
    results: list[dict[str, Any]] = []

    for leg in _LEGS:
        leg_intent = {
            "index": index,
            "label": intent.get("label"),
            "strike": strike,
            "expiry": expiry,
            "optionType": leg,
            "strategyAction": action,
            "strategySide": side,
            "transactionType": txn,
            "lots": lots,
            "orderType": intent.get("orderType", "MARKET"),
            "productType": intent.get("productType", "MIS"),
            "validity": intent.get("validity", "DAY"),
            "strategyTradeId": intent.get("strategyTradeId"),
            "correlationId": f"{correlation}-{leg}",
            # shadow metadata (stored in raw_request_json by the builder)
            "sourcePath": "STRATEGY_RUNNER_SHADOW",
            "shadowMode": True,
        }
        try:
            from app.adapters.zerodha_dry_run import build_strategy_intent_dry_run

            res = await build_strategy_intent_dry_run(leg_intent)
            if res.get("status") == "success":
                d = res["data"]
                logger.info(
                    "ZERODHA_SHADOW_DRY_RUN_BUILT | trade_id=%s | label=%s | leg=%s | "
                    "side=%s | live_order_id=%s",
                    intent.get("strategyTradeId"), intent.get("label"), leg,
                    d["orderPayload"]["transaction_type"], d["liveOrderId"],
                )
                results.append({"status": "SUCCESS", "reason": None,
                                "dryRunOrderId": d["liveOrderId"], "sendOrder": False,
                                "leg": leg})
            else:
                logger.warning(
                    "ZERODHA_SHADOW_DRY_RUN_FAILED | reason=%s | label=%s | leg=%s",
                    res.get("errorCode"), intent.get("label"), leg,
                )
                results.append({"status": "FAILED", "reason": res.get("errorCode"),
                                "dryRunOrderId": None, "sendOrder": False, "leg": leg})
        except Exception as exc:  # absolute isolation from the strategy path
            logger.warning(
                "ZERODHA_SHADOW_DRY_RUN_FAILED | reason=%s | label=%s | leg=%s",
                exc, intent.get("label"), leg,
            )
            results.append({"status": "FAILED", "reason": str(exc),
                            "dryRunOrderId": None, "sendOrder": False, "leg": leg})

    return results


# ── Convenience wrappers called from StrategyRunner (both fully guarded) ─────
async def shadow_strategy_entry(runner: Any, label: Any, strike: Any,
                                is_long: bool, current_time: Any) -> list[dict[str, Any]]:
    """Build shadow dry-runs for a just-created PAPER strategy ENTRY. Never raises."""
    if not is_shadow_enabled():
        return [_skipped("SKIPPED_DISABLED")]
    try:
        intent = {
            "index": runner.config.index.value,
            "label": getattr(label, "value", label),
            "strike": getattr(strike, "strike_price", None),
            "expiry": _expiry_iso(runner.config),
            "strategyAction": "ENTRY",
            "strategySide": "LONG" if is_long else "SHORT",
            "lots": resolve_lots(runner.config, label, is_long),
            "orderType": "MARKET", "productType": "MIS", "validity": "DAY",
            "strategyTradeId": getattr(strike, "current_trade_id", None),
        }
        return await maybe_shadow_zerodha_strategy_order(intent)
    except Exception as exc:  # never bubble into entry execution
        logger.warning("ZERODHA_SHADOW_DRY_RUN_FAILED | reason=%s | entry", exc)
        return [{"status": "FAILED", "reason": str(exc), "dryRunOrderId": None, "sendOrder": False}]


async def shadow_strategy_exit(runner: Any, label: Any, strike: Any, is_long: bool,
                               trade_id: str | None, current_time: Any) -> list[dict[str, Any]]:
    """Build shadow dry-runs for a just-closed PAPER strategy EXIT. Never raises."""
    if not is_shadow_enabled():
        return [_skipped("SKIPPED_DISABLED")]
    try:
        intent = {
            "index": runner.config.index.value,
            "label": getattr(label, "value", label),
            "strike": getattr(strike, "strike_price", None),
            "expiry": _expiry_iso(runner.config),
            "strategyAction": "EXIT",
            "strategySide": "LONG" if is_long else "SHORT",
            "lots": resolve_lots(runner.config, label, is_long),
            "orderType": "MARKET", "productType": "MIS", "validity": "DAY",
            "strategyTradeId": trade_id,
        }
        return await maybe_shadow_zerodha_strategy_order(intent)
    except Exception as exc:  # never bubble into exit execution
        logger.warning("ZERODHA_SHADOW_DRY_RUN_FAILED | reason=%s | exit", exc)
        return [{"status": "FAILED", "reason": str(exc), "dryRunOrderId": None, "sendOrder": False}]
