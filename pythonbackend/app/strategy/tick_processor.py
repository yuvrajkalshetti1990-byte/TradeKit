"""
TickProcessor — Tick authority: the 1s tick loop, tick ingestion (incl. the broker-snapshot
corruption guard), execution controls (fixed SL/TGT, trailing, time exit),
row-level risk controls, tick freshness/health and the tick-feed watchdog.
Market-open (ignore_logic/forced) entries are OWNED by MarketOpenEntryService
(LIVE-25) — this loop only delegates after the freshness gates pass.
Candle/indicator work is FORBIDDEN here (authority split).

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

import asyncio
import logging
import math
from datetime import datetime
from typing import Any

from app.strategy.exit_engine import check_short_exit, check_long_exit
from app.strategy.leg_pricing import resolve_risk_ohlc
from app.strategy.market_open_entry_service import MarketOpenEntryService
from app.strategy.runner_policy import (
    TICK_STALE_WARN_SEC, WS_RECONNECT_STALE_SEC,
    WS_RECONNECT_COOLDOWN_SEC, TICK_TRADE_BLOCK_SEC,
)
from app.strategy.trade_state import update_floating_pnl
from app.strategy.types import STRIKE_ORDER, StrikeLabel, TradeSource
from app.strategy.utils import MARKET_TZ


def ws_handshake_confirmed(ws: Any) -> bool:
    """True only when the WS handshake actually opened.

    Single handshake-truth authority for logging, health and feed usability. The
    Fyers SDK sets its internal socket object exclusively in __on_open, so
    is_connected() is False for a socket whose handshake was rejected (502/503)
    even though connect() and subscribe() returned without raising — the exact
    state that logged six successful reconnects against a dead feed on
    2026-08-14. Fail-closed: no handle, or any probe error → False.
    """
    if ws is None:
        return False
    try:
        return bool(ws.is_connected())
    except Exception:
        return False


logger = logging.getLogger("app.strategy.strategy_runner")


class TickProcessor:
    """Stateless logic owner over a StrategyRunner (``self._r``)."""

    def __init__(self, runner: Any) -> None:
        self._r = runner

    async def _tick_loop(self) -> None:
        """
        WebSocket-driven tick loop. Reads from _tick_queue (populated by the WS
        callback thread via loop.call_soon_threadsafe). Falls back to a 1-second
        timeout so clock-driven checks (Time Exit) still fire when WS is quiet.

        Coalescing: after blocking for the first tick, drains all remaining queued
        ticks immediately (get_nowait loop), keeping only the latest LTP per symbol.
        _tick_update is called exactly once per loop iteration regardless of how many
        ticks were coalesced — avoids re-evaluating stale intermediate prices.

        Responsibilities:
          - Update strike.close / ce_close / pe_close from CE+PE LTP (synthetic tick)
          - Track intra-bar high/low (tick_high / tick_low)
          - Evaluate Fixed SL, Fixed TGT, Trailing SL, Smart SL Disable, Time Exit
            against tick prices — fires exits immediately without waiting for candle close
          - Delegate market-open (ignore_logic) entries to MarketOpenEntryService (LIVE-25)

        NOT allowed from tick path:
          - update_indicators_incremental()  — candle authority only
          - seed_recursive_state()           — candle authority only
          - Signal generation / regime       — candle authority only
        """
        logger.info(f"TICK_LOOP: started [{self._r.config.index.value}]")
        while not self._r._stop_event.is_set():
            try:
                # Block until a tick arrives or 1s elapses (for clock-driven Time Exit)
                got_tick = False
                try:
                    tick = await asyncio.wait_for(self._r._tick_queue.get(), timeout=1.0)
                    self._r._ltp_cache[tick["symbol"]] = tick["ltp"]
                    self._r._ltt_cache[tick["symbol"]] = tick.get("ltt", 0)
                    self._r._vol_cache[tick["symbol"]] = tick.get("vol", 0)
                    _now_tick = datetime.now(MARKET_TZ)
                    self._r._tick_last_received_at = _now_tick
                    self._r._tick_received_at_cache[tick["symbol"]] = _now_tick
                    # Fresh tick proves the feed is alive again — clear any stale WS error
                    # so health usability/warnings reflect the recovered state.
                    if self._r._ws_last_error is not None:
                        self._r._ws_last_error = None
                    got_tick = True
                except asyncio.TimeoutError:
                    pass  # no tick in 1s — existing cache used for clock-driven checks

                # Coalesce: drain all remaining queued ticks, latest LTP per symbol wins
                if got_tick:
                    coalesced = 0
                    while not self._r._tick_queue.empty():
                        try:
                            msg = self._r._tick_queue.get_nowait()
                            self._r._ltp_cache[msg["symbol"]] = msg["ltp"]
                            self._r._ltt_cache[msg["symbol"]] = msg.get("ltt", 0)
                            self._r._vol_cache[msg["symbol"]] = msg.get("vol", 0)
                            # Health-only: keep per-symbol received-time fresh on the coalesce
                            # drain too, else coalesced symbols look stale despite fresh ticks.
                            self._r._tick_received_at_cache[msg["symbol"]] = datetime.now(MARKET_TZ)
                            coalesced += 1
                        except asyncio.QueueEmpty:
                            break
                    depth = self._r._tick_queue.qsize()
                    if coalesced > 0:
                        logger.debug(
                            f"TICK_COALESCED | batch={coalesced + 1} | remaining={depth}"
                        )
                    if depth > 20:
                        logger.warning(f"TICK_QUEUE_DEPTH | depth={depth}")

                now = datetime.now(MARKET_TZ)
                if self._r._is_market_hours(now):
                    await self._r._tick_update(self._r._ltp_cache)
                    # EARLY 09:15 OPEN (Session-21) — PRIMARY: seed day_open from the
                    # 1-min 09:15 candle OPEN (CE+PE) via Fyers history, available within
                    # seconds of 09:15:00 and EQUAL to the 09:18 finalized 3-min open
                    # (proven). Correct + deterministic. Runs BEFORE broker open_price so
                    # the (erratic, non-deterministic) quote open is only a fallback.
                    await self._r._acquire_candle_0915_open(now)
                    # BROKER_OPTION_OPEN_0915 — FALLBACK only: displayed day_open from
                    # CE+PE broker open_price for strikes the candle open hasn't confirmed
                    # yet. No-op once acquired/confirmed.
                    await self._r._acquire_broker_option_open(now)
                # Stale-tick reconnect/resubscribe watchdog (health-only; never touches
                # candle/signal/exit logic). Runs every loop iteration; internally guarded
                # by market-hours, subscription, cooldown and already-reconnecting checks.
                self._r._tick_feed_watchdog(now)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"TICK_LOOP_ERROR [{self._r.config.index.value}]: {e}", exc_info=True)
        logger.info(f"TICK_LOOP: stopped [{self._r.config.index.value}]")

    async def _tick_update(self, ltp_map: dict[str, float]) -> None:
        """
        Single tick evaluation: update strike close/ltp fields, evaluate tick-authority
        exit and entry controls against the provided ltp_map.

        ltp_map is _ltp_cache from _tick_loop — the latest known LTP per symbol,
        accumulated from WS ticks. Using the full cache means each strike can form a
        synthetic straddle price even when CE and PE ticks arrive at different moments.

        Candle indicators (RSI, EMA, VWMA, VWAP, ADX, CHOP), regime classification,
        signal generation, and Smart Exit remain candle-authority — only updated in
        _update_strike_data() on 3-min close via _process_bar().
        """
        from app.strategy.data_engine import build_fyers_symbol

        # Phase B3 — tick path gates on MARKET-DATA readiness (WS subscribed), NOT
        # strategy warmup. This lets the 09:15 OPEN provisional anchor + Ignore Logic
        # timed entries fire as soon as ticks flow, even while indicator backfill is
        # still completing (typical after a pre-market hot reload at 09:07–09:08).
        # Normal signal entries remain gated by `signal_ready` in _process_bar (which
        # requires seeded indicators), so they cannot fire pre-warmup.
        if not self._r._market_data_armed:
            return

        # --- 1. Build strike-to-symbol map (no I/O) ---
        strike_symbols: dict[StrikeLabel, tuple[str, str]] = {}

        for label in STRIKE_ORDER:
            strike = self._r.strikes.get(label)
            strike_cfg = self._r._get_strike_config(label)
            if not strike or not strike_cfg or not strike_cfg.enabled:
                continue
            if strike.strike_price <= 0:
                continue
            ce_sym = build_fyers_symbol(
                self._r.config.index.value, strike.strike_price, "CE",
                self._r.config.expiry_yy, self._r.config.expiry_mm, self._r.config.expiry_dd,
            )
            pe_sym = build_fyers_symbol(
                self._r.config.index.value, strike.strike_price, "PE",
                self._r.config.expiry_yy, self._r.config.expiry_mm, self._r.config.expiry_dd,
            )
            strike_symbols[label] = (ce_sym, pe_sym)

        if not strike_symbols:
            return

        now = datetime.now(MARKET_TZ)

        # ── IST date-roll guard (root cause of stale provisional anchor) ───────────
        # For an engine running continuously across midnight, `day_reset()` previously
        # fired ONLY when `_process_bar` saw a date change (~09:18 IST, first bar of the
        # new day). That left yesterday's `ce_session_tick_valid=True`, `ce_first_session_*`,
        # and `strike.day_open` lingering in memory between 09:15 and ~09:18 — which both
        # (a) made `strike.day_open is None` False, blocking the provisional branch entirely,
        # and (b) prevented the per-leg gate from capturing today's first valid tick into
        # `ce_first_session_ltt`, so the offset check used yesterday's epoch.
        # Pull the date-roll forward to whichever loop (tick or candle) runs first.
        today_str = now.strftime("%Y-%m-%d")
        if self._r.state.daily.date and self._r.state.daily.date != today_str:
            logger.info(
                f"TICK_DATE_ROLL | {self._r.state.daily.date} -> {today_str} "
                f"| triggering day_reset from tick path so provisional 09:15 anchor "
                f"can capture today's first valid CE+PE ticks"
            )
            self._r.day_reset()
            self._r.state.daily.date = today_str

        # Session-open epoch: 09:15:00 IST today — used to validate that WS ticks
        # are from the current session, not the WS subscription snapshot (which carries
        # yesterday's LTP for options that haven't yet traded in today's session).
        session_open_ts = now.replace(hour=9, minute=15, second=0, microsecond=0).timestamp()

        # Phase 1 tick-freshness gate: recompute MTM trust each tick. Starts trusted;
        # set False below if any strike holding a position is stale. Strategy math is
        # never affected — this only flags the floating P&L shown to the UI.
        self._r.mtm_trusted = True

        # --- 3. Per-strike: update LTP and tick-authority controls ---
        for label in STRIKE_ORDER:
            if label not in strike_symbols:
                continue

            strike = self._r.strikes[label]
            strike_cfg = self._r._get_strike_config(label)
            ce_sym, pe_sym = strike_symbols[label]

            ce_ltp = ltp_map.get(ce_sym)
            pe_ltp = ltp_map.get(pe_sym)
            if ce_ltp is None or pe_ltp is None:
                # No quote at all for a leg → cannot trade or trust MTM for this strike.
                strike.tick_stale = True
                if not strike.is_flat:
                    self._r.mtm_trusted = False
                if strike.tick_high is None:
                    logger.info(f"TICK_WAITING_FOR_FIRST_QUOTE | strike={label.value}")
                continue

            tick_price = ce_ltp + pe_ltp

            # LIVE PRICES (display) — always update these three fields. daily_reset never
            # touches them, so writing them during warmup is race-free. (Moved up from the
            # "Update LTP" block below so it runs BEFORE the warmup gate.)
            strike.ce_close = ce_ltp
            strike.pe_close = pe_ltp
            strike.close = tick_price

            # WARMUP GATE (WS-parallel-with-backfill). While is_ready_for_market is False,
            # the WS runs for FAST PRICE DISPLAY ONLY: skip everything below that writes
            # daily_reset-managed state (session-tick validity, tick_high/low) or evaluates
            # trading (exits, forced entry). The late daily_reset inside the backfill can
            # therefore never wipe fresh tick/session-tick state, and no entry/exit path
            # runs before indicator warmup. Full tick-authority processing resumes the
            # moment is_ready_for_market flips True (post-backfill, post-daily_reset).
            if not getattr(self._r.state, "is_ready_for_market", True):
                continue

            # Mark per-leg session validity: a leg must satisfy BOTH:
            #   (a) last_traded_time >= 09:15 IST today (existing Bug #1 guard)
            #   (b) vol_traded_today > 0 (Bug #2 guard)
            # Rationale for (b): Fyers initial subscription snapshot stamps
            # last_traded_time = 09:15:00 while still serving previous-session LTP.
            # vol_traded_today stays 0 on that snapshot because no market trade has
            # occurred yet, so it is the only reliable proof that a real tick arrived.
            ce_ltt = self._r._ltt_cache.get(ce_sym, 0)
            pe_ltt = self._r._ltt_cache.get(pe_sym, 0)
            ce_vol = self._r._vol_cache.get(ce_sym, 0)
            pe_vol = self._r._vol_cache.get(pe_sym, 0)
            if ce_ltt > 0 and ce_ltt >= session_open_ts and ce_vol > 0:
                if not strike.ce_session_tick_valid:
                    if ce_ltp > 0 and math.isfinite(ce_ltp):
                        strike.ce_first_session_ltp = ce_ltp
                        strike.ce_first_session_ltt = ce_ltt
                        strike.ce_first_session_vol = ce_vol
                        strike.ce_first_session_seen_at = now.isoformat()
                    logger.info(
                        f"CE_SESSION_TICK_VALID | strike={label.value} "
                        f"| ltp={ce_ltp:.2f} | ltt={ce_ltt} | vol={ce_vol}"
                    )
                    if not strike.pe_session_tick_valid:
                        logger.info(
                            f"ANCHOR_PENDING [LIVE_TICK_WAITING_BOTH_LEGS] [{label.value}]: "
                            f"ce_seen=True pe_seen=False"
                        )
                strike.ce_session_tick_valid = True
            if pe_ltt > 0 and pe_ltt >= session_open_ts and pe_vol > 0:
                if not strike.pe_session_tick_valid:
                    if pe_ltp > 0 and math.isfinite(pe_ltp):
                        strike.pe_first_session_ltp = pe_ltp
                        strike.pe_first_session_ltt = pe_ltt
                        strike.pe_first_session_vol = pe_vol
                        strike.pe_first_session_seen_at = now.isoformat()
                    logger.info(
                        f"PE_SESSION_TICK_VALID | strike={label.value} "
                        f"| ltp={pe_ltp:.2f} | ltt={pe_ltt} | vol={pe_vol}"
                    )
                    if not strike.ce_session_tick_valid:
                        logger.info(
                            f"ANCHOR_PENDING [LIVE_TICK_WAITING_BOTH_LEGS] [{label.value}]: "
                            f"ce_seen=False pe_seen=True"
                        )
                strike.pe_session_tick_valid = True

            # ── LIVE_TICK_0915_CONFIRMED: seed day_open from first valid session ticks ──
            # PRIMARY anchor (ranks above broker open). Per-leg capture within a bounded 60s
            # window; combined straddle anchor set + confirmed once BOTH legs have an in-window
            # tick. The finalized 09:15 candle corroborates (kept) or, only on a >10pt bad
            # print, corrects it later.
            #
            # Safety guards (mostly upstream by the per-leg session-tick validity gate above):
            #   - both CE and PE LTP > 0 and math.isfinite (line ~1477/1494)
            #   - both CE and PE ltt > 0 and ltt >= session_open_ts (line ~1475/1492 — blocks
            #     premarket/yesterday epochs; today's 09:15 IST epoch is strictly > yesterday's)
            #   - both CE and PE vol_traded_today > 0 (line ~1475/1492 — blocks broker snapshot)
            #   - strike.day_open is None — once a finalized anchor sets day_open, this branch
            #     cannot fire, so finalized authority is preserved.
            # Window relaxed 5s -> 60s and applied PER LEG (was: both legs coupled within 5s,
            # which rejected the whole strike if either leg's first trade was a few seconds
            # late). The window stays BOUNDED for two reasons: (1) it keeps the anchor close
            # to the true 09:15 open; (2) it is the guard that prevents a MID-SESSION RESTART
            # from stamping a late "first session tick" (e.g. 14:56) as the 09:15 open — such
            # a tick's ltt offset is far outside the window and is rejected.
            _TICK_TOL_S = 60
            # Session 20 (day_open determinism): the live tick is PROVISIONAL/display-only and
            # may seed a SHOWN value ONLY when no day_open exists yet. It must NOT overwrite any
            # existing day_open — including a rare BROKER_OPTION_OPEN_0915_PROVISIONAL (broker
            # open that already diverged >1.0 from the finalized candle), which the finalized
            # corrector owns. The prior `_broker_prov` overwrite path is removed: a tick can
            # never displace a broker-sourced value.
            if strike.day_open is None:
                _ce_tick_ready = strike.ce_first_session_ltp is not None and strike.ce_first_session_ltp > 0
                _pe_tick_ready = strike.pe_first_session_ltp is not None and strike.pe_first_session_ltp > 0
                _ce_off = (strike.ce_first_session_ltt - session_open_ts) if strike.ce_first_session_ltt > 0 else -1
                _pe_off = (strike.pe_first_session_ltt - session_open_ts) if strike.pe_first_session_ltt > 0 else -1
                _ce_offset_pass = 0 <= _ce_off <= _TICK_TOL_S
                _pe_offset_pass = 0 <= _pe_off <= _TICK_TOL_S

                # PER-LEG independence: set each leg's day_open as soon as that leg has a
                # valid in-window first session tick. A missing/late opposite leg must NOT
                # block the valid leg. The combined straddle anchor (below) still requires
                # both legs — a straddle open is CE+PE by definition.
                if _ce_tick_ready and _ce_offset_pass and strike.ce_day_open is None:
                    strike.ce_day_open = strike.ce_first_session_ltp
                if _pe_tick_ready and _pe_offset_pass and strike.pe_day_open is None:
                    strike.pe_day_open = strike.pe_first_session_ltp

                # Today's IST trading date — used by the diagnostic to surface yesterday-tick
                # rejections explicitly. The epoch comparison above is already correct
                # (today's session_open_ts > yesterday's epoch), this is reporting only.
                _today_ist_date = now.date()
                def _ltt_date_today(ltt_epoch: int) -> bool:
                    try:
                        return ltt_epoch > 0 and datetime.fromtimestamp(ltt_epoch, MARKET_TZ).date() == _today_ist_date
                    except (OSError, OverflowError, ValueError):
                        return False
                _ce_ltt_date_today = _ltt_date_today(strike.ce_first_session_ltt)
                _pe_ltt_date_today = _ltt_date_today(strike.pe_first_session_ltt)

                # Combined straddle anchor: both legs must have a valid in-window live tick.
                # A genuine session tick (vol>0, ltt>=09:15 IST, in-window) is a real exchange
                # trade — it is treated as CONFIRMED (day_open_confirmed=True), which:
                #   (a) makes it the trusted primary source (ranks ABOVE broker open_price), and
                #   (b) protects it from the REST/backfill/Tier1/Tier2/early anchor writers, all
                #       of which already skip when day_open_confirmed is True.
                # The finalized 09:15 candle later CORROBORATES it (kept within tolerance) and
                # only CORRECTS it on a materially divergent bad print (>10pt) — see the
                # LIVE_TICK_0915_CONFIRMED branch in _update_strike_data reconciliation.
                _accepted = (
                    strike.ce_day_open is not None and strike.pe_day_open is not None
                    and _ce_tick_ready and _pe_tick_ready
                    and _ce_offset_pass and _pe_offset_pass
                )
                if _accepted:
                    # DEMOTED (Session 20 — day_open determinism fix): the live first-session
                    # tick is PROVISIONAL/DISPLAY-ONLY and is NEVER authoritative. Each
                    # environment receives a different first tick, so a confirmed tick anchor
                    # made day_open non-deterministic across Local/Staging (proven: S3 5.3pt,
                    # S4 8.0pt divergence). The tick now only seeds a SHOWN value while the
                    # deterministic primary (BROKER_OPTION_OPEN_0915) is still pending; the
                    # broker-open acquirer (confirmed=False guard at line ~1734) overwrites it
                    # as soon as the exchange open_price is available, and REST/finalized
                    # validate/correct it. confirmed stays False so openReliable stays False
                    # until a deterministic source confirms it.
                    strike.day_open = round(strike.ce_day_open + strike.pe_day_open, 2)
                    strike.day_open_source = "LIVE_TICK_0915_PROVISIONAL"
                    strike.day_open_confirmed = False
                    strike.day_open_mismatch = False
                    strike.day_open_timestamp = max(
                        strike.ce_first_session_seen_at or "",
                        strike.pe_first_session_seen_at or "",
                    ) or now.isoformat()
                    logger.info(
                        f"ANCHOR_PROVISIONAL [LIVE_TICK_0915_PROVISIONAL] [{label.value}]: "
                        f"ce={strike.ce_day_open:.2f} pe={strike.pe_day_open:.2f} "
                        f"day_open={strike.day_open:.2f} "
                        f"ce_ltt={strike.ce_first_session_ltt} pe_ltt={strike.pe_first_session_ltt} "
                        f"ce_off={_ce_off}s pe_off={_pe_off}s tol={_TICK_TOL_S}s "
                        f"confirmed=False — display only; BROKER_OPTION_OPEN_0915 is authoritative"
                    )

                # ── One-shot decision diagnostic (Part B) ────────────────────────
                # Emits exactly once per strike per session, when there is enough evidence
                # to attribute accept/reject (both ticks ready, OR we are at least
                # _TICK_TOL_S past session open so missing-tick reasons are stable).
                if label not in self._r._prov_anchor_logged:
                    _sec_since_open = (now.timestamp() - session_open_ts)
                    _have_decision = (_ce_tick_ready and _pe_tick_ready) or _sec_since_open >= _TICK_TOL_S
                    if _have_decision:
                        if not _ce_tick_ready and not strike.ce_session_tick_valid:
                            _reject = "CE_TICK_MISSING"
                        elif not _pe_tick_ready and not strike.pe_session_tick_valid:
                            _reject = "PE_TICK_MISSING"
                        elif not _ce_tick_ready:
                            _reject = "CE_LTP_INVALID"
                        elif not _pe_tick_ready:
                            _reject = "PE_LTP_INVALID"
                        elif strike.ce_first_session_ltt <= 0:
                            _reject = "CE_LTT_MISSING"
                        elif strike.pe_first_session_ltt <= 0:
                            _reject = "PE_LTT_MISSING"
                        elif not _ce_ltt_date_today:
                            _reject = "CE_LTT_DATE_NOT_TODAY"
                        elif not _pe_ltt_date_today:
                            _reject = "PE_LTT_DATE_NOT_TODAY"
                        elif strike.ce_first_session_ltt < session_open_ts:
                            _reject = "CE_LTT_BEFORE_SESSION_OPEN"
                        elif strike.pe_first_session_ltt < session_open_ts:
                            _reject = "PE_LTT_BEFORE_SESSION_OPEN"
                        elif strike.ce_first_session_vol <= 0:
                            _reject = "CE_VOLUME_ZERO"
                        elif strike.pe_first_session_vol <= 0:
                            _reject = "PE_VOLUME_ZERO"
                        elif not _ce_offset_pass:
                            _reject = "CE_OFFSET_OUTSIDE_WINDOW"
                        elif not _pe_offset_pass:
                            _reject = "PE_OFFSET_OUTSIDE_WINDOW"
                        else:
                            _reject = "UNKNOWN"
                        _ce_recv = self._r._tick_received_at_cache.get(ce_sym)
                        _pe_recv = self._r._tick_received_at_cache.get(pe_sym)
                        logger.info(
                            "ANCHOR_PROVISIONAL_DECISION | "
                            f"label={label.value} strike={strike.strike_price} "
                            f"ce_sym={ce_sym} pe_sym={pe_sym} "
                            f"trading_date={_today_ist_date.isoformat()} "
                            f"session_open_ts={int(session_open_ts)} sec_since_open={_sec_since_open:.1f} "
                            f"day_open_is_none={strike.day_open is None} "
                            f"ce_ltp={ce_ltp} pe_ltp={pe_ltp} "
                            f"ce_first_ltp={strike.ce_first_session_ltp} pe_first_ltp={strike.pe_first_session_ltp} "
                            f"ce_ltt={strike.ce_first_session_ltt} pe_ltt={strike.pe_first_session_ltt} "
                            f"ce_recv_at={_ce_recv.isoformat() if _ce_recv else None} "
                            f"pe_recv_at={_pe_recv.isoformat() if _pe_recv else None} "
                            f"ce_vol={strike.ce_first_session_vol} pe_vol={strike.pe_first_session_vol} "
                            f"ce_tick_ready={_ce_tick_ready} pe_tick_ready={_pe_tick_ready} "
                            f"ce_ltt_date_today={_ce_ltt_date_today} pe_ltt_date_today={_pe_ltt_date_today} "
                            f"ce_after_open={strike.ce_first_session_ltt >= session_open_ts if strike.ce_first_session_ltt > 0 else False} "
                            f"pe_after_open={strike.pe_first_session_ltt >= session_open_ts if strike.pe_first_session_ltt > 0 else False} "
                            f"ce_off={_ce_off}s pe_off={_pe_off}s offset_window_passed={_ce_offset_pass and _pe_offset_pass} "
                            f"decision={'ACCEPTED' if _accepted else 'REJECTED'} "
                            f"reject_reason={'NONE' if _accepted else _reject}"
                        )
                        self._r._prov_anchor_logged.add(label)

            # LTP already written above (before the warmup gate).

            # Sync current_price for active trades on this strike so MTM P&L is live at tick frequency.
            # Opening Trade Mode: leg-aware — a CE/PE opening trade tracks its own leg's
            # LTP, never the combined close (mirror of resolve_manual_ltp for manual rows).
            # STR trades keep strike.close byte-identical. None → keep last price (skip tick).
            from app.strategy.leg_pricing import resolve_trade_price
            for _trade in self._r.state.active_trades:
                if _trade.is_active and _trade.strike_label == label:
                    _px = resolve_trade_price(strike, _trade.option_type)
                    if _px is not None:
                        _trade.current_price = _px

            # ── Phase 1 hard tick-freshness gate (fail-closed trading freeze) ──────
            # If this strike's CE/PE ticks are stale (older than TICK_TRADE_BLOCK_SEC)
            # or the whole feed is all-stale, FREEZE trading on this strike: no tick
            # exit (SL/TGT/trailing/time), no forced entry. The engine stays alive so
            # the watchdog can restore the feed; the display close was updated above but
            # is flagged stale for the UI. Open positions are intentionally NOT force-
            # exited on a stale price (decision #3). Strategy math is untouched.
            _frozen = self._r._global_trading_blocked(now) or not (
                self._r._sym_tick_fresh(ce_sym, now) and self._r._sym_tick_fresh(pe_sym, now)
            )
            strike.tick_stale = _frozen
            if _frozen:
                if not strike.is_flat:
                    self._r.mtm_trusted = False
                if not hasattr(self._r, "_tick_gate_state"):
                    self._r._tick_gate_state = {}
                if self._r._tick_gate_state.get(label) is not True:
                    self._r._tick_gate_state[label] = True
                    _ce_age = self._r._tick_age(ce_sym, now)
                    _pe_age = self._r._tick_age(pe_sym, now)
                    logger.warning(
                        f"TICK_GATE_BLOCK | strike={label.value} | ce_age={_ce_age} "
                        f"| pe_age={_pe_age} | block_sec={TICK_TRADE_BLOCK_SEC} "
                        f"| global_all_stale={self._r._global_trading_blocked(now)}"
                    )
                continue
            else:
                if getattr(self._r, "_tick_gate_state", {}).get(label) is True:
                    self._r._tick_gate_state[label] = False
                    logger.info(f"TICK_GATE_CLEAR | strike={label.value} | fresh ticks restored")

            # ── Intra-bar running high/low — FRESH QUOTES ONLY ────────────────────
            # DELIBERATELY BELOW THE FRESHNESS GATE (2026-08-21 RCA). This block used
            # to sit above it, so a quote the gate was about to REJECT still latched
            # itself into the running extremes. Production 2026-08-21: the 09:15:00
            # S3 quote was 299s stale (a pre-market snapshot, TICK_GATE_BLOCK
            # ce_age=299.36); it seeded ce_tick_low, the gate froze that tick and
            # `continue`d, and two seconds later a fresh entry at epLong=100.25 was
            # stopped out by `r_low <= epLong - 20` reading that stale low. The exit
            # then filled at 98.95 — the real market — so the stop triggered on a
            # price this session never printed. Extremes reset only on a new bar, so
            # one stale seed governs the whole first bar of the session, which is
            # exactly when the market-open forced entry opens its position.
            # Combined (STR) and per-leg (CE/PE) alike: an extreme is a claim about
            # what the market DID, and a stale snapshot is not evidence of that.
            # The display LTP above still updates from stale quotes (flagged
            # tick_stale for the UI) — only the RISK series is protected here.
            was_first_quote = strike.tick_high is None
            if strike.tick_high is None or tick_price > strike.tick_high:
                strike.tick_high = tick_price
            if strike.tick_low is None or tick_price < strike.tick_low:
                strike.tick_low = tick_price
            # Fix B — same running-extreme tracking per leg, for single-leg
            # (CE_ONLY/PE_ONLY) risk controls. Identical None-semantics and reset
            # lifecycle as the combined pair above. STR trades never read these.
            if ce_ltp > 0:
                if strike.ce_tick_high is None or ce_ltp > strike.ce_tick_high:
                    strike.ce_tick_high = ce_ltp
                if strike.ce_tick_low is None or ce_ltp < strike.ce_tick_low:
                    strike.ce_tick_low = ce_ltp
            if pe_ltp > 0:
                if strike.pe_tick_high is None or pe_ltp > strike.pe_tick_high:
                    strike.pe_tick_high = pe_ltp
                if strike.pe_tick_low is None or pe_ltp < strike.pe_tick_low:
                    strike.pe_tick_low = pe_ltp
            if was_first_quote:
                # Now means "first FRESH quote this bar" — the stale-seeded variant
                # was never a meaningful signal.
                logger.info(f"TICK_FIRST_QUOTE_RECEIVED | strike={label.value} | ltp={tick_price:.2f}")

            bar = self._r._build_bar_data(strike, label)

            # ── Fix A: are bar.ema/vwma/vwap from a CURRENT-session bar? ──────────
            # _build_bar_data serves the last COMPLETED candle's indicators. Between
            # 09:15:00 and the first current-session bar close (09:18) that candle is
            # the PREVIOUS session's, so the overlays describe a different session's
            # price level (VWAP session-resets only when a new-session bar is
            # processed — incremental_engine.py:133). Overlay-derived exits are
            # suppressed until then; price-derived exits are unaffected.
            # NOT day_open_confirmed: prod 2026-08-10 had confirmed=True at 09:15:03
            # from a 1-min REST candle, so it is not a proxy for "a 3-min bar closed".
            _buf = self._r._strike_buffers.get(label) or []
            _overlays_current = bool(
                _buf and str(_buf[-1].get("date", ""))[:10]
                == now.astimezone(MARKET_TZ).strftime("%Y-%m-%d")
            )

            # ── Fix B: risk series for this strike's open position ───────────────
            # Fixed SL / target / TSL measure the instrument actually held. STR (and
            # every flat strike) -> the combined tick series, byte-identical to
            # pre-Fix-B. The `or <ltp>` fallbacks mirror the existing combined pair
            # (unreachable in practice — options always have positive prices).
            _risk_close, _risk_high, _risk_low = resolve_risk_ohlc(
                strike.active_option_type,
                combined=(tick_price,
                          strike.tick_high or tick_price,
                          strike.tick_low or tick_price),
                ce=(ce_ltp,
                    strike.ce_tick_high or ce_ltp,
                    strike.ce_tick_low or ce_ltp),
                pe=(pe_ltp,
                    strike.pe_tick_high or pe_ltp,
                    strike.pe_tick_low or pe_ltp),
            )

            # --- Tick Exit: Short ---
            if strike.has_short:
                exit_result, new_ll, new_sl_safe = check_short_exit(
                    lSig=strike.lSig,
                    ep=strike.ep,
                    ll=strike.ll,
                    sl_safe=strike.sl_safe,
                    bar_open=strike.open,
                    bar_high=strike.tick_high or tick_price,
                    bar_low=strike.tick_low or tick_price,
                    bar_close=tick_price,
                    ema=bar.ema or 0.0,
                    vwma=bar.vwma or 0.0,
                    fixed_sl=self._r.config.short.fixed_sl,
                    fixed_target=self._r.config.short.fixed_target,
                    disable_sl_en=self._r.config.short.smart_sl_disable,
                    disable_sl_pts=self._r.config.short.smart_sl_points,
                    use_tsl=self._r.config.short.trailing_sl.enabled,
                    tsl_trigger=self._r.config.short.trailing_sl.activation_points,
                    tsl_dist=self._r.config.short.trailing_sl.trailing_distance,
                    use_hard_exit=self._r.config.short.time_exit_enabled,
                    hard_exit_hour=self._r.config.short.time_exit_hour,
                    hard_exit_min=self._r.config.short.time_exit_minute,
                    current_time=now,
                    buy_cond=False,  # signal-based exit stays candle-only
                    overlays_current_session=_overlays_current,
                    risk_close=_risk_close, risk_high=_risk_high, risk_low=_risk_low,
                )
                strike.ll = new_ll
                strike.sl_safe = new_sl_safe
                _tsl_active = (
                    self._r.config.short.trailing_sl.enabled
                    and new_ll is not None
                    and strike.ep is not None
                    and (strike.ep - new_ll) >= self._r.config.short.trailing_sl.activation_points
                )
                strike.trailing_sl_active = _tsl_active
                for _trade in self._r.state.active_trades:
                    if _trade.is_active and _trade.strike_label == label and _trade.is_short:
                        if new_ll is not None:
                            _trade.lowest_low = new_ll
                        _trade.sl_safe = new_sl_safe
                        _trade.trailing_sl_active = _tsl_active
                        if _tsl_active and new_ll is not None:
                            _trade.trailing_sl_level = new_ll
                if exit_result.should_exit:
                    if exit_result.reason == "TIME_EXIT":
                        target_exit_time = now.replace(
                            hour=self._r.config.short.time_exit_hour,
                            minute=self._r.config.short.time_exit_minute,
                            second=0,
                            microsecond=0,
                        )
                        latency_ms = max(0, int((now - target_exit_time).total_seconds() * 1000))
                        self._r._time_exit_latencies.append(latency_ms)
                        logger.info(
                            f"TIME_EXIT_LATENCY | side=SHORT | strike={label.value} "
                            f"| target_time={self._r.config.short.time_exit_hour:02d}:{self._r.config.short.time_exit_minute:02d} "
                            f"| latency_ms={latency_ms}"
                        )
                    logger.info(
                        f"TICK_EXIT_SHORT | strike={label.value} | reason={exit_result.reason} "
                        f"| tick={tick_price:.2f} | ep={strike.ep} | time={now.strftime('%H:%M:%S')}"
                    )
                    await self._r._execute_exit(label, exit_result, TradeSource.LIVE, now)
                continue  # don't also check entry this tick after exit evaluation

            # --- Tick Exit: Long ---
            if strike.has_long:
                exit_result, new_hh = check_long_exit(
                    lSigLong=strike.lSigLong,
                    epLong=strike.epLong,
                    hh=strike.hh,
                    bar_open=strike.open,
                    bar_high=strike.tick_high or tick_price,
                    bar_low=strike.tick_low or tick_price,
                    bar_close=tick_price,
                    ema=bar.ema or 0.0,
                    vwap=bar.vwap or 0.0,
                    vwma=bar.vwma or 0.0,
                    long_fixed_sl=self._r.config.long.fixed_sl,
                    long_target=self._r.config.long.fixed_target,
                    use_long_tsl=self._r.config.long.trailing_sl.enabled,
                    tsl_long_trigger=self._r.config.long.trailing_sl.activation_points,
                    tsl_long_dist=self._r.config.long.trailing_sl.trailing_distance,
                    use_hard_exit=self._r.config.long.time_exit_enabled,
                    hard_exit_hour=self._r.config.long.time_exit_hour,
                    hard_exit_min=self._r.config.long.time_exit_minute,
                    current_time=now,
                    panic_long=False,  # signal-based, stays candle-only
                    overlays_current_session=_overlays_current,
                    risk_close=_risk_close, risk_high=_risk_high, risk_low=_risk_low,
                )
                strike.hh = new_hh
                _tsl_long_active = (
                    self._r.config.long.trailing_sl.enabled
                    and new_hh is not None
                    and strike.epLong is not None
                    and (new_hh - strike.epLong) >= self._r.config.long.trailing_sl.activation_points
                )
                strike.trailing_sl_active = _tsl_long_active
                for _trade in self._r.state.active_trades:
                    if _trade.is_active and _trade.strike_label == label and _trade.is_long:
                        if new_hh is not None:
                            _trade.highest_high = new_hh
                        _trade.trailing_sl_active = _tsl_long_active
                if exit_result.should_exit:
                    if exit_result.reason == "TIME_EXIT":
                        target_exit_time = now.replace(
                            hour=self._r.config.long.time_exit_hour,
                            minute=self._r.config.long.time_exit_minute,
                            second=0,
                            microsecond=0,
                        )
                        latency_ms = max(0, int((now - target_exit_time).total_seconds() * 1000))
                        self._r._time_exit_latencies.append(latency_ms)
                        logger.info(
                            f"TIME_EXIT_LATENCY | side=LONG | strike={label.value} "
                            f"| target_time={self._r.config.long.time_exit_hour:02d}:{self._r.config.long.time_exit_minute:02d} "
                            f"| latency_ms={latency_ms}"
                        )
                    logger.info(
                        f"TICK_EXIT_LONG | strike={label.value} | reason={exit_result.reason} "
                        f"| tick={tick_price:.2f} | epLong={strike.epLong} | time={now.strftime('%H:%M:%S')}"
                    )
                    await self._r._execute_exit(label, exit_result, TradeSource.LIVE, now)
                continue  # don't also check entry this tick after exit evaluation

            # --- Market-open forced entry — owned by MarketOpenEntryService (LIVE-25) ---
            # ALL market-open timing, first-tick waiting, one-shot and decision logic
            # lives in the service. This loop only guarantees the preconditions: market
            # data armed, market hours, CE+PE quotes present, tick freshness gate passed.
            await MarketOpenEntryService(self._r).on_tick(
                label=label, strike=strike, strike_cfg=strike_cfg, bar=bar,
                ce_ltp=ce_ltp, pe_ltp=pe_ltp, now=now,
            )

        # Persist tick-updated floating P&L for all active trades to DB
        date_str = now.strftime("%Y-%m-%d")
        await update_floating_pnl(self._r.state, self._r._index_config.lot_size, date_str)

        # Backend-owned MTM protection — evaluates every tick after P&L update
        if any(getattr(self._r.config.mtm, _s).enabled for _s in ("account", "strategy", "manual")):
            await self._r._evaluate_mtm()

        # PNL-B: per-row (trade-keyed) PAPER SL/TARGET evaluation — runs after the
        # floating P&L update above so it reads fresh t.floating_pnl (no recompute).
        await self._r._evaluate_row_risk_controls(now)

    async def _evaluate_row_risk_controls(self, now: "datetime") -> None:
        """PNL-B — per-row PAPER SL/TARGET evaluator (tick loop).

        Reads cached controls (trade_id -> {sl, target}), refreshed on a ~30s cadence.
        For each active SIGNAL trade with controls: TARGET first (floating_pnl >= target
        → ROW_TARGET_HIT) else SL (floating_pnl <= sl → ROW_SL_HIT). Uses t.floating_pnl
        directly (rupees) — NO recompute. Delegates close to close_strategy_trade_by_id().
        Does not touch MTM, account halt, entry gates, or any other trade.
        """
        # LIVE-13 — per-row SL/TARGET now works in LIVE too: close_strategy_trade_by_id
        # routes to the broker square-off (_live_squareoff_row), and that path's
        # exit-pending guard prevents duplicate exit submits between submit and fill.
        # (No early-return skip for LIVE anymore.)

        # Refresh cache on a ~30s cadence (mirror MTM manual cache).
        self._r._row_risk_eval_tick += 1
        if self._r._row_risk_eval_tick == 1 or self._r._row_risk_eval_tick % 30 == 0:
            try:
                from db.models import load_all_row_risk_controls
                self._r._row_risk_cache = await load_all_row_risk_controls()
            except Exception as exc:
                logger.warning("ROW_RISK_CACHE_REFRESH_FAILED | %s", exc)

        if not self._r._row_risk_cache:
            return

        # Snapshot active SIGNAL trades; close mutates active_trades so iterate a copy.
        for t in list(self._r.state.active_trades):
            if not getattr(t, "is_active", False):
                continue
            origin = getattr(t, "origin_type", None)
            origin_val = origin.value if hasattr(origin, "value") else str(origin)
            if origin_val != "SIGNAL":
                continue

            controls = self._r._row_risk_cache.get(t.trade_id)
            if not controls:
                continue

            sl = controls.get("sl")
            target = controls.get("target")
            if sl is None and target is None:
                continue

            pnl = getattr(t, "floating_pnl", None)
            if pnl is None:
                continue

            strike = self._r.strikes.get(t.strike_label)
            if strike is None:
                continue
            # Opening Trade Mode: leg-aware settlement (floating_pnl is already
            # leg-priced via the MTM sync above); STR keeps strike.close.
            from app.strategy.leg_pricing import resolve_exit_price
            exit_price = resolve_exit_price(strike, t, strike.close)

            # TARGET first (LOCKED DECISION 2).
            if target is not None and pnl >= target:
                logger.info(
                    f"TICK_ROW_TGT | trade_id={t.trade_id} | pnl={round(pnl, 2)} | threshold={target}"
                )
                result = await self._r.close_strategy_trade_by_id(
                    t.trade_id, "ROW_TARGET_HIT", exit_price, now
                )
                if result.get("status") != "success":
                    logger.warning(
                        "ROW_TGT_CLOSE_FAILED | trade_id=%s | %s",
                        t.trade_id, result.get("code"),
                    )
                else:
                    # Drop from cache so we don't re-attempt on a closed trade this cycle.
                    self._r._row_risk_cache.pop(t.trade_id, None)
                continue

            if sl is not None and pnl <= sl:
                logger.info(
                    f"TICK_ROW_SL | trade_id={t.trade_id} | pnl={round(pnl, 2)} | threshold={sl}"
                )
                result = await self._r.close_strategy_trade_by_id(
                    t.trade_id, "ROW_SL_HIT", exit_price, now
                )
                if result.get("status") != "success":
                    logger.warning(
                        "ROW_SL_CLOSE_FAILED | trade_id=%s | %s",
                        t.trade_id, result.get("code"),
                    )
                else:
                    self._r._row_risk_cache.pop(t.trade_id, None)

    def tick_feed_status(self, now: datetime | None = None,
                         stale_threshold_sec: int = TICK_STALE_WARN_SEC) -> dict:
        """Backend-owned tick-feed health truth (read-only). Used by both the health
        endpoint and the reconnect watchdog so they cannot diverge.

        usable = WS connected AND subscribed symbols exist AND NOT all/majority stale
                 AND no unresolved WS error. Connected-socket alone never implies usable.
        """
        now = now or datetime.now(MARKET_TZ)
        subs = list(self._r._ws_subscribed_symbols)
        sub_count = len(subs)

        # Single handshake-truth authority (fail-closed).
        ws_connected = ws_handshake_confirmed(self._r._ws)

        stale: list[str] = []
        worst_age: float | None = None
        never_ticked = 0
        for s in subs:
            recv = self._r._tick_received_at_cache.get(s)
            if recv is None:
                never_ticked += 1
                stale.append(s)
                continue
            r = recv if recv.tzinfo else recv.replace(tzinfo=MARKET_TZ)
            age = (now - r).total_seconds()
            if worst_age is None or age > worst_age:
                worst_age = age
            if age > stale_threshold_sec:
                stale.append(s)

        stale_count = len(stale)
        all_stale = sub_count > 0 and stale_count == sub_count
        majority_stale = sub_count > 0 and (stale_count * 2 >= sub_count)
        has_error = self._r._ws_last_error is not None

        usable = (
            ws_connected
            and sub_count > 0
            and not majority_stale
            and not has_error
        )
        return {
            "ws_connected": ws_connected,
            "subscribed_count": sub_count,
            "stale_symbols": stale,
            "stale_count": stale_count,
            "never_ticked_count": never_ticked,
            "all_stale": all_stale,
            "majority_stale": majority_stale,
            "worst_tick_age_sec": (round(worst_age, 1) if worst_age is not None else None),
            "has_error": has_error,
            "usable": usable,
        }

    def _tick_age(self, sym: str, now: datetime | None = None) -> float | None:
        """Seconds since the last tick for *sym*, or None if it never ticked."""
        recv = self._r._tick_received_at_cache.get(sym)
        if recv is None:
            return None
        now = now or datetime.now(MARKET_TZ)
        r = recv if recv.tzinfo else recv.replace(tzinfo=MARKET_TZ)
        return (now - r).total_seconds()

    def _sym_tick_fresh(self, sym: str, now: datetime | None = None) -> bool:
        """A symbol is fresh only if it ticked within TICK_TRADE_BLOCK_SEC. Never
        ticked (None) is NOT fresh — fail closed."""
        age = self._r._tick_age(sym, now)
        return age is not None and age <= TICK_TRADE_BLOCK_SEC

    def _strike_tick_fresh(self, label: "StrikeLabel", now: datetime | None = None) -> bool:
        """Strike is fresh only if BOTH CE and PE legs are fresh. Used to freeze
        trading per strike. Returns False if the strike/symbols are unknown."""
        from app.strategy.data_engine import build_fyers_symbol
        strike = self._r.strikes.get(label)
        if strike is None or strike.strike_price <= 0:
            return False
        now = now or datetime.now(MARKET_TZ)
        ce = build_fyers_symbol(self._r.config.index.value, strike.strike_price, "CE",
                                self._r.config.expiry_yy, self._r.config.expiry_mm, self._r.config.expiry_dd)
        pe = build_fyers_symbol(self._r.config.index.value, strike.strike_price, "PE",
                                self._r.config.expiry_yy, self._r.config.expiry_mm, self._r.config.expiry_dd)
        return self._r._sym_tick_fresh(ce, now) and self._r._sym_tick_fresh(pe, now)

    def _global_trading_blocked(self, now: datetime | None = None) -> bool:
        """True when ALL subscribed symbols are stale → block trading across every
        strike (decision #7). Reuses the existing health truth so the trade gate and
        health endpoint cannot diverge."""
        st = self._r.tick_feed_status(now, stale_threshold_sec=TICK_TRADE_BLOCK_SEC)
        return bool(st.get("all_stale"))

    def _trading_frozen_for(self, label: "StrikeLabel", now: datetime | None = None) -> bool:
        """The one predicate every Phase 1 trade gate calls: trading is frozen for a
        strike when the global feed is all-stale OR this strike's ticks are stale.
        Fail-closed: any uncertainty → frozen (no trade).

        Replay/restart/backfill safety: the gate is INACTIVE unless live market data is
        armed (WS subscribed). In replay/backfill/unit tests `_market_data_armed` is
        False, so this always returns False there — preserving deterministic replay and
        restart parity. Live signal entries are gated only when ticks are genuinely
        expected."""
        if not self._r._market_data_armed:
            return False
        now = now or datetime.now(MARKET_TZ)
        return self._r._global_trading_blocked(now) or not self._r._strike_tick_fresh(label, now)

    def _tick_feed_watchdog(self, now: datetime) -> None:
        """Reconnect + resubscribe when the live tick feed goes stale during market hours.

        Health-only: it does NOT alter candle construction, indicators, signals, entries,
        exits, or P&L — it only restores a dead tick feed by closing and recreating the WS
        (which resubscribes the current expected symbols via _start_ws). Conservatively
        guarded against spam (cooldown, already-reconnecting, market-open, subscriptions).
        """
        # Guards: do not reconnect when not appropriate.
        if self._r._ws_reconnecting:
            return
        # Phase B3 — gate on MARKET-DATA armed (WS subscribed). Strategy warmup state
        # is irrelevant here: if WS is supposed to be up but ticks went stale, we want
        # to reconnect regardless of whether indicators are seeded.
        if not self._r._market_data_armed:
            return
        if not self._r._is_market_hours(now):
            return
        if not self._r._ws_subscribed_symbols:
            return

        status = self._r.tick_feed_status(now)
        worst = status["worst_tick_age_sec"]

        # Trigger: ALL subscribed symbols stale beyond the reconnect threshold.
        # Two cases: (a) symbols ticked then went silent (worst age > threshold);
        # (b) no symbol ever ticked but we have been connected long enough.
        trigger = False
        if status["all_stale"]:
            if worst is not None and worst > WS_RECONNECT_STALE_SEC:
                trigger = True
            elif worst is None and self._r._ws_last_connect_at is not None:
                since_connect = (now - self._r._ws_last_connect_at).total_seconds()
                trigger = since_connect > WS_RECONNECT_STALE_SEC
        if not trigger:
            return

        # Cooldown: do not retry more often than WS_RECONNECT_COOLDOWN_SEC.
        last_attempt = self._r._ws_last_reconnect_attempt_at
        if last_attempt is not None and (now - last_attempt).total_seconds() < WS_RECONNECT_COOLDOWN_SEC:
            return

        self._r._ws_reconnecting = True
        self._r._ws_last_reconnect_attempt_at = now
        reason = (
            f"all_stale stale={status['stale_count']}/{status['subscribed_count']} "
            f"worst_tick_age_sec={worst}"
        )
        logger.warning(
            f"WS_RECONNECT_STALE_TICKS | subscribed={status['subscribed_count']} "
            f"| stale={status['stale_count']} | worst_tick_age_sec={worst} "
            f"| last_error={self._r._ws_last_error}"
        )
        try:
            self._r._stop_ws()
            self._r._start_ws()   # rebuilds the socket and resubscribes current expected symbols
            self._r._ws_reconnect_count += 1
            self._r._ws_last_reconnect_at = datetime.now(MARKET_TZ)
            self._r._ws_last_reconnect_reason = reason
            # _ws_last_error is NOT cleared here. Clearing it on every attempt wiped
            # the 502/503 evidence and made a dead feed read as recovered; the honest
            # clear already happens in the tick loop when a real frame arrives.
            if ws_handshake_confirmed(self._r._ws):
                logger.info(
                    f"WS_RECONNECT_DONE | count={self._r._ws_reconnect_count} "
                    f"| resubscribed={self._r._ws_subscribed_count}"
                )
            else:
                logger.warning(
                    f"WS_RECONNECT_FAILED | count={self._r._ws_reconnect_count} "
                    f"| resubscribed={self._r._ws_subscribed_count} "
                    f"| handshake not confirmed | last_error={self._r._ws_last_error}"
                )
        except Exception as e:  # noqa: BLE001 — watchdog must never crash the tick loop
            logger.error(f"WS_RECONNECT_ERROR | {e}", exc_info=True)
        finally:
            self._r._ws_reconnecting = False

