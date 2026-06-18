"""ExecutionService — the single mode-dispatch boundary between StrategyRunner's
post-signal execution and the actual order path.

    StrategyRunner signal decision
      → ExecutionService.execute_entry / execute_exit
        → PAPER: PaperExecutionAdapter   (UNCHANGED — byte-identical delegation)
        → LIVE : readiness gate → live_execution_service (guarded, DORMANT)

PAPER is the default and is delegated straight through to the existing adapter —
no behavior change. LIVE is fail-closed: it requires the readiness gate to pass
AND every guard in live_execution_service (kill switch, capability, rate-limit,
submit-gate, duplicate, shape, correlation) — all OFF/blocking today, so LIVE
never reaches the broker. StrategyRunner imports THIS service, never a broker
adapter directly.
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


class ExecutionService:
    def __init__(self, runner: Any, *, live_send_adapter: Any = None) -> None:
        self._runner = runner
        # Optional test hook so a mocked all-green LIVE path can reach a fake send
        # without a real adapter. None in production.
        self._live_send_adapter = live_send_adapter

    @property
    def _mode(self) -> str:
        return getattr(getattr(self._runner, "config", None), "execution_mode", "PAPER") or "PAPER"

    def _is_live(self) -> bool:
        return str(self._mode).upper() == "LIVE"

    # ── Entry ────────────────────────────────────────────────────────────────
    async def execute_entry(self, **kwargs: Any) -> Any:
        """PAPER → delegate to PaperExecutionAdapter (identical). LIVE → guarded
        live path behind the readiness gate (dormant)."""
        if not self._is_live():
            return await self._runner.paper_execution_adapter.open_strategy_trade(**kwargs)
        return await self._live_entry(**kwargs)

    # ── Exit ─────────────────────────────────────────────────────────────────
    async def execute_exit(self, **kwargs: Any) -> Any:
        """PAPER → delegate to PaperExecutionAdapter (identical). LIVE → guarded
        live exit behind the readiness gate (dormant)."""
        if not self._is_live():
            return await self._runner.paper_execution_adapter.close_strategy_trade(**kwargs)
        return await self._live_exit(**kwargs)

    # ── LIVE (dormant / fail-closed) ─────────────────────────────────────────
    async def _readiness_ok(self) -> tuple[bool, list[str]]:
        from app.services.live_readiness import evaluate_live_readiness
        verdict = await evaluate_live_readiness()
        return bool(verdict.get("strategyRunnerLiveAllowed")), list(verdict.get("blockers", []))

    def _result(self, accepted: bool, code: str, message: str, raw: dict | None = None) -> Any:
        # Same OrderResult type the PaperExecutionAdapter returns (models, not
        # contracts) so the runner's adapter_result handling is identical.
        from app.adapters.models import OrderResult
        return OrderResult(accepted=accepted, error_code=None if accepted else code,
                           message=message, raw=raw or {})

    def _build_live_order(self, **kwargs: Any) -> dict[str, Any]:
        label = kwargs.get("label")
        strike = self._runner.strikes.get(label) if hasattr(self._runner, "strikes") else None
        direction = kwargs.get("direction")
        # Options straddle legs are BOUGHT/SOLD per strategy; default to BUY entry.
        side = "BUY"
        qty = int(getattr(getattr(self._runner, "config", None), "lot_size", 0) or 0) or 65
        symbol = getattr(strike, "ce_symbol", None) or getattr(strike, "broker_symbol", None) or str(label)
        price = kwargs.get("effective_price")
        return {"broker_symbol": symbol, "side": side, "qty": qty,
                "product": "MIS", "order_type": "LIMIT", "limit_price": price,
                "direction": getattr(direction, "value", direction)}

    async def _live_entry(self, **kwargs: Any) -> Any:
        ok, blockers = await self._readiness_ok()
        if not ok:
            logger.warning("SR_LIVE_ENTRY_BLOCKED | readiness NO-GO | blockers=%s", blockers)
            return self._result(False, "LIVE_NOT_READY", "StrategyRunner LIVE not ready: "
                                + ",".join(blockers), {"blockers": blockers})
        from app.services.live_execution_service import submit_live_order
        order = self._build_live_order(**kwargs)
        correlation_id = f"SR-{kwargs.get('label')}-{kwargs.get('current_time')}"
        res = await submit_live_order(order=order, correlation_id=correlation_id,
                                      send_adapter=self._live_send_adapter)
        # LIVE is broker-confirmed: a submit is NOT a fill. Accepted here means the
        # order was sent; fill state comes later from broker_fills (live_fill_pnl).
        if not res.get("sent"):
            return self._result(False, "LIVE_SEND_BLOCKED", res.get("reason", ""), res)
        return self._result(True, "", "LIVE order sent (broker-confirmed lifecycle)", res)

    async def _live_exit(self, **kwargs: Any) -> Any:
        """Close a FILLED/open position with an OPPOSITE broker order (BUY entry
        exits with SELL and vice-versa) — NOT a cancel. Routed through the same
        guarded submit path (readiness/kill/capability/rate-limit/duplicate/shape/
        correlation). The position is NOT marked exited until a broker fill is
        confirmed (via reconciliation); no auto-square-off. A pending-unfilled
        cancel is a separate path (live_execution_service.cancel_live_order)."""
        ok, blockers = await self._readiness_ok()
        if not ok:
            logger.warning("SR_LIVE_EXIT_BLOCKED | readiness NO-GO | blockers=%s", blockers)
            return self._result(False, "LIVE_NOT_READY", "StrategyRunner LIVE not ready: "
                                + ",".join(blockers), {"blockers": blockers})
        label = kwargs.get("label")
        strike = self._runner.strikes.get(label) if hasattr(self._runner, "strikes") else None
        # Opposite of the recorded entry direction. Long entry (BUY) → exit SELL;
        # short entry (SELL) → exit BUY.
        entry_is_long = bool(getattr(strike, "is_long", False))
        exit_side = "SELL" if entry_is_long else "BUY"
        qty = int(getattr(getattr(self._runner, "config", None), "lot_size", 0) or 0) or 65
        symbol = getattr(strike, "ce_symbol", None) or getattr(strike, "broker_symbol", None) or str(label)
        order = {"broker_symbol": symbol, "side": exit_side, "qty": qty,
                 "product": "MIS", "order_type": "LIMIT",
                 "limit_price": kwargs.get("exit_price"), "intent": "EXIT"}
        correlation_id = f"SR-EXIT-{label}-{kwargs.get('exit_time')}"
        from app.services.live_execution_service import submit_live_order
        res = await submit_live_order(order=order, correlation_id=correlation_id,
                                      send_adapter=self._live_send_adapter)
        if not res.get("sent"):
            return self._result(False, "LIVE_SEND_BLOCKED", res.get("reason", ""), res)
        # Exit ACK only — position stays open until the exit fill is broker-confirmed.
        return self._result(True, "", "LIVE opposite-side exit order sent (broker-confirmed lifecycle)", res)
