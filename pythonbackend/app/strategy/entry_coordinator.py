"""
EntryCoordinator — Entry coordination: takes an entry DECISION already made by the engines and
routes it through ExecutionService (the single execution boundary). Owns no
entry CONDITIONS — those stay in entry_engine (frozen).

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
from datetime import datetime
from typing import Any

from app.models.market_model import is_trading_session
from app.strategy.runner_policy import is_label_allowed_for_direction
from app.strategy.signal_engine import BarData, SignalResult
from app.strategy.types import StrikeLabel, TradeDirection, TradeSource
from app.strategy.utils import MARKET_TZ

logger = logging.getLogger("app.strategy.strategy_runner")


class EntryCoordinator:
    """Stateless logic owner over a StrategyRunner (``self._r``)."""

    def __init__(self, runner: Any) -> None:
        self._r = runner

    async def _rollback_entry_strike(
        self, label: StrikeLabel, strike: Any, is_long: bool
    ) -> None:
        """Reset an over-eagerly mutated StrikeState back to flat + persist the cleared
        state. This is the SAME rollback the adapter-rejection path has always run,
        extracted VERBATIM (reset fields + the 2026-07-14 persist-the-cleared-state
        fix) so it can be reused by BOTH the rejection path and the A3 exception-safety
        guard. No new rollback logic; behavior byte-identical to the original inline
        rejection rollback. Only ever runs on the reject/exception paths — never on the
        happy path — so it does not affect replay parity of accepted entries."""
        strike.active_option_type = "STR"   # Fix B: back to flat/straddle default
        if is_long:
            strike.lSigLong = 0
            strike.epLong = None
            strike.is_long = False
            strike.cnt_long -= 1
        else:
            strike.lSig = 0
            strike.ep = None
            strike.is_long = False
            strike.cnt_short -= 1
        # 2026-07-14 P0 — PERSIST the rollback immediately. The in-memory reset above is
        # not enough: strike_state is also written by the candle loop, so a snapshot
        # taken while the (now-rejected) entry was in flight can carry lSig=-1. A later
        # CRASH_RECOVERY then rehydrates a position that never existed. Writing the
        # cleared state here closes that window. Best-effort: a persistence failure must
        # not break the reject/exception path (the execution-boundary guard is backstop).
        try:
            from datetime import datetime as _dt
            from db.models import save_strike_state
            from app.strategy.utils import MARKET_TZ as _TZ
            await save_strike_state(
                strike.strike_price, strike.to_dict(),
                _dt.now(_TZ).strftime("%Y-%m-%d"),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                f"ENTRY_ROLLBACK_PERSIST_FAILED | strike={label.value} | "
                f"{type(exc).__name__}: {exc}"
            )

    async def _execute_entry(
        self,
        label: StrikeLabel,
        signal: SignalResult,
        source: TradeSource,
        current_time: datetime,
        bar: BarData,
        override_entry_price: float | None = None,
        is_forced_entry: bool = False,
        opening_mode: str | None = None,
        opening_trade_price: float | None = None,
    ) -> None:
        """Canonical entry execution logic.

        Opening Trade Mode (docs/IMPL_PLAN_OPENING_TRADE_MODE.md) — ``opening_mode``
        is non-None ONLY for the ignore_logic opening entry (candle reason
        ``*_entry_ignore_logic`` or the tick forced path). It selects the TRADE
        instrument (STR/CE/PE), the trade row's entry price, AND (Fix B) the risk
        anchors strike.ep / epLong / hh, which are leg-anchored for CE_ONLY /
        PE_ONLY so fixed SL, target and TSL measure the instrument actually held.
        SUPERSEDES audit v2.1 §9 Option A, which kept the anchors on the combined
        synthetic: that paired a leg-priced position with combined-series stops,
        which can fire in the wrong direction (a PE-only long is short-delta while
        the straddle is ~delta-neutral). Structure break, panic, smart-guard and
        signal exits are NOT risk controls and still read the combined synthetic
        close. STR is unchanged in every respect. ``opening_trade_price`` carries the
        exact captured leg LTP from the tick forced path; when absent the leg
        price resolves from strike state. BOTH/None → byte-identical behavior.

        LIVE-21 — ``is_forced_entry`` (default False) is passed through to
        ExecutionService.execute_entry so the LIVE readiness gate can relax ONLY the
        day_open_ok fact for a forced 09:15 timed entry. Signal/backfill callers omit
        it → default False → behavior byte-identical. It does not alter any strike-state
        mutation, entry price, or trade metadata below."""
        # --- Hard Execution Guard ---
        # Runtime config scope sync guard (fail closed). One cached-boolean read —
        # validated only at start / hot reload, never recomputed here. Blocks ALL
        # entries (normal, ignore-logic, forced, backfill) when runtime scope drifted
        # from saved scope, so an S3-only saved scope cannot produce an S2 trade.
        if not self._r._runtime_config_scope_valid:
            logger.error(
                f"EXECUTION_BLOCKED | reason=RUNTIME_CONFIG_SCOPE_MISMATCH | "
                f"action=DROP_TRADE | strike={label.value} | "
                f"time={current_time.strftime('%H:%M:%S')} IST"
            )
            return

        if not is_trading_session(current_time):
            logger.error(
                f"EXECUTION_BLOCKED | reason=OUTSIDE_TRADING_SESSION | "
                f"action=DROP_TRADE | strike={label.value} | "
                f"weekday={current_time.strftime('%A')} | "
                f"time={current_time.strftime('%H:%M:%S')} IST"
            )
            return

        strike = self._r.strikes[label]
        is_long = signal.buy
        effective_price = override_entry_price if override_entry_price is not None else strike.close

        # ── Opening Trade Mode: resolve the TRADE instrument + settlement price ──
        # trade_entry_price prices the trade row AND (Fix B) seeds the risk anchors
        # ep/epLong/hh below. For STR it IS effective_price, so nothing moves.
        from app.strategy.config import opening_option_type
        from app.strategy.leg_pricing import resolve_trade_price
        from app.strategy.types import OptionType
        opt_type = opening_option_type(opening_mode) if opening_mode else OptionType.STR
        if opt_type is OptionType.STR:
            trade_entry_price = effective_price
        else:
            trade_entry_price = (
                opening_trade_price
                if opening_trade_price is not None
                else resolve_trade_price(strike, opt_type)
            )
            if trade_entry_price is None or trade_entry_price <= 0:
                # Fail-closed BEFORE any strike-state mutation: no trade, no rollback
                # needed. forced_entry_used latch semantics inherited from callers
                # (audit v2.1 R2 note — consumption on gate-fire is existing behavior).
                logger.error(
                    f"EXECUTION_BLOCKED | reason=LEG_PRICE_UNAVAILABLE | "
                    f"action=DROP_TRADE | strike={label.value} | "
                    f"openingMode={opening_mode} | optionType={opt_type.value} | "
                    f"time={current_time.strftime('%H:%M:%S')} IST"
                )
                return

        # ── P0 generic strategy-scope guard (final, authoritative, label-agnostic) ──
        # Last gate before ANY strike-state mutation or DB trade creation. Catches
        # every entry path (signal, forced/timed/ignore, backfill, direct) so a label
        # outside its direction's selected scope can never create a trade — even if an
        # upstream check is missed. Does not mutate state and does not create a trade.
        _scope_allowed, _configured_scope = is_label_allowed_for_direction(
            label.value, is_long, self._r.config
        )
        if not _scope_allowed:
            logger.warning(
                f"STRATEGY_SCOPE_BLOCKED | index={self._r.index_name} | strike={label.value} | "
                f"direction={'LONG' if is_long else 'SHORT'} | configuredScope={_configured_scope} | "
                f"sourcePath={getattr(source, 'value', source)} | "
                f"time={current_time.strftime('%H:%M:%S')} IST"
            )
            return

        # ── Fix B: risk anchors follow the instrument actually held ─────────────
        # trade_entry_price IS effective_price for STR, so straddle behavior is
        # byte-identical; for CE_ONLY/PE_ONLY it is the leg price, and the risk
        # controls (fixed SL / target / TSL) now measure that same leg's series.
        # This also makes live state agree with restart rehydration, which already
        # seeds ep/epLong from the leg-priced trade row (recovery_service).
        # Structure break / panic / smart-guard / signal exits are unaffected —
        # they read the combined synthetic close, not these anchors.
        strike.active_option_type = opt_type.value
        if is_long:
            strike.lSigLong = 2
            strike.epLong = trade_entry_price
            strike.et = current_time
            strike.trig = "BUY-V"
            strike.hh = trade_entry_price
            strike.is_long = True
            strike.cnt_long += 1
        else:
            strike.lSig = -1
            strike.ep = trade_entry_price
            strike.et = current_time
            strike.trig = signal.trig
            strike.is_long = False
            strike.sl_safe = False
            strike.ll = None
            strike.cnt_short += 1

        # ── A3 exception-safety guard (owned region only) ────────────────────────
        # The StrikeState mutation ABOVE is pure assignment (cannot raise). The entry-
        # metadata calc BELOW is the only fallible step in the region _execute_entry
        # OWNS — i.e. BEFORE ownership transfers to the adapter at the execute_entry()
        # await further down. If it raises, active_trades is provably untouched (the
        # adapter has not run), so reset the strike to flat + persist via the SAME
        # rollback used for adapter rejection, then re-raise so the failure surfaces
        # loudly (the dispatch loop logs + continues). Happy path is byte-identical —
        # the try is inert when nothing raises. NOTE the ownership boundary: once
        # execute_entry() returns accepted=True, persistence has already committed
        # (record_trade_entry → active_trades.append @ trade_state.py:119 + save_trade
        # @ :126) and rollback must NEVER run — which is exactly why the adapter call
        # is OUTSIDE this try.
        try:
            mode_str = self._r._calc_mode_str(strike.indicators)
            if is_forced_entry:
                # Persistence metadata ONLY (prev_regime column + entry_snapshot_json
                # prevRegime/tType) — never read back into strategy or execution logic.
                # A forced 09:15 entry fires before day_open exists; deriving regime /
                # trade-type from day_open=0 would persist semantically wrong values,
                # so store an explicit marker instead. Does not gate, price, or time
                # the entry — execute_entry receives the same kwargs shape.
                regime_str = "FORCED_ENTRY"
                t_type = "FORCED_ENTRY"
            else:
                ce_gain = strike.ce_close - (strike.ce_day_open or 0)
                pe_gain = strike.pe_close - (strike.pe_day_open or 0)
                regime_str = self._r._calc_regime_str(strike.close, strike.day_open or 0, ce_gain, pe_gain)
                t_type = self._r._calc_trade_type(strike.close, strike.day_open or 0, ce_gain, pe_gain, mode_str, strike.indicators.chop or 0)
        except Exception:
            await self._rollback_entry_strike(label, strike, is_long)
            raise

        # ── Phase 4A — PAPER strategy entry persistence behind the adapter boundary ──
        # The runner has DECIDED the entry above (signal, gates, strike-state set,
        # effective_price). The adapter only OWNS HOW the PAPER trade is created and
        # persisted (create_trade + entry_snapshot_json + record_trade_entry +
        # current_trade_id + log). Behavior is byte-identical to the previous inline
        # block — same trade_id format, same DB row shape, same API/UI contract.
        adapter_result = await self._r.execution_service.execute_entry(
            label=label,
            direction=TradeDirection.LONG if is_long else TradeDirection.SHORT,
            signal=signal,
            source=source,
            current_time=current_time,
            effective_price=trade_entry_price,
            bar=bar,
            regime_str=regime_str,
            mode_str=mode_str,
            t_type=t_type,
            is_forced_entry=is_forced_entry,
            option_type=opt_type,
        )
        if not adapter_result.accepted:
            # Same Guard-B rollback semantics as before. Reset strike state to allow
            # future attempts if the session becomes valid (or the adapter recovers).
            # The reset+persist was extracted VERBATIM to _rollback_entry_strike (A3) so
            # the exception-safety guard above reuses the identical rollback — no new
            # rollback path, behavior byte-identical to the prior inline block.
            logger.warning(
                f"ENTRY_REJECTED_BY_ADAPTER | strike={label.value} | "
                f"code={adapter_result.error_code} | reason={adapter_result.message}"
            )
            await self._rollback_entry_strike(label, strike, is_long)
            return

        # ── LIVE-5E shadow dry-run (NO-SEND; disabled by default) ──────────────
        # Runs AFTER the PAPER trade is created/persisted. Never sends an order,
        # never affects this PAPER entry, never raises (helper is fully guarded;
        # outer try is belt-and-suspenders). No-op when the flag is off.
        try:
            from app.strategy.live_shadow import shadow_strategy_entry
            await shadow_strategy_entry(self._r, label, strike, is_long, current_time)
        except Exception as _shadow_exc:
            logger.warning(f"ZERODHA_SHADOW_DRY_RUN_FAILED | reason={_shadow_exc} | strike={label.value} | entry")

    def _entry_blocked_by_time_exit(
        self, direction: str, now: datetime
    ) -> tuple[bool, str]:
        """Server-side trade-lifecycle safety guard (deliberate Pine-parity deviation,
        acceptance-layer only — entry_engine stays pure Pine).

        Blocks a NEW entry for ``direction`` ("SHORT"/"LONG") when either:
          1. TIME_EXIT has already fired for this direction this session
             (re-entry lock), or
          2. current IST market time is at/after the configured time-exit cutoff
             (strict ``>=``; only when time exit is enabled for that direction).

        Returns (blocked, reason). reason is "" when not blocked.
        """
        direction = direction.upper()
        if direction in self._r._time_exit_fired:
            return True, "ENTRY_BLOCKED_AFTER_TIME_EXIT_FIRED"
        cfg = self._r.config.short if direction == "SHORT" else self._r.config.long
        if not cfg.time_exit_enabled:
            return False, ""
        ist = now.astimezone(MARKET_TZ) if now.tzinfo else now
        now_min = ist.hour * 60 + ist.minute
        cutoff_min = cfg.time_exit_hour * 60 + cfg.time_exit_minute
        if now_min >= cutoff_min:
            return True, "ENTRY_BLOCKED_AFTER_TIME_EXIT_CUTOFF"
        return False, ""

