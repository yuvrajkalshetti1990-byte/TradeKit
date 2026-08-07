"""
MarketOpenEntryService (LIVE-25) — sole owner of the market-open (ignore_logic /
forced) entry workflow.

Replaces the forced-entry block that previously lived inside
``TickProcessor._tick_update`` (LIVE-21/22 exceptions accumulated there). Single
responsibility: once the configured start time is reached and the forced-entry
checkbox (``ignore_logic``) is on, execute the market-open straddle for each
in-scope flat strike AS SOON AS both legs have a valid current-session tick,
then hand off to the existing entry path (``runner._execute_entry`` →
ExecutionService — the single execution boundary). Nothing else.

Semantics (operator-approved 2026-07-10):
  * ARM at ``config.<side>.start_time`` — parsed INCLUDING seconds. (The old
    ``_is_within_timed_entry_window`` silently dropped seconds: a configured
    "09:15:40" armed a 09:15:00–09:15:07 window. Fixed here.)
  * WAIT up to ``MARKET_OPEN_TICK_WAIT_SEC`` for both legs' session-tick
    validity (``ce/pe_session_tick_valid`` — captured by TickProcessor tick
    ingestion; validity rules unchanged: ltt >= 09:15 IST today AND
    vol_traded_today > 0). The old 7s window meant a slow feed at open
    permanently skipped the entry.
  * ENTRY PRICE = live CE+PE LTP at the execution moment (both legs are fresh
    by construction — the tick freshness gate runs before this service). In
    LIVE the broker fill locks the real price via the poller as before.
  * EXPIRE loudly at the deadline: ``forced_entry_used=True`` + a terminal
    decision record. One-shot per strike per session is preserved exactly —
    after used=True, normal signal entries proceed per frozen entry_engine.

Ownership boundaries (DO NOT blur):
  * Tick ingestion, freshness gates, session-tick validity capture, day-open
    anchors: TickProcessor / DayOpenService — NOT here.
  * Entry permission logic: frozen ``entry_engine.can_enter_short/long`` —
    consulted, never reimplemented.
  * Execution: ``runner._execute_entry`` → ExecutionService. This service
    never touches a broker and never builds orders.
  * Normal signal entries, exits, replay, restart, day-open: untouched.

Stateless collaborator idiom (Phase 7): instantiated per call over the runner;
ALL durable state lives on the runner (``_moe_runtime``) / StrikeState
(``forced_entry_used`` — persistence unchanged).

Every terminal outcome emits ONE structured ``MARKET_OPEN_ENTRY_DECISION`` line
with the full fact set, so any future "why didn't it enter" is a 10-second log
read, not a forensic session.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from app.models.market_model import is_trading_session
from app.strategy.entry_engine import (
    can_enter_short, can_enter_long, is_in_session, can_long_start, can_short_start,
)
from app.strategy.signal_engine import SignalResult
from app.strategy.types import StrikeLabel, TradeSource
from app.strategy.utils import MARKET_TZ
from app.strategy.config import resolve_max_trades

logger = logging.getLogger("app.strategy.strategy_runner")

# How long after start_time the service keeps waiting for valid CE+PE session
# ticks before giving up (loudly). Bounded so a mid-session feed recovery can
# never fire a "market open" entry hours late.
MARKET_OPEN_TICK_WAIT_SEC: int = 120


def parse_start_time(now: datetime, start_time_str: str | None) -> datetime | None:
    """Config start time → aware datetime today (IST). Accepts HH:MM and
    HH:MM:SS — SECONDS ARE HONOURED. Returns None on unparseable input."""
    if not start_time_str:
        return None
    clean = str(start_time_str).replace(":", "").strip()
    if len(clean) < 4 or not clean[:4].isdigit():
        return None
    h, m = int(clean[:2]), int(clean[2:4])
    s = int(clean[4:6]) if len(clean) >= 6 and clean[4:6].isdigit() else 0
    ist = now.astimezone(MARKET_TZ) if now.tzinfo else now.replace(tzinfo=MARKET_TZ)
    try:
        return ist.replace(hour=h, minute=m, second=s, microsecond=0)
    except ValueError:
        return None


class MarketOpenEntryService:
    """Stateless logic owner over a StrategyRunner (``self._r``)."""

    def __init__(self, runner: Any) -> None:
        self._r = runner

    # ── durable per-session bookkeeping (on the runner, date-rolled) ─────────
    def _rt(self, now: datetime) -> dict:
        rt = getattr(self._r, "_moe_runtime", None)
        today = now.strftime("%Y-%m-%d")
        if rt is None or rt.get("date") != today:
            rt = {"date": today, "armed_logged": set(), "wait_logged": set(),
                  "decided": set()}
            self._r._moe_runtime = rt
        return rt

    def _decision(self, *, side: str, label: StrikeLabel, strike: Any, now: datetime,
                  start_dt: datetime | None, deadline: datetime | None,
                  outcome: str, detail: str, entry_price: float | None = None) -> None:
        """The single terminal decision record — one line, all facts."""
        # LIVE-26 — keep the same terminal record in _moe_runtime (memory-only
        # observability for /market-data/health). No behavior depends on it.
        rt = self._rt(now)
        rt["decided"].add((label.value, side))
        rt.setdefault("decisions", {})[f"{label.value}:{side}"] = {
            "outcome": outcome, "detail": detail, "entryPrice": entry_price,
            "at": now.isoformat(),
        }
        logger.info(
            "MARKET_OPEN_ENTRY_DECISION | side=%s | strike=%s | outcome=%s | detail=%s | "
            "now=%s | start=%s | deadline=%s | entry_price=%s | "
            "ce_session_valid=%s | pe_session_valid=%s | "
            "ce_first_ltp=%s | pe_first_ltp=%s | ce_first_ltt=%s | pe_first_ltt=%s | "
            "forced_entry_used=%s",
            side, label.value, outcome, detail,
            now.isoformat(),
            start_dt.isoformat() if start_dt else None,
            deadline.isoformat() if deadline else None,
            entry_price,
            strike.ce_session_tick_valid, strike.pe_session_tick_valid,
            strike.ce_first_session_ltp, strike.pe_first_session_ltp,
            strike.ce_first_session_ltt, strike.pe_first_session_ltt,
            strike.forced_entry_used,
        )

    # ── per-tick evaluation (called from TickProcessor after freshness gates) ─
    async def on_tick(self, *, label: StrikeLabel, strike: Any, strike_cfg: Any,
                      bar: Any, ce_ltp: float, pe_ltp: float, now: datetime) -> None:
        """Evaluate the market-open entry for one strike on one fresh tick.

        Preconditions guaranteed by the caller (TickProcessor): market data armed,
        market hours, CE+PE quotes present and tick-fresh (TICK_GATE passed).
        Everything else — timing, waiting, one-shot, permission, execution — is
        owned here.
        """
        # One-shot / position guards (cheap, every tick).
        #
        # forced_entry_used semantics (Project A2 documentation — no behavior change):
        # this flag is ONE-SHOT PER STRIKE PER SESSION and SIDE-AGNOSTIC. It is set
        # True the moment a market-open (ignore_logic) entry ENTERs, EXPIREs, or is
        # BLOCKED_TIME_EXIT for this strike — and each of those outcomes emits a
        # MARKET_OPEN_ENTRY_DECISION line carrying forced_entry_used. Consequence
        # (PLAN §4.4): if SHORT force-enters strike A, exits, and LONG later selects
        # A intraday, LONG's forced entry on A is suppressed here because the flag is
        # already consumed. That suppression is intentional and fail-safe (it can only
        # skip an entry, never duplicate one); it is explainable from the EARLIER
        # decision line that recorded the flag's consumption for this strike. Kept
        # singular in Project A by decision — a per-side flag is deferred (PLAN §4.4).
        if not strike.is_flat or strike.forced_entry_used:
            return
        if not (is_in_session(now) and is_trading_session(now)):
            return
        if self._r._mtm_halted.get("account"):
            return

        rt = self._rt(now)
        if await self._evaluate_side(
                side="SHORT", label=label, strike=strike, strike_cfg=strike_cfg,
                bar=bar, ce_ltp=ce_ltp, pe_ltp=pe_ltp, now=now, rt=rt):
            return
        await self._evaluate_side(
            side="LONG", label=label, strike=strike, strike_cfg=strike_cfg,
            bar=bar, ce_ltp=ce_ltp, pe_ltp=pe_ltp, now=now, rt=rt)

    async def _evaluate_side(self, *, side: str, label: StrikeLabel, strike: Any,
                             strike_cfg: Any, bar: Any, ce_ltp: float, pe_ltp: float,
                             now: datetime, rt: dict) -> bool:
        """Returns True when a terminal action happened (entered / expired)."""
        leg = self._r.config.short if side == "SHORT" else self._r.config.long
        if not getattr(leg, "ignore_logic", False) or not getattr(leg, "enabled", False):
            return False

        start_dt = parse_start_time(now, leg.start_time)
        if start_dt is None:
            return False
        if now < start_dt:
            return False  # not armed yet
        deadline = start_dt + timedelta(seconds=MARKET_OPEN_TICK_WAIT_SEC)
        key = (label, side)

        # ── permission: frozen entry_engine decides eligibility (unchanged) ──
        session_active = is_in_session(now)
        if side == "SHORT":
            scope_ok = (leg.scope.is_in_scope(label.value)
                        if leg.restrict_scope else True)
            _, reason = can_enter_short(
                sell_cond=False,
                lSig=strike.lSig, lSigLong=strike.lSigLong,
                cnt_short=strike.cnt_short,
                short_en=leg.enabled, strike_en=strike_cfg.enabled,
                max_short_trades=resolve_max_trades(self._r.config, label, False),
                restrict_scope=leg.restrict_scope, scope_allowed=scope_ok,
                in_session=session_active,
                can_short_start=can_short_start(now, leg.start_time),
                day_enabled=leg.days.is_enabled(now.weekday()),
                ignore_logic=leg.ignore_logic,
                forced_entry_used=strike.forced_entry_used,
            )
            eligible = reason == "short_entry_ignore_logic"
        else:
            scope_ok = (leg.scope.is_in_scope(label.value)
                        if leg.restrict_scope else True)
            _, reason = can_enter_long(
                close=ce_ltp + pe_ltp,
                ema=bar.ema or 0.0, vwma=bar.vwma or 0.0, vwap=bar.vwap or 0.0,
                adx=strike.indicators.adx if strike.indicators else 0.0,
                adx_threshold=leg.adx_threshold,
                t_type="Buy CE", regime="WAIT",  # placeholders; bypassed by ignore_logic
                lSig=strike.lSig, lSigLong=strike.lSigLong,
                cnt_long=strike.cnt_long,
                long_en=leg.enabled, strike_en=strike_cfg.enabled,
                max_long_trades=resolve_max_trades(self._r.config, label, True),
                restrict_scope=leg.restrict_scope, scope_allowed=scope_ok,
                use_strict_long=leg.strict_entry,
                in_session=session_active,
                can_long_start=can_long_start(now, leg.start_time),
                current_time=now,
                day_enabled=leg.days.is_enabled(now.weekday()),
                ignore_logic=leg.ignore_logic,
                forced_entry_used=strike.forced_entry_used,
            )
            eligible = reason == "long_entry_ignore_logic"
        if not eligible:
            return False

        # ── deadline: expire loudly, one-shot (mirrors old window-expired path) ─
        if now > deadline:
            strike.forced_entry_used = True
            self._decision(side=side, label=label, strike=strike, now=now,
                           start_dt=start_dt, deadline=deadline, outcome="EXPIRED",
                           detail=f"no valid CE+PE session ticks within "
                                  f"{MARKET_OPEN_TICK_WAIT_SEC}s of start")
            return True

        # ── wait for both legs' current-session validity (snapshot guard etc.) ─
        if not (strike.ce_session_tick_valid and strike.pe_session_tick_valid):
            if key not in rt["wait_logged"]:
                rt["wait_logged"].add(key)
                logger.info(
                    "MARKET_OPEN_ENTRY_WAITING | side=%s | strike=%s | "
                    "ce_valid=%s | pe_valid=%s | now=%s | deadline=%s",
                    side, label.value, strike.ce_session_tick_valid,
                    strike.pe_session_tick_valid, now.strftime("%H:%M:%S"),
                    deadline.strftime("%H:%M:%S"),
                )
            return False

        # ── execute: one-shot mark first (exactly as the old path did) ────────
        strike.forced_entry_used = True
        te_blocked, te_reason = self._r._entry_blocked_by_time_exit(side, now)
        if te_blocked:
            self._decision(side=side, label=label, strike=strike, now=now,
                           start_dt=start_dt, deadline=deadline,
                           outcome="BLOCKED_TIME_EXIT", detail=te_reason)
            return True

        entry_price = round(ce_ltp + pe_ltp, 2)  # live price at execution (approved)

        # ── Opening Trade Mode (docs/IMPL_PLAN_OPENING_TRADE_MODE.md) ──────────
        # override_entry_price stays the COMBINED price (Pine decision anchors
        # ep/epLong/hh live on the synthetic series — audit v2.1 §9 Option A).
        # The TRADE row prices at the selected leg's captured LTP. BOTH → both
        # values identical to today (byte-identical behavior).
        from app.strategy.config import opening_option_type
        from app.strategy.leg_pricing import select_leg_ltp
        from app.strategy.types import OptionType
        _opening_mode = getattr(leg, "opening_trade_mode", "BOTH")
        _opt_type = opening_option_type(_opening_mode)
        _trade_price: float | None = None
        if _opt_type is not OptionType.STR:
            _leg_ltp = select_leg_ltp(_opt_type, ce_ltp, pe_ltp)
            if _leg_ltp is None:
                # Fail-closed: latch already consumed above (existing semantics).
                self._decision(side=side, label=label, strike=strike, now=now,
                               start_dt=start_dt, deadline=deadline,
                               outcome="BLOCKED_LEG_PRICE_UNAVAILABLE",
                               detail=f"openingTradeMode={_opening_mode} leg LTP missing")
                return True
            _trade_price = round(_leg_ltp, 2)

        dummy = SignalResult(buy=(side == "LONG"), sell=(side == "SHORT"),
                             trig="FORCED_TICK")
        self._decision(side=side, label=label, strike=strike, now=now,
                       start_dt=start_dt, deadline=deadline, outcome="ENTER",
                       detail="both legs session-valid and tick-fresh",
                       entry_price=(_trade_price if _trade_price is not None else entry_price))
        await self._r._execute_entry(
            label, dummy, TradeSource.LIVE, now, bar,
            override_entry_price=entry_price, is_forced_entry=True,
            opening_mode=_opening_mode, opening_trade_price=_trade_price,
        )
        return True
