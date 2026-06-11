"""
Execution adapter implementations.

Current PAPER execution path (unchanged):
  Entry:    strategy_runner._execute_entry()  → open_trade() → DB insert
  Exit:     strategy_runner._execute_exit()   → close_trade() → DB update + strike.banked
  Book:     strategy_runner.book_trade(id)    → user-initiated PAPER close at current LTP
  MTM SO:   strategy_runner._mtm_squareoff_scope() → book_trade() per active SIGNAL trade
  Manual:   db.manual_models.close_matching_manual_trades()

PAPER fills are synchronous, deterministic, and use strike.close as fill price.
No order IDs. No broker calls. No partial fills.

Phase 4 — PaperExecutionAdapter:
  square_off → runner.book_trade(trade_id)    [WIRED — delegates via set_runner() injection]
  get_fills  → runtime state.active_trades     [WIRED — entry fills for open positions only]
  cancel_order / get_order_status → NOT_APPLICABLE_PAPER
  place_order → Phase 5 (_execute_entry() is too deeply coupled to signal state for Phase 4)

Route wiring: the strategy Book route (strategy_routes.py POST /trades/{id}/book) calls
square_off(); square_off() preserves the original book_trade() dict in OrderResult.raw, and
the route returns result.raw so the API response is byte-identical to the prior direct call.
MTM square-off path (_mtm_squareoff_scope → book_trade) is already correct — unchanged.

LIVE guard in production (unchanged):
  strategy_runner.book_trade() returns LIVE_BOOK_REQUIRES_BROKER_EXECUTION
  when execution_mode == "LIVE". LiveExecutionAdapter mirrors that guard.
"""

from __future__ import annotations

import logging
from typing import Any

from app.adapters.interfaces import ExecutionAdapter
from app.adapters.models import CancelResult, Fill, FillType, OrderRequest, OrderResult, OrderStatus

logger = logging.getLogger(__name__)


