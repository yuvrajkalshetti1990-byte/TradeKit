"""
ExitCoordinator — Exit coordination: executes exit decisions and square-offs through the
adapter boundary. Owns no exit CONDITIONS — those stay in exit_engine
(frozen). Includes the Session 17 strike.banked immediate update.

Architecture modernization Phase 7 (ARCHITECTURE.md invariant I7).
Extraction contract (behavior-preserving): method bodies moved VERBATIM from
StrategyRunner with only the mechanical ``self.`` -> ``self._r.`` substitution
(incl. getattr/setattr/hasattr). ALL state stays on the runner/StrikeState.
The runner keeps thin delegates so every existing caller, test, and
monkeypatch target is unchanged. Logger name kept as
app.strategy.strategy_runner so log lines are byte-identical.
NO logic, ordering, timing, or condition changes are permitted in this file
without the full parity battery (replay cert + restart parity).
"""

from __future__ import annotations

import logging
import math
from datetime import datetime
from typing import Any

from app.strategy.types import StrikeLabel, TradeSource
from app.strategy.utils import MARKET_TZ

from app.strategy.types import ExitReason

logger = logging.getLogger("app.strategy.strategy_runner")


class ExitCoordinator:
    """Stateless logic owner over a StrategyRunner (``self._r``)."""

    def __init__(self, runner: Any) -> None:
        self._r = runner

    async def _execute_exit(
        self,
        label: StrikeLabel,
        exit_result: Any,
        source: TradeSource,
        current_time: datetime
    ) -> None:
        """Canonical exit execution logic. Phase 4B: persistence routed through adapter."""
        strike = self._r.strikes[label]
        trade_id = strike.current_trade_id
        # Capture direction BEFORE the flat-state reset below, so a TIME_EXIT can
        # set the session re-entry lock for the correct side.
        _exit_direction = "SHORT" if strike.has_short else "LONG"
        # C6 Phase 3 — capture the open trade's instrument BEFORE the reset below sets
        # active_option_type="STR". resolve_exit_price falls back to it when the trade
        # is missing from the in-memory active_trades list; read after the reset it
        # would always say "STR" and a CE/PE trade would settle at the COMBINED close.
        _shape_hint = getattr(strike, "active_option_type", None)
        # Risk anchor for the booked exit price, captured here for the same reason as
        # _shape_hint — read it before any state reset. (ep/epLong survive the reset
        # today, but the reset is what this ordering block exists to defend against.)
        # getattr, not attribute access: this method's standing contract is that an exit
        # must NEVER fail on a lookup — the same reason _shape_hint above uses getattr.
        # A missing anchor falls through to the resolve_exit_price fallback below.
        _exit_ep = (getattr(strike, "ep", None) if _exit_direction == "SHORT"
                    else getattr(strike, "epLong", None))
        if getattr(exit_result, "reason", None) == "TIME_EXIT":
            self._r._time_exit_fired.add(_exit_direction)

        # Strategy decision: I'm flat. Strike-state reset stays in the runner.
        # lSig/lSigLong mark flat state. ep/epLong are preserved so the P&L table
        # can display the original entry price for the closed row.
        if strike.has_short:
            strike.lSig = 0
        else:
            strike.lSigLong = 0
        # Fix B — clear the risk-series selector on BOTH branches: a
        # single-leg SHORT must not leave a stale "CE"/"PE" behind.
        strike.active_option_type = "STR"
        strike.xt = current_time
        strike.sl_safe = False

        # ── Phase 4B — PAPER strategy exit persistence behind the adapter boundary ──
        # The runner has DECIDED the exit above (signal/time/structure/panic exit,
        # strike-state reset). The adapter only OWNS HOW the PAPER trade is closed:
        # close_trade + banked + exit_snapshot_json + record_trade_exit +
        # capture_drift + current_trade_id clear + EXIT_EVIDENCE log. Same
        # realized_pnl formula, same DB CLOSED row shape, same API/UI contract.
        # The exit PRICE source is described in the block below — it is the exit
        # engine's pnl_points, no longer strike.close. (This comment previously
        # claimed strike.close; that was the defect corrected below.)
        # Defensive getattr chain: an exit must NEVER fail on this lookup — a
        # missing runner.state / unknown trade falls back to _shape_hint (the strike's
        # pre-reset instrument) and only then to the pre-feature behavior.
        # ── Booked exit price comes from the exit engine's own pnl_points ──────────
        # The frozen exit engine ALREADY computes the settlement for every reason, on
        # the held instrument, relative to the entry anchor:
        #   SHORT  FIXED_SL      pnl = -(fixed_sl)              -> ep + fixed_sl
        #          FIXED_TARGET  pnl = fixed_target             -> ep - fixed_target
        #          TRAILING_SL   pnl = ep - (ll + tsl_dist)     -> ll + tsl_dist
        #          TIME/SMART/SIGNAL_EXIT  pnl = ep - r_close   -> r_close
        #   LONG   mirrored: exit_price = epLong + pnl_points
        # This path used to DISCARD pnl_points and re-derive the price from
        # strike.close. Two consequences, both seen in production 2026-09-07 S3:
        #   1. A level-based exit booked at the close, not the level. The engine said
        #      FIXED_SL = -20.00 points; the row booked +3.90 — a stop loss recorded as
        #      a gain, a 23.90-point error on one trade.
        #   2. Even a close-based exit was mis-booked, because every `await` above
        #      yields to _tick_update, which overwrites strike.close. pnl_points was
        #      computed from the frozen candle snapshot and cannot drift.
        # For close-based reasons this is the SAME number by construction (ep - (ep -
        # r_close) == r_close), so the change is confined to what was actually wrong.
        # The engine is untouched; we simply stop throwing its answer away.
        #
        # LIVE is unaffected either way: _book_live_close overwrites exit_price and
        # realized_pnl from broker fills. This governs the PAPER book.
        #
        # resolve_exit_price remains the fallback for a missing/unusable anchor, so a
        # must-complete exit still books rather than failing.
        from app.strategy.leg_pricing import resolve_exit_price
        _trades = getattr(getattr(self._r, "state", None), "active_trades", None) or []
        _trade = next((t for t in _trades if t.trade_id == trade_id), None)
        _pnl_points = getattr(exit_result, "pnl_points", None)
        exit_price = None
        if (_exit_ep is not None
                and isinstance(_pnl_points, (int, float))
                and not isinstance(_pnl_points, bool)
                and math.isfinite(_exit_ep) and math.isfinite(_pnl_points)):
            exit_price = ((_exit_ep - _pnl_points) if _exit_direction == "SHORT"
                          else (_exit_ep + _pnl_points))
            # An option settles above zero; a non-positive derivation means the anchor
            # or the points are not trustworthy, so defer to the observed price.
            if not math.isfinite(exit_price) or exit_price <= 0:
                exit_price = None
        if exit_price is None:
            exit_price = resolve_exit_price(strike, _trade, strike.close,
                                            fallback_option_type=_shape_hint)
        adapter_result = await self._r.execution_service.execute_exit(
            trade_id=trade_id,
            label=label,
            exit_price=exit_price,
            exit_time=current_time,
            exit_reason=exit_result.reason,
            source=source,
        )
        if not adapter_result.accepted:
            # Mirrors original behavior: lSig/lSigLong reset above already stands.
            # Trade-not-found / adapter-not-initialized do NOT undo the flat-state.
            logger.warning(
                f"EXIT_REJECTED_BY_ADAPTER | strike={label.value} | "
                f"trade_id={trade_id} | code={adapter_result.error_code} | "
                f"reason={adapter_result.message}"
            )

        # ── LIVE-5E shadow dry-run (NO-SEND; disabled by default) ──────────────
        # Runs AFTER the PAPER trade is closed. Never sends, never affects this
        # PAPER exit, never raises. No-op when the flag is off. Direction is read
        # from strike.is_long (set at entry, not reset on exit).
        try:
            from app.strategy.live_shadow import shadow_strategy_exit
            await shadow_strategy_exit(self._r, label, strike, strike.is_long, trade_id, current_time)
        except Exception as _shadow_exc:
            logger.warning(f"ZERODHA_SHADOW_DRY_RUN_FAILED | reason={_shadow_exc} | strike={label.value} | exit")

    async def _square_off_all(self) -> None:
        """Phase 4E — Engine-stop full square-off of all active PAPER positions.

        LIVE mode is rejected — broker position reconciliation requires place_order(),
        get_order_status(), and fill confirmation, none of which exist yet. LIVE restart
        must be reconciled manually via broker order book, not auto-closed here.

        Persistence is delegated to PaperExecutionAdapter.close_strategy_trade(), so
        engine-stop, natural exit, Book, and MTM now share one PAPER close path.
        Runner still owns: trade SELECTION (per strike, via has_short/has_long), the
        exit PRICE source (strike.close), strike-state reset (lSig/lSigLong=0, xt),
        and the brief per-strike SQUARE-OFF log. Engine-stop metadata is identical to
        prior behavior: ExitReason.SQUARE_OFF, default resolution (CLOSED), no
        snapshot, capture_drift=YES, brief SQUARE-OFF log from this method.

        Behavior preservation in the rare "trade missing from active_trades" edge case:
        the prior inline code still cleared current_trade_id and updated banked from
        strike.ep / strike.epLong. The adapter only handles the happy path (trade
        present), so on TRADE_NOT_FOUND we fall back to the prior inline banked-from-
        ep update and clear current_trade_id ourselves — preserving the exact prior
        zombie-state cleanup semantics.
        """
        if self._r._selected_is_live():
            # LIVE-13 — real broker square-off: place opposite-side exit legs via the
            # execution boundary; the close (realized P&L) is booked from broker fills
            # by the order poller / restart reconciliation, never via an LTP close here.
            await self._r._live_square_off_all()
            return

        now = datetime.now(MARKET_TZ)
        from app.strategy.types import ExitReason

        for label, strike in self._r.strikes.items():
            if not (strike.has_short or strike.has_long):
                continue

            # Capture direction BEFORE the strike-state reset (matches prior code's
            # check-then-mutate order so was_short remains accurate in the edge-case
            # fallback below).
            was_short = bool(strike.has_short)
            trade_id = strike.current_trade_id
            # Opening Trade Mode: leg-aware settlement; STR keeps strike.close.
            # Defensive lookup (see _execute_exit note).
            from app.strategy.leg_pricing import resolve_exit_price
            _trades = getattr(getattr(self._r, "state", None), "active_trades", None) or []
            _trade = next((t for t in _trades if t.trade_id == trade_id), None)
            # Read BEFORE the reset below (C6 Phase 3 — see _execute_exit).
            exit_price = resolve_exit_price(
                strike, _trade, strike.close,
                fallback_option_type=getattr(strike, "active_option_type", None))

            # Strike-state reset (engine-stop semantics, identical to prior inline code).
            if was_short:
                strike.lSig = 0
            else:
                strike.lSigLong = 0
            # Fix B — clear the risk-series selector on BOTH branches: a
            # single-leg SHORT must not leave a stale "CE"/"PE" behind.
            strike.active_option_type = "STR"
            strike.xt = now

            # ── Delegate PAPER close persistence to the adapter ──
            # Metadata matches prior _square_off_all behavior:
            #   exit_reason       = SQUARE_OFF (already enum-correct, no metadata change)
            #   resolution_type   = None       → trade default (CLOSED), unchanged
            #   build_snapshot    = False      → prior code never built one
            #   do_capture_drift  = True       → prior code DID call capture_drift
            #   emit_log          = False      → runner emits the SQUARE-OFF log below
            adapter_result = await self._r.execution_service.execute_exit(
                trade_id=trade_id,
                label=label,
                exit_price=exit_price,
                exit_time=now,
                exit_reason=ExitReason.SQUARE_OFF,
                source=None,
                resolution_type=None,
                resolved_session_id=None,
                build_snapshot=False,
                do_capture_drift=True,
                emit_log=False,
            )

            if not adapter_result.accepted:
                # Edge case (e.g. zombie current_trade_id with no matching active_trade):
                # mirror prior inline behavior — bank from strike.ep / strike.epLong and
                # clear current_trade_id so the strike is not left dangling on shutdown.
                logger.warning(
                    f"SQUARE_OFF_REJECTED_BY_ADAPTER | label={label.value} | "
                    f"trade_id={trade_id} | code={adapter_result.error_code} | "
                    f"reason={adapter_result.message} — applying prior banked fallback"
                )
                if was_short:
                    strike.banked += (strike.ep or 0) - exit_price
                else:
                    strike.banked += exit_price - (strike.epLong or 0)
                strike.current_trade_id = None

            # Brief per-strike log, identical format to prior code.
            logger.info(f"SQUARE-OFF [{label.value}]")

    async def _live_square_off_all(self) -> None:
        """LIVE engine-stop / account-kill square-off: place opposite-side exit legs
        for EVERY open position through the execution boundary. The close is booked
        from broker fills by the order poller (live session) or restart reconciliation
        (after stop). No LTP close, no banked mutation here."""
        now = datetime.now(MARKET_TZ)
        from app.strategy.types import ExitReason
        for label, strike in self._r.strikes.items():
            if not (strike.has_short or strike.has_long):
                continue
            trade_id = strike.current_trade_id
            # C6 Phase 3 — capture the instrument BEFORE the reset below (see
            # _execute_exit): the fallback is useless once it reads "STR".
            _shape_hint = getattr(strike, "active_option_type", None)
            if strike.has_short:
                strike.lSig = 0
            else:
                strike.lSigLong = 0
            # Fix B — clear the risk-series selector on BOTH branches: a
            # single-leg SHORT must not leave a stale "CE"/"PE" behind.
            strike.active_option_type = "STR"
            strike.xt = now
            # Opening Trade Mode: leg-aware settlement; STR keeps strike.close.
            # Defensive lookup (see _execute_exit note).
            from app.strategy.leg_pricing import resolve_exit_price
            _trades = getattr(getattr(self._r, "state", None), "active_trades", None) or []
            _trade = next((t for t in _trades if t.trade_id == trade_id), None)
            result = await self._r.execution_service.execute_exit(
                trade_id=trade_id, label=label,
                exit_price=resolve_exit_price(strike, _trade, strike.close,
                                              fallback_option_type=_shape_hint),
                exit_time=now, exit_reason=ExitReason.SQUARE_OFF, source=None,
                resolution_type=None, resolved_session_id=None,
                build_snapshot=False, do_capture_drift=False, emit_log=False,
            )
            if getattr(result, "accepted", False):
                logger.warning("LIVE_SQUAREOFF_SUBMITTED | label=%s | trade_id=%s | "
                               "exit legs placed; close booked from fills (reconciliation)",
                               label.value, trade_id)
            else:
                logger.critical("LIVE_SQUAREOFF_FAILED | label=%s | trade_id=%s | code=%s | %s "
                                "| RECONCILIATION_REQUIRED", label.value, trade_id,
                                getattr(result, "error_code", None), getattr(result, "message", None))

    async def _live_squareoff_row(self, trade_id: str, reason: str) -> dict[str, Any]:
        """LIVE per-row / single-trade square-off (SL/TGT/Book/MTM-single): place exit
        legs for one trade via the execution boundary; realized P&L booked from fills."""
        from app.strategy.types import ExitReason
        from db.models import delete_row_risk_controls
        trade = next((t for t in self._r.state.active_trades if t.trade_id == trade_id), None)
        if trade is None or not getattr(trade, "is_active", False):
            return {"status": "error", "code": "TRADE_NOT_FOUND",
                    "message": f"No active trade with trade_id={trade_id}."}
        # Idempotency: if exit legs are already in-flight for this trade, do NOT submit
        # again (the poller will book the close from fills). Prevents duplicate exits
        # from row-risk / MTM re-firing between exit submit and fill confirmation.
        if getattr(trade, "_live_exit_pending", False):
            return {"status": "success", "data": {
                "trade_id": trade_id, "status": "EXIT_ALREADY_PENDING",
                "note": "LIVE exit already submitted; awaiting broker fills."}}
        strike_label = trade.strike_label
        strike = self._r.strikes.get(strike_label)
        if strike is None:
            return {"status": "error", "code": "STRIKE_NOT_FOUND",
                    "message": f"Strike {strike_label} not found."}
        if getattr(strike, "current_trade_id", None) != trade_id:
            return {"status": "error", "code": "ROW_RISK_STRIKE_MISMATCH",
                    "message": "Strike no longer owns this trade_id. No square-off."}
        now = datetime.now(MARKET_TZ)
        if strike.has_short:
            strike.lSig = 0
        else:
            strike.lSigLong = 0
        # Fix B — clear the risk-series selector on BOTH branches: a
        # single-leg SHORT must not leave a stale "CE"/"PE" behind.
        strike.active_option_type = "STR"
        strike.xt = now
        strike.sl_safe = False
        # Opening Trade Mode: leg-aware settlement; STR keeps strike.close.
        from app.strategy.leg_pricing import resolve_exit_price
        result = await self._r.execution_service.execute_exit(
            trade_id=trade_id, label=strike_label,
            exit_price=resolve_exit_price(strike, trade, strike.close),
            exit_time=now, exit_reason=ExitReason.SQUARE_OFF, source=None,
            resolution_type=None, resolved_session_id=None,
            build_snapshot=False, do_capture_drift=False, emit_log=False,
        )
        if not getattr(result, "accepted", False):
            return {"status": "error",
                    "code": getattr(result, "error_code", None) or "LIVE_ROW_SQUAREOFF_FAILED",
                    "message": getattr(result, "message", None) or "LIVE row square-off send failed."}
        try:
            await delete_row_risk_controls(trade_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("ROW_RISK_CONTROLS_CLEANUP_FAILED | trade_id=%s | %s", trade_id, exc)
        logger.warning("LIVE_ROW_RISK_SQUAREOFF_SUBMITTED | trade_id=%s | label=%s | reason=%s | "
                       "exit legs placed; close booked from broker fills",
                       trade_id, strike_label.value, reason)
        return {"status": "success", "data": {
            "trade_id": trade_id, "status": "EXIT_SUBMITTED", "exit_reason": reason,
            "note": "LIVE exit legs placed; realized P&L booked from broker fills via reconciliation."}}

