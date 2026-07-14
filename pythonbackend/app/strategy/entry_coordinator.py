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

    async def _execute_entry(
        self,
        label: StrikeLabel,
        signal: SignalResult,
        source: TradeSource,
        current_time: datetime,
        bar: BarData,
        override_entry_price: float | None = None,
        is_forced_entry: bool = False,
    ) -> None:
        """Canonical entry execution logic.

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

        if is_long:
            strike.lSigLong = 2
            strike.epLong = effective_price
            strike.et = current_time
            strike.trig = "BUY-V"
            strike.hh = effective_price
            strike.is_long = True
            strike.cnt_long += 1
        else:
            strike.lSig = -1
            strike.ep = effective_price
            strike.et = current_time
            strike.trig = signal.trig
            strike.is_long = False
            strike.sl_safe = False
            strike.ll = None
            strike.cnt_short += 1

        # Calculate entry metadata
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
            effective_price=effective_price,
            bar=bar,
            regime_str=regime_str,
            mode_str=mode_str,
            t_type=t_type,
            is_forced_entry=is_forced_entry,
        )
        if not adapter_result.accepted:
            # Same Guard-B rollback semantics as before. Reset strike state to allow
            # future attempts if the session becomes valid (or the adapter recovers).
            logger.warning(
                f"ENTRY_REJECTED_BY_ADAPTER | strike={label.value} | "
                f"code={adapter_result.error_code} | reason={adapter_result.message}"
            )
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
            # 2026-07-14 P0 — PERSIST the rollback immediately. The in-memory reset
            # above is not enough: strike_state is also written by the candle loop,
            # so a snapshot taken while the (now-rejected) entry was in flight can
            # carry lSig=-1. A later CRASH_RECOVERY then rehydrates a position that
            # never existed — which is exactly how the 14:30 phantom time-exit fired
            # real BUY orders on 2026-07-14. Writing the cleared state here closes
            # that window. Best-effort: a persistence failure must not break the
            # rejection path (the execution-boundary guard is the backstop).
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