class PaperExecutionAdapter(ExecutionAdapter):
    """
    PAPER execution: thin delegation to runner state for trade persistence.

    Instantiated in StrategyRunner.__init__, wired via set_runner().
    Avoids circular import: runner reference typed as Any.

    Phase 4 scope:
      square_off          → runner.book_trade(trade_id) — preserves banked/DB/pnlPoints
      get_fills           → runtime active_trades (entry fills for open positions)
      cancel_order        → NOT_APPLICABLE_PAPER (no pending orders in PAPER)
      get_order_status    → NOT_APPLICABLE_PAPER (fills are synchronous)
      open_strategy_trade → PHASE 4A: PAPER strategy entry persistence — create_trade
                            + trade.source / is_replay / entry_snapshot_json +
                            record_trade_entry + current_trade_id stamp + log. The
                            runner still OWNS the entry DECISION and strike-state
                            mutation (lSig/lSigLong/ep/epLong/et/cnt_*). On failure
                            (e.g. create_trade Guard B), the runner rolls back.
      place_order         → NotImplementedError (LIVE-broker ABC method, deferred)
    """

    def __init__(self) -> None:
        self._runner: Any = None

    def set_runner(self, runner: Any) -> None:
        """Inject runner reference. Must be called before any delegating method."""
        self._runner = runner

    async def place_order(self, order: OrderRequest) -> OrderResult:
        # ABC method targets LIVE broker orders. For PAPER strategy entry,
        # see open_strategy_trade() (Phase 4A).
        raise NotImplementedError(
            "place_order() is for the future LIVE broker integration. "
            "PAPER strategy entry uses open_strategy_trade() (Phase 4A)."
        )

    async def open_strategy_trade(
        self,
        *,
        label: Any,                # StrikeLabel — typed Any to avoid runtime import
        direction: Any,            # TradeDirection.LONG / .SHORT
        signal: Any,               # SignalResult — for trig / buy / sell / cross_event
        source: Any,               # TradeSource — LIVE / REPLAY
        current_time: Any,         # datetime
        effective_price: float,
        bar: Any,                  # BarData — for ENTRY_EVIDENCE log only
        regime_str: str,
        mode_str: str,
        t_type: str,
    ) -> OrderResult:
        """Create + persist a PAPER strategy trade.

        Preconditions enforced by caller (_execute_entry):
          - Hard trading-session guard already passed.
          - strike-state mutation already applied (lSig/lSigLong/ep/epLong/et/cnt_*).
          - effective_price already decided (override or strike.close).

        Behavior preserved byte-identical to the original _execute_entry block:
          - Same SignalType mapping
          - Same create_trade() call (trade_id format unchanged — owned by create_trade)
          - Same trade.source / trade.is_replay assignment
          - Same entry_snapshot_json shape
          - Same record_trade_entry() persistence
          - Same strike.current_trade_id stamp
          - Same ENTRY_EVIDENCE log line

        Returns:
          OrderResult.accepted=True with order_id=trade_id and a raw dict of the
          trade summary on success; OrderResult.accepted=False with error_code on
          failure (caller rolls back strike state).
        """
        if self._runner is None:
            return OrderResult(
                accepted=False,
                error_code="ADAPTER_NOT_INITIALIZED",
                message="PaperExecutionAdapter.set_runner() was not called",
            )

        # Local imports — same lazy pattern used by the runner.
        from app.strategy.trade_state import create_trade, record_trade_entry
        from app.strategy.types import OptionType, SignalType, TradeDirection, TradeSource

        runner = self._runner
        strike = runner.strikes[label]
        is_long = (direction == TradeDirection.LONG)

        # SignalType mapping (verbatim from previous _execute_entry).
        stype = SignalType.TREND
        if getattr(signal, "trig", None) == "VWAP.REV":
            stype = SignalType.VWAP_REV
        elif getattr(signal, "buy", False):
            stype = SignalType.MOMENTUM  # Buy signals don't have separate proc_signal types

        trade = create_trade(
            index=runner.config.index,
            strike_label=label.value,
            strike_price=runner._get_strike_config(label).price,
            option_type=OptionType.STR,
            direction=TradeDirection.LONG if is_long else TradeDirection.SHORT,
            signal_type=stype,
            entry_price=effective_price,
            entry_time=current_time,
            lots=runner.config.long.lots if is_long else runner.config.short.lots,
            lot_size=runner._index_config.lot_size,
            prev_regime=regime_str,
            execution_score=getattr(strike, "current_execution_score", 100.0),
            session_id=getattr(runner, "session_id", None),
        )
        if trade is None:
            # create_trade Guard B fired (e.g. invalid session). Caller will roll back.
            return OrderResult(
                accepted=False,
                error_code="GUARD_B_REJECTED",
                broker="PAPER",
                message="create_trade returned None — runner must roll back strike state",
            )

        trade.source = source
        trade.is_replay = (source != TradeSource.LIVE)

        # Entry-condition snapshot (verbatim shape from previous _execute_entry).
        try:
            import json as _json
            _ind = strike.indicators
            trade.entry_snapshot_json = _json.dumps({
                "event": "ENTRY",
                "version": 1,
                "timestamp": current_time.isoformat(),
                "direction": "LONG" if is_long else "SHORT",
                "entryPrice": effective_price,
                "lots": trade.lots,
                "lotSize": trade.lot_size,
                "signalType": stype.value,
                "trig": signal.trig,
                "prevRegime": regime_str,
                "tMode": mode_str,
                "tType": t_type,
                "calcMode": runner.config.logic.calc_mode.value,
                "prices": {
                    "close": strike.close,
                    "ceClose": strike.ce_close,
                    "peClose": strike.pe_close,
                    "dayOpen": strike.day_open,
                    "ceDayOpen": strike.ce_day_open,
                    "peDayOpen": strike.pe_day_open,
                },
                "indicators": {
                    "ema": _ind.ema,
                    "vwap": _ind.vwap,
                    "vwma": _ind.vwma,
                    "rsi": _ind.rsi,
                    "roc": _ind.roc,
                    "plusDI": _ind.plus_di,
                    "minusDI": _ind.minus_di,
                    "adx": _ind.adx,
                    "chop": _ind.chop,
                    "supertrend": _ind.supertrend,
                    "supertrendDir": _ind.supertrend_direction,
                },
                "gates": {
                    "inSession": True,  # caller already enforced the hard session guard
                    "signalSell": bool(signal.sell),
                    "signalBuy": bool(signal.buy),
                    "crossEvent": bool(signal.cross_event),
                },
            })
        except Exception as _snap_err:
            logger.warning(f"Entry snapshot failed (non-fatal): {_snap_err}")

        # DB ACTIVE row + runtime current_trade_id stamp.
        await record_trade_entry(runner.state, trade, current_time.strftime("%Y-%m-%d"))
        strike.current_trade_id = trade.trade_id

        # Same ENTRY_EVIDENCE log line as before.
        _ema = getattr(bar, "ema", None)
        _vwma = getattr(bar, "vwma", None)
        _adx_attr = getattr(bar, "adx", None)
        logger.info(
            f"[{source.value}] ENTRY_EVIDENCE: {trade.trade_id} | Strike: {label.value} | "
            f"Price: {effective_price} | "
            f"Time: {current_time.strftime('%H:%M:%S')} | Trigger: {signal.trig} | "
            f"Indicators: EMA={_ema:.2f} VWMA={_vwma:.2f} ADX={_adx_attr if _adx_attr is not None else '—'}"
        )

        return OrderResult(
            accepted=True,
            order_id=trade.trade_id,
            status="FILLED",
            broker="PAPER",
            raw={
                "trade_id": trade.trade_id,
                "entry_price": trade.entry_price,
                "lots": trade.lots,
                "lot_size": trade.lot_size,
                "direction": "LONG" if is_long else "SHORT",
            },
        )

    async def open_manual_trade(
        self,
        *,
        index: str,
        label: str,
        strike_price: float,
        direction: str,
        source: str,
        price_mode: str,
        entry_price: float,
        lots: int,
        lot_size: int,
        qty: int,
        market_protection: bool = False,
        instrument_type: str = "STRADDLE",
        leg: str | None = None,
        symbol: str | None = None,
        price_source: str = "STRADDLE_COMBINED",
    ) -> OrderResult:
        """Create + persist a PAPER manual/QTP trade.

        Phase 5A: owns ONLY the manual-trade-id generation, manual-trade dict
        construction, and DB insert (manual_trades table). The route still owns
        request validation, MARKET/LIMIT price selection, account-MTM halt check,
        and the source/price_mode contract.

        Isolation guarantees (unchanged from the prior inline route block):
          - Separate manual_trades table — never the strategy trades table.
          - manual_trade_id = uuid.uuid4() (same format/source as before).
          - No StrategyRunner state mutation (no current_trade_id / banked / pnlPoints).
          - No broker order. execution_mode is always PAPER.

        Does NOT use self._runner — manual trade state is DB-owned; the route
        already resolved price/strike from runner state before calling here.

        Returns:
          OrderResult.accepted=True with order_id=manual_trade_id and raw=the exact
          manual-trade dict the route returns as its response `data` payload.
        """
        import uuid
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from db.manual_models import save_manual_trade, upsert_single_leg_trade

        now = datetime.now(ZoneInfo("Asia/Kolkata"))
        trade: dict[str, Any] = {
            "manual_trade_id": str(uuid.uuid4()),
            "index": index,
            "label": label,
            "strike_price": strike_price,
            "direction": direction,
            "source": source,
            "lots": lots,
            "lot_size": lot_size,
            "qty": qty,
            "entry_price": round(entry_price, 2),
            "current_price": round(entry_price, 2),
            "unrealized_pnl": 0.0,
            "entry_time": now.isoformat(),
            "status": "ACTIVE",
            "execution_mode": "PAPER",
            "price_mode": price_mode,
            "market_protection": market_protection,
            "session_date": now.strftime("%Y-%m-%d"),
            # Instrument identity (QTP-1 schema / QTP-2 wiring). The route owns
            # resolution and validation: STRADDLE → combined CE+PE premium with
            # no leg/symbol; SINGLE_LEG → CE/PE-only priced off the leg LTP with
            # the resolved broker symbol. Defaults keep legacy STRADDLE callers
            # unchanged.
            "instrument_type": instrument_type or "STRADDLE",
            "leg": leg,
            "symbol": symbol,
            "price_source": price_source or "STRADDLE_COMBINED",
        }

        # QTP-6: SINGLE_LEG entries aggregate into an existing ACTIVE row for the
        # same index+label+leg+direction (weighted-average entry, summed lots/qty)
        # instead of creating a duplicate. STRADDLE entries are unchanged — every
        # LE/SE still creates a new row.
        if (instrument_type or "STRADDLE") == "SINGLE_LEG":
            action, row = await upsert_single_leg_trade(trade)
            return OrderResult(
                accepted=True,
                order_id=row["manual_trade_id"],
                status="FILLED",
                broker="PAPER",
                raw={**row, "action": action},
            )

        await save_manual_trade(trade)

        return OrderResult(
            accepted=True,
            order_id=trade["manual_trade_id"],
            status="FILLED",
            broker="PAPER",
            raw={**trade, "action": "CREATED"},
        )

    async def close_matching_manual_trades(
        self,
        *,
        index: str,
        label: str,
        direction: str,
        exit_price: float,
        exit_reason: str,
        execution_mode: str = "PAPER",
    ) -> OrderResult:
        """Close ALL ACTIVE PAPER manual/QTP trades matching index + label + direction.

        Phase 5B: owns ONLY the exit timestamp and the delegation to the existing
        DB helper db.manual_models.close_matching_manual_trades(...). The route
        still owns request validation, MARKET/LIMIT exit-price selection, and
        exit-reason selection (MANUAL_LX / MANUAL_SX).

        close-all-matching semantics preserved EXACTLY — the DB helper closes every
        ACTIVE row with the same index + label + direction. NOT trade-id-specific.
        P&L formula is owned by the DB helper and unchanged.

        Isolation guarantees (unchanged from the prior inline route block):
          - Separate manual_trades table — never the strategy trades table.
          - No StrategyRunner state mutation (no current_trade_id / banked / pnlPoints).
          - No broker order. execution_mode is always PAPER.

        Does NOT use self._runner — manual trade state is DB-owned; the route
        already resolved the exit price from runner state (or user input) before
        calling here, so this method is safe to call even when no runner exists
        (LIMIT exit with the engine stopped).

        Returns:
          OrderResult.accepted=True, raw={"closed_trades": [...]} when at least one
          row was closed; OrderResult.accepted=False with error_code
          NO_ACTIVE_MANUAL_TRADE and raw={"closed_trades": []} when nothing matched
          (the route maps this to its existing 404).
        """
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from db.manual_models import (
            close_matching_manual_trades as _db_close_matching_manual_trades,
        )

        now = datetime.now(ZoneInfo("Asia/Kolkata"))
        closed = await _db_close_matching_manual_trades(
            index_name=index,
            strike_label=label,
            direction=direction,
            exit_price=exit_price,
            exit_time=now.isoformat(),
            exit_reason=exit_reason,
        )

        if not closed:
            return OrderResult(
                accepted=False,
                error_code="NO_ACTIVE_MANUAL_TRADE",
                broker="PAPER",
                message=f"No active {direction} manual trade for {label} — nothing to exit.",
                raw={"closed_trades": []},
            )

        return OrderResult(
            accepted=True,
            status="FILLED",
            broker="PAPER",
            raw={"closed_trades": closed},
        )

    async def close_manual_trade_by_id(
        self,
        *,
        manual_trade_id: str,
        exit_price: float,
        exit_reason: str,
    ) -> OrderResult:
        """Close exactly ONE PAPER manual/QTP trade by manual_trade_id (QTP-3).

        Works for both STRADDLE and SINGLE_LEG rows; never touches any other row.
        The route owns request validation and MARKET/LIMIT exit-price selection
        (priced off the row's leg via the price resolver). Exit timestamp + the
        DB delegation are owned here. P&L formula is owned by the DB helper.

        Isolation guarantees (unchanged from the label+direction close path):
          - Separate manual_trades table — never the strategy trades table.
          - No StrategyRunner state mutation. No broker order. PAPER only.

        Returns:
          accepted=True, raw={"closed_trades": [<one dict>]} on success.
          accepted=False with error_code MANUAL_TRADE_NOT_FOUND /
          MANUAL_TRADE_NOT_ACTIVE otherwise.
        """
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from db.manual_models import close_manual_trade_by_id as _db_close_by_id

        now = datetime.now(ZoneInfo("Asia/Kolkata"))
        status, closed = await _db_close_by_id(
            manual_trade_id=manual_trade_id,
            exit_price=exit_price,
            exit_time=now.isoformat(),
            exit_reason=exit_reason,
        )

        if status == "NOT_FOUND":
            return OrderResult(
                accepted=False,
                error_code="MANUAL_TRADE_NOT_FOUND",
                broker="PAPER",
                message=f"Manual trade {manual_trade_id} not found.",
                raw={"closed_trades": []},
            )
        if status == "NOT_ACTIVE":
            return OrderResult(
                accepted=False,
                error_code="MANUAL_TRADE_NOT_ACTIVE",
                broker="PAPER",
                message=f"Manual trade {manual_trade_id} is not ACTIVE — nothing to exit.",
                raw={"closed_trades": []},
            )

        return OrderResult(
            accepted=True,
            status="FILLED",
            broker="PAPER",
            raw={"closed_trades": [closed]},
        )

    async def square_off(self, position_ref: str) -> OrderResult:
        """Delegate to runner.book_trade(), mapping dict response to OrderResult.

        Preserves: LIVE guard, strike.banked update, DB close_trade(), pnlPoints sync.
        position_ref is the trade_id string passed directly to book_trade().
        """
        if self._runner is None:
            return OrderResult(
                accepted=False,
                error_code="ADAPTER_NOT_INITIALIZED",
                message="PaperExecutionAdapter.set_runner() was not called",
            )

        result: dict = await self._runner.book_trade(position_ref)

        if result.get("status") == "error":
            return OrderResult(
                accepted=False,
                error_code=result.get("code", "SQUAREOFF_FAILED"),
                message=result.get("message", "book_trade() returned error"),
                raw=result,
            )

        return OrderResult(
            accepted=True,
            order_id=result.get("tradeId"),
            status="FILLED",
            message=result.get("message", ""),
            broker="PAPER",
            raw=result,
        )

    async def close_strategy_trade(
        self,
        *,
        trade_id: str,
        label: Any,                # StrikeLabel
        exit_price: float,         # caller-decided exit price (strike.close at decision instant)
        exit_time: Any,            # datetime
        exit_reason: Any,          # ExitReason enum or string emitted by exit engine
        source: Any,               # TradeSource — used only in the EXIT_EVIDENCE log
        # ── Phase 4C — optional Book-path overrides (defaults = Phase 4B behavior) ──
        resolution_type: Any = None,       # if set, written to trade.resolution_type pre-record
        resolved_session_id: Any = None,   # paired with resolution_type
        build_snapshot: bool = True,       # Book passes False — original Book never built snapshot
        do_capture_drift: bool = True,     # Book passes False — original Book never captured drift
        emit_log: bool = True,             # Book passes False — Book emits its own PAPER_BOOK log
    ) -> OrderResult:
        """Close + persist a PAPER strategy trade.

        Phase 4B (default args): used by _execute_exit for natural signal/time/structure/
        panic exits. Builds exit_snapshot_json, captures drift, emits EXIT_EVIDENCE log.

        Phase 4C (Book overrides): book_trade() reuses this method with
        build_snapshot=False, do_capture_drift=False, emit_log=False, plus
        resolution_type=BOOKED_BY_USER. Behavior remains byte-identical to the
        original inline book_trade() persistence block.

        Preconditions enforced by caller:
          - Exit DECISION already made (signal/time/structure/panic for natural exits,
            user click for Book — caller-owned).
          - Strike-state reset already applied (lSig/lSigLong=0, xt, sl_safe=False).
          - exit_price decision already made and validated (>0 for Book).
          - For Book: LIVE guard + is_active + origin_type=='SIGNAL' already enforced.

        Behavior preserved byte-identical:
          - Same trade lookup in runner.state.active_trades
          - Same close_trade() call — realized_pnl formula unchanged
          - Same strike.banked update: += realized_pnl / (lots * lot_size)
          - Same record_trade_exit() persistence
          - Same strike.current_trade_id = None clear
          - Snapshot / drift / log are toggleable per call site

        Returns:
          OrderResult.accepted=True with order_id=trade_id and raw {trade_id,
          exit_price, realized_pnl, lots, lot_size, exit_reason} on success;
          OrderResult.accepted=False with error_code if the runner is not wired or
          the trade is not in active_trades.
        """
        if self._runner is None:
            return OrderResult(
                accepted=False,
                error_code="ADAPTER_NOT_INITIALIZED",
                message="PaperExecutionAdapter.set_runner() was not called",
            )

        from app.strategy.trade_state import close_trade, record_trade_exit

        runner = self._runner
        strike = runner.strikes[label]
        trade = next(
            (t for t in runner.state.active_trades if t.trade_id == trade_id),
            None,
        )
        if trade is None:
            logger.warning(
                f"[{getattr(source, 'value', source)}] EXIT failed: trade_id "
                f"{trade_id} not found in active_trades"
            )
            return OrderResult(
                accepted=False,
                error_code="TRADE_NOT_FOUND",
                broker="PAPER",
                message=f"trade_id {trade_id} not in active_trades",
            )

        # close_trade mutates the Trade in place — sets exit_price/exit_time/
        # exit_reason/realized_pnl/status. P&L formula unchanged.
        close_trade(trade, exit_price, exit_time, exit_reason, runner._index_config.lot_size)

        # Phase 4C: optional Book-style metadata, set after close_trade but BEFORE
        # record_trade_exit so the DB row includes resolution_type / resolved_session_id.
        if resolution_type is not None:
            trade.resolution_type = resolution_type
            trade.resolved_session_id = resolved_session_id

        lot_size = runner._index_config.lot_size or 25
        strike.banked += (trade.realized_pnl or 0.0) / ((trade.lots or 1) * lot_size)

        # Exit-condition snapshot (verbatim shape from previous _execute_exit).
        # Toggleable: Book never built a snapshot, so Phase 4C call site passes build_snapshot=False.
        if build_snapshot:
          try:
            import json as _json
            _ind = strike.indicators
            _ep = trade.entry_price or 0.0
            _xp = trade.exit_price or 0.0
            _pts = round(_ep - _xp, 2) if trade.is_short else round(_xp - _ep, 2)
            trade.exit_snapshot_json = _json.dumps({
                "event": "EXIT",
                "version": 1,
                "timestamp": exit_time.isoformat(),
                "direction": trade.direction.value if hasattr(trade.direction, "value") else str(trade.direction),
                "entryPrice": _ep,
                "exitPrice": _xp,
                "points": _pts,
                "realizedPnl": trade.realized_pnl,
                "exitReason": exit_reason.value if hasattr(exit_reason, "value") else str(exit_reason),
                "prices": {
                    "close": strike.close,
                    "ceClose": strike.ce_close,
                    "peClose": strike.pe_close,
                    "dayOpen": strike.day_open,
                    "ceDayOpen": strike.ce_day_open,
                    "peDayOpen": strike.pe_day_open,
                },
                "indicators": {
                    "ema": _ind.ema,
                    "vwap": _ind.vwap,
                    "vwma": _ind.vwma,
                    "rsi": _ind.rsi,
                    "roc": _ind.roc,
                    "plusDI": _ind.plus_di,
                    "minusDI": _ind.minus_di,
                    "adx": _ind.adx,
                    "chop": _ind.chop,
                    "supertrend": _ind.supertrend,
                    "supertrendDir": _ind.supertrend_direction,
                },
            })
          except Exception as _snap_err:
            logger.warning(f"Exit snapshot failed (non-fatal): {_snap_err}")

        await record_trade_exit(
            runner.state, trade, exit_time.strftime("%Y-%m-%d"),
            session_id=getattr(runner, "session_id", None),
        )
        # Toggleable: Book never captured drift, so Phase 4C passes do_capture_drift=False.
        if do_capture_drift:
            await runner.capture_drift(trade_id, "EXIT", exit_price, exit_time)
        strike.current_trade_id = None

        # Toggleable: Book emits its own PAPER_BOOK log line; passes emit_log=False.
        if emit_log:
            logger.info(
                f"[{getattr(source, 'value', source)}] EXIT_EVIDENCE: {trade_id} | "
                f"Strike: {label.value} | Price: {exit_price} | "
                f"Time: {exit_time.strftime('%H:%M:%S')} | Reason: {exit_reason} | "
                f"Banked: {strike.banked:.2f}"
            )

        return OrderResult(
            accepted=True,
            order_id=trade_id,
            status="FILLED",
            broker="PAPER",
            raw={
                "trade_id": trade_id,
                "exit_price": exit_price,
                "realized_pnl": trade.realized_pnl,
                "lots": trade.lots,
                "lot_size": lot_size,
                "exit_reason": exit_reason.value if hasattr(exit_reason, "value") else str(exit_reason),
            },
        )

    async def get_order_status(self, order_id: str) -> OrderStatus:
        # PAPER fills are synchronous — no pending state exists.
        return OrderStatus(order_id=order_id, status="NOT_APPLICABLE_PAPER")

    async def get_fills(self, order_id: str | None = None) -> list[Fill]:
        """Reconstruct entry fills from runtime active_trades state.

        Returns one Fill per open position (entry leg only).
        Closed-trade fill reconstruction requires DB access — deferred to Phase 5.
        """
        if self._runner is None:
            return []

        from datetime import datetime
        from zoneinfo import ZoneInfo
        _IST = ZoneInfo("Asia/Kolkata")

        fills: list[Fill] = []
        lot_size: int = getattr(self._runner._index_config, "lot_size", 25) or 25

        for trade in list(self._runner.state.active_trades):
            if order_id is not None and trade.trade_id != order_id:
                continue
            entry_ts = trade.entry_time if isinstance(trade.entry_time, datetime) else datetime.now(_IST)
            fills.append(Fill(
                order_id=trade.trade_id or "",
                symbol=f"{getattr(trade, 'strike_label', 'UNKNOWN')}:STR",
                side="SELL" if trade.is_short else "BUY",
                qty=(trade.lots or 1) * lot_size,
                price=trade.entry_price or 0.0,
                timestamp=entry_ts,
                fill_type=FillType.PAPER,
                is_partial=False,
            ))

        return fills

    async def cancel_order(self, order_id: str) -> CancelResult:
        # PAPER has no pending orders — fills are synchronous.
        return CancelResult(cancelled=False, error_code="NOT_APPLICABLE_PAPER")


