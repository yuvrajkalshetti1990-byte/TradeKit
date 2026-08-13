"""
RecoveryService — single owner of restart recovery and state restoration
(architecture modernization Phase 6; ARCHITECTURE.md invariant I7).

Owns: CLEAN_START vs CRASH_RECOVERY classification, P&L seeding (account-level
and per-strike banked — Sessions 13/14/17 semantics), POSITION REHYDRATION
(lSig / banked / active_trades restore), roc/chop buffer restoration, and
orphan/active-trade reconciliation on recovery.

FROZEN-BLOCK NOTICE (CLAUDE.md §16a): the *position rehydration* block inside
_sync_strike_state_from_db is frozen. It was moved here VERBATIM — zero
statement changes beyond the mechanical ``self.`` -> ``self._r.`` substitution
applied to the whole file. Do not modify it without explicit user instruction.

Extraction contract (behavior-preserving): bodies verbatim; recovery STATE
stays on the runner/StrikeState; runner keeps thin delegates; logger name kept
as app.strategy.strategy_runner so REHYDRATION*/CLEAN_START/CRASH_RECOVERY log
lines are byte-identical. LIVE startup reconciliation (LIVE-13) is NOT here —
it lives in main.py's lifespan by design (structural containment).
"""

from __future__ import annotations

import logging
import math
from typing import Any

from app.strategy.strike_state import StrikeState
from app.strategy.trade_state import TradeState
from app.strategy.types import StrikeLabel

logger = logging.getLogger("app.strategy.strategy_runner")


