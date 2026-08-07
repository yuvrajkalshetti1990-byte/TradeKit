"""
MTM Supervisor — single owner of MTM monitoring, evaluation, and square-off
(architecture modernization Phase 4; ARCHITECTURE.md invariant I7).

Extraction contract (behavior-preserving):
- Every method body below is moved VERBATIM from StrategyRunner with the single
  mechanical substitution ``self.`` -> ``self._r.`` — the supervisor executes
  the exact same statements against the runner's state.
- MTM STATE (``_mtm_state``, ``_mtm_halted``, ``_mtm_manual_*_cache``,
  ``_mtm_eval_tick``) intentionally stays ON THE RUNNER: entry gates inside the
  runner and app/routes/mtm_routes.py read those attributes directly, and the
  persisted-state rehydration writes them. The supervisor owns the LOGIC, the
  runner hosts the state. Do not migrate the state without migrating every
  external reader in the same change.
- Internal MTM-to-MTM calls route through the runner's thin delegates on
  purpose: tests (and any monkeypatching) that target the runner methods keep
  working, and there is exactly one implementation of each rule (here).
- The supervisor holds no state of its own, so constructing ``MtmSupervisor(r)``
  per delegate call is free and keeps unbound-method test stubs working.

Scope semantics (ACCOUNT kill-switch vs STRATEGY/MANUAL position protection)
are documented in CLAUDE.md "MTM scope semantics" — unchanged here.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime
from typing import Any

from app.strategy.manual_price_resolver import resolve_manual_ltp
from app.strategy.utils import MARKET_TZ

logger = logging.getLogger("app.strategy.strategy_runner")  # keep the historical logger name so MTM log lines/filters are unchanged


def _make_mtm_default_state() -> dict[str, Any]:
    """Return a blank scoped MTM state dict for a new session."""
    return {
        "session_date": "",
        "scopes": {
            "account":  {"highest_mtm": 0.0, "active_stop": None, "halted": False, "halt_reason": None, "halt_time": None},
            "strategy": {"highest_mtm": 0.0, "active_stop": None, "halted": False, "halt_reason": None, "halt_time": None},
            "manual":   {"highest_mtm": 0.0, "active_stop": None, "halted": False, "halt_reason": None, "halt_time": None},
        },
    }


class MtmSupervisor:
    """Stateless logic owner over a StrategyRunner (``self._r``)."""

    def __init__(self, runner: Any) -> None:
        self._r = runner

    async def _refresh_mtm_manual_cache(self) -> None:
        """Refresh cached manual trade data from DB (~every 30 s)."""
        from db.manual_models import list_manual_trades as _list_from_db
        today = datetime.now(MARKET_TZ).strftime("%Y-%m-%d")
        try:
            active_rows, closed_rows = await _list_from_db(self._r.index_name)
            self._r._mtm_manual_active_cache = active_rows
            self._r._mtm_manual_realized_cache = round(sum(
                float(r.get("realized_pnl") or 0)
                for r in closed_rows
                if (r.get("entry_time") or "")[:10] == today
            ), 2)
        except Exception as exc:
            logger.warning("MTM_MANUAL_CACHE_REFRESH_FAILED | %s", exc)

    def _compute_manual_floating(self) -> float:
        """Compute floating P&L for cached active manual trades using current strike LTP."""
        floating = 0.0
        for trade in self._r._mtm_manual_active_cache:
            entry = float(trade["entry_price"])
            qty = int(trade["qty"])
            direction = trade["direction"]
            # MTM-FIX-1: SINGLE_LEG rows price off ce_close/pe_close, STRADDLE off
            # combined close. resolve_manual_ltp owns this branch (fail-closed → None).
            ltp = resolve_manual_ltp(self._r, trade)
            if ltp is not None:
                if direction == "SHORT":
                    floating += (entry - ltp) * qty
                else:
                    floating += (ltp - entry) * qty
        return round(floating, 2)

    def _check_price_reliable(self, scope: str) -> bool:
        """True if all active trades in the given scope have valid LTP."""
        if scope in ("strategy", "account"):
            for trade in self._r.state.active_trades:
                if not getattr(trade, "is_active", False):
                    continue
                sl = getattr(trade, "strike_label", None)
                if sl is not None:
                    strike = self._r.strikes.get(sl)
                    if not strike or not strike.close or strike.close <= 0:
                        return False
        if scope in ("manual", "account"):
            for trade in self._r._mtm_manual_active_cache:
                # MTM-FIX-1: per-trade reliability uses the same leg-aware resolver
                # as floating P&L (SINGLE_LEG → ce_close/pe_close, STRADDLE → close).
                ltp = resolve_manual_ltp(self._r, trade)
                if ltp is None:
                    return False
        return True

    async def _mtm_squareoff_strategy_single(self, trade_id: str, reason_label: str) -> dict[str, Any]:
        """Phase 4D — MTM-triggered PAPER square-off of one active SIGNAL strategy trade.

        Differs from book_trade() (Phase 4C, user-Book):
          - exit_reason  = ExitReason.SQUARE_OFF   (vs ExitReason.PAPER_BOOK in Book)
          - resolution_type stays at the Trade default (CLOSED) — NOT BOOKED_BY_USER,
            because MTM auto square-off is not a user click. This is an intentional
            metadata correction; today MTM inherits Book semantics by going through
            book_trade(), so historical MTM rows carry BOOKED_BY_USER — going forward
            new MTM closes will carry the correct SQUARE_OFF reason + CLOSED resolution.
          - log line = MTM_SQUAREOFF              (vs PAPER_BOOK in Book)

        Otherwise identical to Book: same LIVE guard, same TRADE_NOT_FOUND /
        TRADE_NOT_ACTIVE / NOT_SIGNAL_TRADE / STRIKE_NOT_FOUND / MARKET_PRICE_UNAVAILABLE
        validations, same exit_price source (strike.close), same strike-state reset,
        same PaperExecutionAdapter.close_strategy_trade delegation, same Book-style
        adapter toggles (no snapshot, no drift, no EXIT_EVIDENCE — MTM has its own log).
        """
        from app.strategy.types import ExitReason

        if self._r._selected_is_live():
            # LIVE-13 — MTM/account-kill square-off must flatten the real position:
            # place exit legs via the execution boundary; close booked from fills.
            return await self._r._live_squareoff_row(trade_id, reason)

        trade = next((t for t in self._r.state.active_trades if t.trade_id == trade_id), None)
        if trade is None:
            return {"status": "error", "code": "TRADE_NOT_FOUND",
                    "message": f"No active trade with trade_id={trade_id} in runtime state."}

        if not trade.is_active:
            return {"status": "error", "code": "TRADE_NOT_ACTIVE",
                    "message": f"Trade {trade_id} is not ACTIVE (exit_time already set)."}

        origin = getattr(trade, "origin_type", None)
        origin_val = origin.value if hasattr(origin, "value") else str(origin)
        if origin_val != "SIGNAL":
            return {"status": "error", "code": "NOT_SIGNAL_TRADE",
                    "message": f"Trade {trade_id} has origin_type={origin_val}. MTM strategy square-off applies to SIGNAL trades only."}

        strike_label = trade.strike_label
        strike = self._r.strikes.get(strike_label)
        if strike is None:
            return {"status": "error", "code": "STRIKE_NOT_FOUND",
                    "message": f"Strike {strike_label} not found in active runner."}

        # Opening Trade Mode: CE/PE opening trades settle at their leg's price;
        # STR trades keep strike.close byte-identical (resolve_exit_price default).
        from app.strategy.leg_pricing import resolve_exit_price
        exit_price = resolve_exit_price(strike, trade, strike.close)
        if not exit_price or exit_price <= 0:
            return {"status": "error", "code": "MARKET_PRICE_UNAVAILABLE",
                    "message": (f"No valid market price for {strike_label.value} (close={exit_price}). "
                                "Cannot MTM-square-off at zero price.")}

        now = datetime.now(MARKET_TZ)

        # Strike-state reset (MTM-specific — same shape as Book; MTM doesn't go through _execute_exit)
        if strike.has_short:
            strike.lSig = 0
        else:
            strike.lSigLong = 0
        strike.xt = now
        strike.sl_safe = False

        # ── Delegate PAPER close persistence to the adapter (Phase 4B/4C method) ──
        # MTM metadata: SQUARE_OFF reason, no resolution_type override, no snapshot,
        # no drift, no EXIT_EVIDENCE — the runner emits a dedicated MTM_SQUAREOFF log.
        adapter_result = await self._r.execution_service.execute_exit(
            trade_id=trade_id,
            label=strike_label,
            exit_price=exit_price,
            exit_time=now,
            exit_reason=ExitReason.SQUARE_OFF,
            source=None,
            resolution_type=None,             # default trade.resolution_type (CLOSED) — NOT BOOKED_BY_USER
            resolved_session_id=None,
            build_snapshot=False,
            do_capture_drift=False,
            emit_log=False,
        )
        if not adapter_result.accepted:
            return {
                "status": "error",
                "code": adapter_result.error_code or "MTM_SQUAREOFF_FAILED",
                "message": adapter_result.message or "PaperExecutionAdapter.close_strategy_trade failed",
            }

        lot_size = self._r._index_config.lot_size or 25
        logger.warning(
            f"MTM_SQUAREOFF | trade_id={trade_id} | label={strike_label.value} | "
            f"reason={reason_label} | exit_price={exit_price:.2f} | "
            f"realized_pnl={trade.realized_pnl:.2f} | banked={strike.banked:.2f}"
        )
        return {
            "status": "success",
            "data": {
                "trade_id": trade_id,
                "status": "CLOSED",
                "exit_price": round(exit_price, 2),
                "exit_time": now.isoformat(),
                "exit_reason": ExitReason.SQUARE_OFF.value,
                "realized_pnl": round(trade.realized_pnl or 0.0, 2),
                "lots": trade.lots,
                "lot_size": lot_size,
            },
        }

    async def _mtm_squareoff_scope(
        self,
        scope: str,
        reason: str,
        *,
        manual_single_exit_reason: str | None = None,
        manual_matching_exit_reason: str | None = None,
        log_event: str = "MTM_HALT_SQUAREOFF",
    ) -> dict[str, Any]:
        """Square off active PAPER trades for the given scope.

        Returns dict: strategy_closed, strategy_failed, manual_closed, manual_skipped, is_partial.
        Callers own all scope state mutations (halt_reason, last_squareoff_status, etc.).

        The three keyword-only labelling arguments exist so a NON-MTM caller (the
        operator's Square Off All) can reuse this machinery without stamping
        "MTM_*_HALT" onto trades that no MTM rule ever touched. Their defaults
        reproduce the previous hardcoded strings byte-for-byte, so every existing
        MTM caller — and every historical row it writes — is unchanged. The strategy
        branch needs no equivalent: it already records the honest
        ExitReason.SQUARE_OFF via _mtm_squareoff_strategy_single.

        Phase 4D: strategy square-off now goes through _mtm_squareoff_strategy_single,
        which uses ExitReason.SQUARE_OFF and the default CLOSED resolution. Previously
        this loop called book_trade(), which inherited Book's PAPER_BOOK reason and
        BOOKED_BY_USER resolution — misleading for an MTM-triggered close.
        """
        from db.manual_models import list_manual_trades as _list_from_db

        strategy_closed = strategy_failed = manual_closed = manual_skipped = 0
        _single_reason = manual_single_exit_reason or f"MTM_{scope.upper()}_HALT"
        _matching_reason = manual_matching_exit_reason or f"MTM_HALT_{reason}"

        if scope in ("account", "strategy"):
            active_ids = [
                t.trade_id
                for t in self._r.state.active_trades
                if getattr(t, "is_active", False)
                and (t.origin_type.value if hasattr(t.origin_type, "value") else str(t.origin_type)) == "SIGNAL"
            ]
            for trade_id in active_ids:
                result = await self._r._mtm_squareoff_strategy_single(trade_id, reason)
                if result.get("status") == "success":
                    strategy_closed += 1
                else:
                    strategy_failed += 1

        if scope in ("account", "manual"):
            from db.manual_models import close_manual_trade_by_id
            active_rows, _ = await _list_from_db(self._r.index_name)
            # MTM-FIX-1: SINGLE_LEG rows must be closed per-ID off their leg LTP;
            # STRADDLE/legacy rows keep the label+direction close path (deduped).
            seen: set[tuple[str, str]] = set()
            for trade in active_rows:
                instrument_type = (trade.get("instrument_type") or "STRADDLE").upper()

                if instrument_type == "SINGLE_LEG":
                    ltp = resolve_manual_ltp(self._r, trade)
                    if ltp is None:
                        manual_skipped += 1
                        logger.warning(
                            "MTM_HALT_MANUAL_SKIP | no_ltp | id=%s | label=%s | leg=%s | dir=%s",
                            trade.get("manual_trade_id"), trade["label"], trade.get("leg"), trade["direction"],
                        )
                        continue
                    now_iso = datetime.now(MARKET_TZ).isoformat()
                    status, _closed = await close_manual_trade_by_id(
                        trade["manual_trade_id"],
                        ltp,
                        now_iso,
                        _single_reason,
                    )
                    if status == "OK":
                        manual_closed += 1
                    else:
                        manual_skipped += 1
                        logger.warning(
                            "MTM_HALT_MANUAL_SKIP | close_failed=%s | id=%s | label=%s | leg=%s",
                            status, trade.get("manual_trade_id"), trade["label"], trade.get("leg"),
                        )
                    continue

                # STRADDLE / legacy — dedup by (label, direction) and close all matching.
                pair = (trade["label"], trade["direction"])
                if pair in seen:
                    continue
                seen.add(pair)
                ltp = resolve_manual_ltp(self._r, trade)
                if ltp is None:
                    manual_skipped += 1
                    logger.warning(
                        "MTM_HALT_MANUAL_SKIP | no_ltp | label=%s | dir=%s", trade["label"], trade["direction"]
                    )
                    continue
                # Phase 5C: manual MTM close now delegates to the PAPER adapter,
                # which calls the same db.manual_models.close_matching_manual_trades
                # helper. close-all-matching (label+direction), exit price (strike.close),
                # and exit reason (MTM_HALT_<reason>) are preserved exactly.
                adapter_result = await self._r.paper_execution_adapter.close_matching_manual_trades(
                    index=self._r.index_name,
                    label=trade["label"],
                    direction=trade["direction"],
                    exit_price=ltp,
                    exit_reason=_matching_reason,
                )
                closed = adapter_result.raw.get("closed_trades", [])
                manual_closed += len(closed)

        is_partial = strategy_failed > 0 or manual_skipped > 0
        logger.warning(
            "%s | index=%s | scope=%s | reason=%s | strategy_closed=%d | strategy_failed=%d"
            " | manual_closed=%d | manual_skipped=%d | partial=%s",
            log_event, self._r.index_name, scope, reason, strategy_closed, strategy_failed,
            manual_closed, manual_skipped, is_partial,
        )
        return {
            "strategy_closed": strategy_closed,
            "strategy_failed": strategy_failed,
            "manual_closed": manual_closed,
            "manual_skipped": manual_skipped,
            "is_partial": is_partial,
        }

    async def _evaluate_mtm(self) -> None:
        """Backend-owned MTM protection — called every tick after P&L update.

        Per-scope evaluation: strategy, manual, account each independent.
        Persists state to market_data KV only on change.
        """
        from db.manual_models import save_mtm_state

        self._r._mtm_eval_tick += 1
        if self._r._mtm_eval_tick == 1 or self._r._mtm_eval_tick % 30 == 0:
            await self._r._refresh_mtm_manual_cache()

        strategy_realized = float(getattr(self._r.state.account, "realized_pnl", 0.0) or 0.0)
        strategy_floating = float(getattr(self._r.state.account, "floating_pnl", 0.0) or 0.0)
        manual_floating = self._r._compute_manual_floating()

        strategy_mtm = round(strategy_realized + strategy_floating, 2)
        manual_mtm = round(self._r._mtm_manual_realized_cache + manual_floating, 2)
        account_mtm = round(strategy_mtm + manual_mtm, 2)

        scope_mtm_values = {"strategy": strategy_mtm, "manual": manual_mtm, "account": account_mtm}

        state = self._r._mtm_state
        state_changed = False

        for scope_name in ("strategy", "manual", "account"):
            scope_cfg = getattr(self._r.config.mtm, scope_name)
            if not scope_cfg.enabled:
                continue
            if self._r._mtm_halted.get(scope_name):
                continue

            scope_mtm = scope_mtm_values[scope_name]
            scope_state = state["scopes"][scope_name]

            # Strategy/manual: skip evaluation when no active positions.
            # Protection applies to active exposure only; prevents re-trigger after reset.
            # Account scope evaluates regardless (day kill switch based on cumulative MTM).
            if scope_name != "account":
                if scope_name == "strategy":
                    _has_active = any(
                        getattr(t, "is_active", False)
                        and (t.origin_type.value if hasattr(t.origin_type, "value") else str(t.origin_type)) == "SIGNAL"
                        for t in self._r.state.active_trades
                    )
                else:  # manual
                    _has_active = bool(self._r._mtm_manual_active_cache)
                if not _has_active:
                    continue

            price_reliable = self._r._check_price_reliable(scope_name)

            # Highest MTM — only increases
            if scope_mtm > scope_state["highest_mtm"]:
                scope_state["highest_mtm"] = scope_mtm
                state_changed = True

            # Target check (hard profit-take)
            if scope_cfg.mtm_target is not None and scope_mtm >= scope_cfg.mtm_target:
                if not scope_state.get("halted"):
                    logger.warning(
                        "MTM_TARGET_HIT | scope=%s | index=%s | mtm=%.2f | target=%.2f",
                        scope_name, self._r.index_name, scope_mtm, scope_cfg.mtm_target,
                    )
                    scope_state["halt_reason"] = f"MTM_TARGET_HIT_{scope_name.upper()}"
                    scope_state["halt_time"] = datetime.now(MARKET_TZ).isoformat()
                    state_changed = True
                    _sq = await self._r._mtm_squareoff_scope(scope_name, f"TARGET_{scope_name.upper()}")
                    if scope_name == "account":
                        # Account: day kill switch — block all future entries until reset
                        scope_state["halted"] = True
                        self._r._mtm_halted[scope_name] = True
                        if _sq["is_partial"]:
                            scope_state["halt_reason"] = f"MTM_PARTIAL_SQUAREOFF_TARGET_{scope_name.upper()}"
                    else:
                        # Strategy/manual: position protection only — squareoff then reset,
                        # does NOT block future entries for this scope
                        scope_state["halted"] = False
                        scope_state["highest_mtm"] = 0.0
                        scope_state["active_stop"] = None
                        scope_state["last_trigger_reason"] = f"MTM_TARGET_HIT_{scope_name.upper()}"
                        scope_state["last_trigger_time"] = scope_state["halt_time"]
                        if _sq["is_partial"]:
                            _sq_err = (
                                f"strategy_failed={_sq['strategy_failed']}"
                                if scope_name == "strategy"
                                else f"manual_skipped={_sq['manual_skipped']}"
                            )
                            scope_state["last_squareoff_status"] = "PARTIAL_FAILED"
                            scope_state["last_squareoff_error"] = _sq_err
                            logger.error(
                                "MTM_SQUAREOFF_PARTIAL | scope=%s | index=%s | %s",
                                scope_name, self._r.index_name, _sq_err,
                            )
                        else:
                            scope_state["last_squareoff_status"] = "SUCCESS"
                            scope_state["last_squareoff_error"] = None
                continue

            # Trailing stop
            tr = scope_cfg.trail_trigger
            jmp = scope_cfg.trail_jump
            if tr is not None and tr > 0 and jmp is not None and jmp > 0:
                steps_crossed = int(math.floor(scope_state["highest_mtm"] / tr))
                new_stop = round((scope_cfg.mtm_sl or 0.0) + steps_crossed * jmp, 2)
                existing = scope_state.get("active_stop")
                active_stop = new_stop if existing is None else max(existing, new_stop)
                if scope_state.get("active_stop") != active_stop:
                    scope_state["active_stop"] = active_stop
                    state_changed = True

                if not price_reliable:
                    if scope_name == "account":
                        # Account: unreliable price with active trailing stop — block entries
                        if not scope_state.get("halted"):
                            scope_state["halted"] = True
                            scope_state["halt_reason"] = f"MTM_UNRELIABLE_ACTIVE_PRICE_{scope_name.upper()}"
                            scope_state["halt_time"] = datetime.now(MARKET_TZ).isoformat()
                            state_changed = True
                            self._r._mtm_halted[scope_name] = True
                            logger.warning(
                                "MTM_UNRELIABLE_PRICE_BLOCK | scope=%s | index=%s | mtm=%.2f | entries blocked",
                                scope_name, self._r.index_name, scope_mtm,
                            )
                    # Strategy/manual: unreliable price — skip trail evaluation this tick, retry next tick
                elif scope_mtm <= active_stop:
                    logger.warning(
                        "MTM_HALT | scope=%s | index=%s | mtm=%.2f | stop=%.2f | peak=%.2f",
                        scope_name, self._r.index_name, scope_mtm, active_stop, scope_state["highest_mtm"],
                    )
                    scope_state["halt_reason"] = f"MTM_STOP_HIT_{scope_name.upper()}"
                    scope_state["halt_time"] = datetime.now(MARKET_TZ).isoformat()
                    state_changed = True
                    _sq = await self._r._mtm_squareoff_scope(scope_name, f"TRAIL_STOP_{scope_name.upper()}")
                    if scope_name == "account":
                        # Account: day kill switch — block all future entries until reset
                        scope_state["halted"] = True
                        self._r._mtm_halted[scope_name] = True
                        if _sq["is_partial"]:
                            scope_state["halt_reason"] = f"MTM_PARTIAL_SQUAREOFF_TRAIL_STOP_{scope_name.upper()}"
                    else:
                        # Strategy/manual: position protection only — squareoff then reset,
                        # does NOT block future entries for this scope
                        scope_state["halted"] = False
                        scope_state["highest_mtm"] = 0.0
                        scope_state["active_stop"] = None
                        scope_state["last_trigger_reason"] = f"MTM_STOP_HIT_{scope_name.upper()}"
                        scope_state["last_trigger_time"] = scope_state["halt_time"]
                        if _sq["is_partial"]:
                            _sq_err = (
                                f"strategy_failed={_sq['strategy_failed']}"
                                if scope_name == "strategy"
                                else f"manual_skipped={_sq['manual_skipped']}"
                            )
                            scope_state["last_squareoff_status"] = "PARTIAL_FAILED"
                            scope_state["last_squareoff_error"] = _sq_err
                            logger.error(
                                "MTM_SQUAREOFF_PARTIAL | scope=%s | index=%s | %s",
                                scope_name, self._r.index_name, _sq_err,
                            )
                        else:
                            scope_state["last_squareoff_status"] = "SUCCESS"
                            scope_state["last_squareoff_error"] = None

        if state_changed:
            state["session_date"] = datetime.now(MARKET_TZ).strftime("%Y-%m-%d")
            await save_mtm_state(self._r.index_name, state)