class LiveExecutionAdapter(ExecutionAdapter):
    """
    LIVE execution — NOT IMPLEMENTED.

    All methods return LIVE_REQUIRES_BROKER_EXECUTION until the following
    are in place (none of which exist yet):
      - broker authentication verified
      - place_order() calling real broker API with order_id tracking
      - fill confirmation before any DB mutation
      - get_order_status() polling loop
      - partial-fill handling
      - position reconciliation on restart

    This mirrors the existing production guard in strategy_runner.book_trade():
      if self.config.execution_mode == "LIVE":
          return {"error": "LIVE_BOOK_REQUIRES_BROKER_EXECUTION", ...}
    """

    _GUARD = "LIVE_REQUIRES_BROKER_EXECUTION"
    _MSG = "LIVE execution not implemented. No DB mutation performed."

    async def place_order(self, order: OrderRequest) -> OrderResult:
        return OrderResult(accepted=False, error_code=self._GUARD, message=self._MSG)

    async def square_off(self, position_ref: str) -> OrderResult:
        return OrderResult(accepted=False, error_code=self._GUARD, message=self._MSG)

    async def get_order_status(self, order_id: str) -> OrderStatus:
        return OrderStatus(order_id=order_id, status="UNKNOWN")

    async def get_fills(self, order_id: str | None = None) -> list[Fill]:
        return []

    async def cancel_order(self, order_id: str) -> CancelResult:
        return CancelResult(cancelled=False, error_code=self._GUARD)


class BacktestExecutionAdapter(ExecutionAdapter):
    """
    Backtest execution — FUTURE STUB (Phase 5).

    Will implement:
      - Configurable fill model: market / open / VWAP / next-bar-open
      - Slippage model: fixed / percentage / volatility-based
      - Charges model: brokerage + STT + exchange fees
      - Isolated state: no writes to live trades DB
      - Fill reconstruction for backtest P&L reporting

    No behavior until Phase 5 implementation is approved and scoped.
    """

    async def place_order(self, order: OrderRequest) -> OrderResult:
        raise NotImplementedError("Phase 5: BacktestExecutionAdapter not yet implemented")

    async def square_off(self, position_ref: str) -> OrderResult:
        raise NotImplementedError("Phase 5")

    async def get_order_status(self, order_id: str) -> OrderStatus:
        raise NotImplementedError("Phase 5")

    async def get_fills(self, order_id: str | None = None) -> list[Fill]:
        raise NotImplementedError("Phase 5")

    async def cancel_order(self, order_id: str) -> CancelResult:
        raise NotImplementedError("Phase 5")