class RecoveryService:
    """Stateless logic owner over a StrategyRunner (``self._r``)."""

    def __init__(self, runner: Any) -> None:
        self._r = runner

    def _seed_strike_session_state(self, today_trades: list[dict], reason: str) -> None:
        """Seed per-strike cnt_short / cnt_long / banked / forced_entry_used from today's
        LIVE trades. Idempotent: resets the four fields first, so it is safe to call at
        startup AND again after a hot reload rebuilds every StrikeState.

        Keyed by STRIKE PRICE, not by label. A config save can re-point labels at
        different strikes — 2026-08-11 production shifted the whole ladder 100 points, so
        the trade recorded under label S2 (24500) belonged to what is now S3. The limit
        these counters enforce is "max trades on this STRIKE", so the price is the
        identity; label matching would attribute a trade to the wrong instrument.

        DB does not expose FORCED_TICK as a top-level field; any same-direction trade
        today with ignore_logic enabled conservatively consumes the bypass (unchanged
        semantics, carried over from the CLEAN_START seeding this replaces).
        """
        lot_size = self._r._index_config.lot_size or 25
        for strike in self._r.strikes.values():
            strike.cnt_short = 0
            strike.cnt_long = 0
            strike.banked = 0.0
            strike.forced_entry_used = False
            if strike.strike_price <= 0:
                continue
            for t in today_trades:
                if abs(float(t.get("strike_price") or 0.0) - strike.strike_price) > 0.01:
                    continue
                if t.get("direction") == "SHORT":
                    strike.cnt_short += 1
                    if self._r.config.short.ignore_logic:
                        strike.forced_entry_used = True
                else:
                    strike.cnt_long += 1
                    if self._r.config.long.ignore_logic:
                        strike.forced_entry_used = True
                if t.get("status") == "CLOSED":
                    strike.banked += (t.get("realized_pnl") or 0.0) / ((t.get("lots") or 1) * lot_size)
        logger.info(
            f"PER_STRIKE_SESSION_SEEDED | reason={reason} | "
            + ", ".join(
                f"{lbl.value}@{s.strike_price:.0f}=S{s.cnt_short}/L{s.cnt_long}/"
                f"banked={s.banked:.2f}/forced={s.forced_entry_used}"
                for lbl, s in self._r.strikes.items()
            )
        )

    async def reseed_strike_session_state(self, reason: str) -> None:
        """Load today's LIVE trades and re-seed per-strike session state.

        Called by hot_reload_config(), which replaces every StrikeState with a fresh
        object. Without this the max-trades limit (leg-wide or per-strike) restarts from
        zero on every mid-session config save — 2026-08-11 production: S2/S4 configured
        shortMaxTrades=2 took a 3rd trade because the 09:33:55 save wiped the count of
        the 09:15 entry. Also restores banked (per-strike Total PTS) and the
        forced_entry_used one-shot.
        """
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from db.models import load_trade_history

        today_str = datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y-%m-%d")
        all_db_trades = await load_trade_history(limit=500)
        today_trades = [
            t for t in all_db_trades
            if t["index_name"] == self._r.index_name
            and str(t["entry_time"]).startswith(today_str)
            and t["source"] == "LIVE"
        ]
        self._seed_strike_session_state(today_trades, reason=reason)

    async def _sync_strike_state_from_db(self) -> None:
        """
        Seeds daily/account P&L from today's closed DB trades on every startup.
        On CRASH_RECOVERY also restores active positions (lSig, banked, etc.) to
        ensure strike.has_short / strike.has_long match DB truth.
        """
        try:
            from db.models import load_active_trades, load_trade_history
            from zoneinfo import ZoneInfo
            from datetime import datetime

            IST = ZoneInfo("Asia/Kolkata")
            today_str = datetime.now(IST).strftime("%Y-%m-%d")

            logger.info(f"SYNCHRONIZING StrikeState from DB for {self._r.index_name} on {today_str}...")

            # Always: load today's trades and seed daily/account P&L (CLEAN_START + CRASH_RECOVERY).
            # _process_bar never back-fills historical realized P&L, so this is the only opportunity.
            all_db_trades = await load_trade_history(limit=500)
            today_trades = [
                t for t in all_db_trades
                if t["index_name"] == self._r.index_name
                and str(t["entry_time"]).startswith(today_str)
                and t["source"] == "LIVE"
            ]
            closed_today = [t for t in today_trades if t["status"] == "CLOSED"]
            total_realized = sum(t.get("realized_pnl") or 0.0 for t in closed_today)
            self._r.state.daily.realized_pnl = total_realized
            self._r.state.account.realized_pnl = total_realized
            self._r.state.daily.date = today_str
            self._r.state.daily.short_trades = sum(1 for t in today_trades if t.get("direction") == "SHORT")
            self._r.state.daily.long_trades = sum(1 for t in today_trades if t.get("direction") != "SHORT")
            logger.info(
                f"REHYDRATION PNL SEEDED: realized={total_realized:.2f} | "
                f"shorts={self._r.state.daily.short_trades} | longs={self._r.state.daily.long_trades}"
            )

            # Seed per-strike counters + banked + forced_entry_used from today's LIVE trades
            # (CLEAN_START + CRASH_RECOVERY). For CRASH_RECOVERY this is overwritten by the
            # per-strike rehydration block below. Supersedes the Session-17 label-keyed
            # banked-only loop — see _seed_strike_session_state() for why it is price-keyed.
            self._seed_strike_session_state(today_trades, reason="STARTUP")

            # Restore MTM halt state for today's session (both CLEAN_START + CRASH_RECOVERY)
            from db.manual_models import load_mtm_state as _load_mtm_state
            _mtm = await _load_mtm_state(self._r.index_name)
            self._r._mtm_state = _mtm
            _restored_scopes = []
            for _scope_name in ("account", "strategy", "manual"):
                _scope_state = _mtm.get("scopes", {}).get(_scope_name, {})
                if _scope_state.get("halted"):
                    self._r._mtm_halted[_scope_name] = True
                    _restored_scopes.append(f"{_scope_name}:{_scope_state.get('halt_reason', 'HALTED')}")
            if _restored_scopes:
                logger.warning(
                    "MTM_HALT_RESTORED | index=%s | scopes=%s", self._r.index_name, ", ".join(_restored_scopes)
                )

            # LIVE-23: restore persisted day-open anchors on EVERY startup (CLEAN_START +
            # CRASH_RECOVERY). DayOpenService persists a confirmed day_open immediately at
            # acquisition (~09:15), so a restart inside the 09:15–09:18 window must restore
            # it here instead of re-waiting for the 09:18 bar. This restores day_open*
            # METADATA ONLY — position rehydration below remains CRASH_RECOVERY-only.
            from db.models import load_strike_state_json as _load_ss_json
            for _do_label, _do_strike in self._r.strikes.items():
                _do_meta = await _load_ss_json(_do_strike.strike_price, today_str)
                if not _do_meta:
                    continue
                _do_rehydrated = StrikeState.from_dict(_do_meta)
                if _do_rehydrated.day_open:
                    _do_strike.day_open = _do_rehydrated.day_open
                    _do_strike.ce_day_open = _do_rehydrated.ce_day_open
                    _do_strike.pe_day_open = _do_rehydrated.pe_day_open
                    _do_strike.day_open_source = _do_rehydrated.day_open_source
                    _do_strike.day_open_timestamp = _do_rehydrated.day_open_timestamp
                    _do_strike.day_open_confirmed = _do_rehydrated.day_open_confirmed
                    _do_strike.day_open_mismatch = _do_rehydrated.day_open_mismatch
                    logger.info(
                        f"DAY_OPEN_RESTORED | strike={_do_label.value} | "
                        f"day_open={_do_strike.day_open} | source={_do_strike.day_open_source} | "
                        f"confirmed={_do_strike.day_open_confirmed}"
                    )

            # CLEAN_START: skip position rehydration — no active positions to restore.
            # Counters / banked / forced_entry_used were seeded above by
            # _seed_strike_session_state() for both startup classifications.
            if getattr(self._r, "startup_classification", "CLEAN_START") != "CRASH_RECOVERY":
                logger.info("CLEAN_START: position rehydration skipped.")
                return

            # 1. Load active trades for rehydration (Strict current-date filtering)
            active_trades = await load_active_trades(self._r.config.index.value, today_str)
            self._r.state.active_trades = active_trades
            
            # Map active trades by strike for easy lookup
            db_active_by_strike: dict[StrikeLabel, list[TradeState]] = {}
            for t in active_trades:
                db_active_by_strike.setdefault(t.strike_label, []).append(t)

            from db.models import load_strike_state_json
            for label, strike in self._r.strikes.items():
                # 0. Rehydrate metadata (day_open, recursive primitives).
                # Pass today_str: load returns None if the persisted row is from a prior day.
                strike_meta = await load_strike_state_json(strike.strike_price, today_str)
                if not strike_meta:
                    logger.info(
                        f"CRASH_RECOVERY [{label.value}]: No same-day state in DB — starting clean for {today_str}."
                    )
                if strike_meta:
                    rehydrated = StrikeState.from_dict(strike_meta)
                    # Restore forced_entry_used: prevents second forced entry after crash
                    if rehydrated.forced_entry_used:
                        strike.forced_entry_used = True
                        logger.info(
                            f"CRASH_RECOVERY [{label.value}]: forced_entry_used=True restored from DB."
                        )
                    # TIER 3 RECOVERY (session anchors / day_open): moved to the LIVE-23
                    # block above the CLEAN_START guard so it runs on EVERY startup.

                    if rehydrated.indicators.recursive_state.rsi_avg_gain:
                        strike.indicators = rehydrated.indicators
                        logger.info(f"RECURSIVE_STATE_RECOVERED [{label.value}]: Indicators rehydrated from DB.")
                        # Only rebuild roc/chop buffers if they are absent from the persisted state.
                        # If they are present, use them directly — they are accurate crash-recovery state.
                        rec = strike.indicators.recursive_state
                        _roc_missing = not rec.roc_buffer
                        _chop_missing = not rec.chop_buffer
                        if _roc_missing or _chop_missing:
                            label_buf = self._r._strike_buffers.get(label)
                            if label_buf:
                                from app.strategy.incremental_engine import bootstrap_from_series as _bs
                                _fresh = _bs(
                                    label_buf,
                                    ema_length=self._r.config.visuals.ema_period,
                                    vwma_length=self._r.config.visuals.vwma_length,
                                )
                                if _roc_missing:
                                    strike.indicators.roc = _fresh.roc
                                    rec.roc_buffer = _fresh.recursive_state.roc_buffer
                                if _chop_missing:
                                    strike.indicators.chop = _fresh.chop
                                    rec.chop_buffer = _fresh.recursive_state.chop_buffer
                                logger.info(
                                    f"BUFFER_FALLBACK_REBUILT [{label.value}]: "
                                    f"roc_rebuilt={_roc_missing} chop_rebuilt={_chop_missing}"
                                )
                        else:
                            logger.info(
                                f"BUFFER_PRESERVED [{label.value}]: "
                                f"roc_buf={len(rec.roc_buffer)} chop_buf={len(rec.chop_buffer)} from DB."
                            )
                        
                        from db.models import save_operational_event
                        await save_operational_event(
                            event_type="CRASH_RECOVERY",
                            index_name=self._r.config.index.value,
                            strike_label=label.value,
                            message="Successful state rehydration from DB"
                        )

                # 1. Get all today's trades for THIS strike
                strike_label_val = label.value
                strike_trades = [t for t in today_trades if t["strike_label"] == strike_label_val]
                
                # Reset strike's daily counters before rehydrating
                strike.banked = 0.0
                strike.cnt_short = 0
                strike.cnt_long = 0
                strike.xt = None
                strike.forced_entry_used = False
                
                # Rehydrate banked, counts and last exit time from today's trades
                for t_dict in strike_trades:
                    is_closed = t_dict["status"] == "CLOSED"
                    is_short = t_dict["direction"] == "SHORT"
                    
                    if is_short:
                        strike.cnt_short += 1
                    else:
                        strike.cnt_long += 1
                        
                    if is_closed:
                        # Reconstruct points from realized_pnl
                        lots = t_dict["lots"] or 1
                        lot_size = self._r._index_config.lot_size or 25
                        pnl_rupees = t_dict["realized_pnl"] or 0.0
                        points = pnl_rupees / (lots * lot_size)
                        strike.banked += points
                        
                        # Last exit time
                        exit_t = None
                        if t_dict["exit_time"]:
                            try:
                                exit_t = datetime.fromisoformat(t_dict["exit_time"])
                            except Exception:
                                pass
                        if exit_t and (not strike.xt or exit_t > strike.xt):
                            strike.xt = exit_t

                # Safety fallback: infer forced_entry_used from trade counts when
                # the DB JSON row predates this field (first deploy) or is absent.
                if not strike.forced_entry_used:
                    if self._r.config.short.ignore_logic and strike.cnt_short > 0:
                        strike.forced_entry_used = True
                        logger.warning(
                            f"CRASH_RECOVERY [{label.value}]: forced_entry_used=True inferred "
                            f"from cnt_short={strike.cnt_short} (ignore_logic=True, no JSON field)."
                        )
                    elif self._r.config.long.ignore_logic and strike.cnt_long > 0:
                        strike.forced_entry_used = True
                        logger.warning(
                            f"CRASH_RECOVERY [{label.value}]: forced_entry_used=True inferred "
                            f"from cnt_long={strike.cnt_long} (ignore_logic=True, no JSON field)."
                        )

                # Now rehydrate ACTIVE trade state (lSig, ep, etc.)
                strike_active_trades = db_active_by_strike.get(label, [])

                if not strike_active_trades:
                    # If we have no active DB trade but memory thinks we do, force flat
                    if strike.lSig != 0 or strike.lSigLong != 0:
                        logger.critical(
                            f"CRITICAL_STATE_MISMATCH [{label.value}]: "
                            f"No active DB trade but lSig={strike.lSig} lSigLong={strike.lSigLong}. Forcing flat."
                        )
                        strike.lSig = 0
                        strike.lSigLong = 0
                        strike.ep = None
                        strike.epLong = None
                        strike.active_option_type = "STR"   # Fix B: forced flat
                    continue

                # Use most recent active trade if multiple found
                db_trade = sorted(strike_active_trades, key=lambda t: t.entry_time or datetime.min.replace(tzinfo=IST), reverse=True)[0]

                # Fix B — restore the risk-series selector BEFORE the anchors. ep /
                # epLong are seeded from db_trade.entry_price, which is already the
                # LEG price for a CE_ONLY/PE_ONLY trade; without this the resolver
                # would fall back to STR and compare a leg ep against combined H/L.
                # Pre-Fix-B rows and every straddle trade -> "STR" (unchanged).
                strike.active_option_type = getattr(
                    db_trade.option_type, "value", db_trade.option_type) or "STR"
                if db_trade.is_short:
                    strike.lSig = -1
                    strike.lSigLong = 0
                    strike.ep = db_trade.entry_price
                    strike.et = db_trade.entry_time
                    strike.is_long = False
                    strike.sl_safe = db_trade.sl_safe
                    strike.trailing_sl_active = db_trade.trailing_sl_active
                    if db_trade.trailing_sl_active and db_trade.trailing_sl_level:
                        strike.ll = db_trade.trailing_sl_level
                    else:
                        strike.ll = db_trade.lowest_low if db_trade.lowest_low != math.inf else None
                    strike.current_trade_id = db_trade.trade_id
                else:
                    strike.lSigLong = 2
                    strike.lSig = 0
                    strike.epLong = db_trade.entry_price
                    strike.et = db_trade.entry_time
                    strike.is_long = True
                    strike.sl_safe = db_trade.sl_safe
                    strike.trailing_sl_active = db_trade.trailing_sl_active
                    strike.hh = db_trade.highest_high if db_trade.highest_high else db_trade.entry_price
                    strike.current_trade_id = db_trade.trade_id

                logger.info(
                    f"REHYDRATION [{label.value}]: ID={db_trade.trade_id} "
                    f"lSig={strike.lSig}/{strike.lSigLong} "
                    f"banked={strike.banked:.2f} S={strike.cnt_short} B={strike.cnt_long}"
                )

            total_synced = sum(1 for s in self._r.strikes.values() if s.lSig != 0 or s.lSigLong != 0)
            logger.info(f"REHYDRATION COMPLETE: Synced {total_synced} active positions.")
            
        except Exception as e:
            logger.error(f"_sync_strike_state_from_db failed: {e}", exc_info=True)

    async def _reconcile_paper_active_trades_on_recovery(self, _date_str: str | None = None) -> None:
        """PAPER crash-recovery reconciliation (runs AFTER position rehydration).

        Classifies each same-day ACTIVE SIGNAL trade and acts per CLAUDE.md PAPER rules:

          - VALID  (label in current config, StrikeState exists, and it is the
                    current_trade_id rehydrated for that strike): leave ACTIVE,
                    log PAPER_ACTIVE_TRADE_RESTORED. No new trade, no close.
          - INVALID (strike label not in current config / no StrikeState, or a
                    duplicate ACTIVE row for a strike that already restored a
                    different current trade): close with an explicit reason and
                    log PAPER_ACTIVE_TRADE_INVALID_ON_RECOVERY.

        Prior-day / date-mismatch orphans are already handled separately by
        cancel_stale_prior_day_active_trades (reason=CANCELLED_BY_STALE_RESTART).
        Manual/QTP (origin_type!=SIGNAL) and LIVE execution are never touched here.
        """
        try:
            from datetime import datetime
            from zoneinfo import ZoneInfo
            from db.models import load_active_trades, cancel_active_trades_by_ids

            IST = ZoneInfo("Asia/Kolkata")
            today_str = datetime.now(IST).strftime("%Y-%m-%d")

            valid_labels = {sc.label for sc in self._r.config.strikes}
            actives = await load_active_trades(self._r.config.index.value, today_str)

            restored = 0
            invalid: list[tuple[str, str]] = []   # (trade_id, reason)
            for t in actives:
                lbl = t.strike_label.value if hasattr(t.strike_label, "value") else str(t.strike_label)
                strike = self._r.strikes.get(t.strike_label)
                if lbl not in valid_labels or strike is None:
                    invalid.append((t.trade_id, "STRIKE_LABEL_NOT_IN_CONFIG"))
                    continue
                if strike.current_trade_id == t.trade_id:
                    restored += 1
                    logger.info(
                        f"PAPER_ACTIVE_TRADE_RESTORED | index={self._r.config.index.value} | "
                        f"strike={lbl} | trade_id={t.trade_id} | direction={t.direction.value} | "
                        f"entry={t.entry_price} | lSig={strike.lSig}/{strike.lSigLong}"
                    )
                else:
                    # Strike already restored a different current trade — this row is a
                    # duplicate ACTIVE for the same strike/day (impossible live state).
                    invalid.append((t.trade_id, "DUPLICATE_ACTIVE_FOR_STRIKE"))

            if invalid:
                ids = [tid for tid, _ in invalid]
                cancelled = await cancel_active_trades_by_ids(
                    self._r.config.index.value, ids,
                    "PAPER_ACTIVE_TRADE_INVALID_ON_RECOVERY",
                    "CANCELLED_INVALID_ON_RECOVERY",
                    self._r.session_id,
                )
                for tid, reason in invalid:
                    logger.warning(
                        f"PAPER_ACTIVE_TRADE_INVALID_ON_RECOVERY | index={self._r.config.index.value} | "
                        f"trade_id={tid} | reason={reason}"
                    )
                # Re-sync so any memory state tied to a cancelled row is dropped.
                if cancelled:
                    await self._r._sync_strike_state_from_db()

            logger.info(
                f"PAPER_RECOVERY_RECONCILIATION | index={self._r.config.index.value} | "
                f"restored={restored} | invalid={len(invalid)}"
            )
        except Exception as e:
            logger.error(f"_reconcile_paper_active_trades_on_recovery failed: {e}", exc_info=True)

