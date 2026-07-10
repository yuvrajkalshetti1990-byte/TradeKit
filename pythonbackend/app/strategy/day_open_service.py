"""
DayOpenService — single owner of day-open acquisition, confirmation, and
restoration (architecture modernization Phase 5; ARCHITECTURE.md invariant I7,
ownership map §11).

Owns: the provisional 09:15 tick anchor, the broker option-open acquisition,
the 09:18 finalized-candle confirmation/correction, the generic session-open
anchor, and the 09:15-open lookup helper. Health/diagnostics remain the
day_open_source / day_open_confirmed / day_open_mismatch fields ON StrikeState,
surfaced via /table-snapshot (openReliable, dayOpen*).

Extraction contract (behavior-preserving):
- Bodies moved VERBATIM from StrategyRunner; sole mechanical substitution
  ``self.`` -> ``self._r.``. Day-open STATE stays on StrikeState (per-strike),
  exactly as before; the runner keeps thin delegates so existing callers and
  tests (tests/test_day_open_acquisition.py) are unchanged.
- LIVE-21 immutability invariant (CLAUDE.md §13.5) is inherited unchanged:
  these paths write ONLY day_open* metadata and OHLC — never strike.ep,
  strike.ll, trade.entry_price, trade.trigger, SL/target, current_trade_id.
  Do not add trade-field writes here.
- Logger name is kept as app.strategy.strategy_runner so DAY_OPEN_* log lines
  are byte-identical.
"""

from __future__ import annotations

import asyncio
import logging
import math
from datetime import datetime, timedelta
from typing import Any

from app.strategy.types import STRIKE_ORDER
from app.strategy.utils import MARKET_TZ

logger = logging.getLogger("app.strategy.strategy_runner")


class DayOpenService:
    """Stateless logic owner over a StrategyRunner (``self._r``)."""

    def __init__(self, runner: Any) -> None:
        self._r = runner

    async def _apply_confirmed_day_open(
        self,
        label,
        strike,
        *,
        day_open: float,
        ce_day_open: float | None,
        pe_day_open: float | None,
        source: str,
        now: datetime,
        mismatch: bool = False,
    ) -> None:
        """LIVE-23 — single owner of day-open CONFIRMATION + immediate persistence.

        The ONLY place that (a) writes the confirmed runtime day_open* fields,
        (b) marks day_open_confirmed=True, and (c) immediately persists the
        StrikeState row via save_strike_state. Every confirmed acquisition path
        (REST 09:15 1-min candle, corroborated broker open, finalized-candle
        recovery, session anchor) must flow through here. Immediate persistence
        is what makes a 09:15–09:18 restart recoverable: before LIVE-23 the
        first save_strike_state only happened in bar processing (~09:18), so a
        restart in that window lost the runtime-only confirmed day_open. The
        later bar-processor persistence becomes a harmless INSERT OR REPLACE of
        the same data.

        Never call this for provisional values — provisional anchors
        (confirmed=False) are display-only and must never be persisted.
        """
        strike.day_open = day_open
        strike.ce_day_open = ce_day_open
        strike.pe_day_open = pe_day_open
        strike.day_open_source = source
        strike.day_open_confirmed = True
        strike.day_open_mismatch = mismatch
        strike.day_open_timestamp = now.isoformat()
        try:
            from db.models import save_strike_state
            _date_str = now.strftime("%Y-%m-%d")
            await save_strike_state(strike.strike_price, strike.to_dict(), _date_str)
            logger.info(
                f"DAY_OPEN_PERSISTED | strike={label.value} | source={source} | "
                f"confirmed=True | day_open={day_open} | date={_date_str}"
            )
        except Exception as exc:  # noqa: BLE001 — persistence failure must never break the tick loop
            # Runtime state above is already set; on failure behavior degrades to the
            # pre-LIVE-23 runtime-only anchor (bar processing re-persists at ~09:18).
            logger.warning(
                f"DAY_OPEN_PERSIST_FAILED | strike={label.value} | source={source} | err={exc}"
            )

    @staticmethod
    def _find_0915_open(rows) -> float | None:
        """OPEN of the 09:15:00 bar from a Fyers history result, else None."""
        if isinstance(rows, dict):
            rows = rows.get("candles") or rows.get("data") or []
        for c in (rows or []):
            try:
                if isinstance(c, dict):
                    if "09:15:00" in str(c.get("date", "")):
                        return round(float(c["open"]), 2)
                else:  # [epoch, open, high, low, close, volume]
                    ts = datetime.fromtimestamp(int(c[0]), MARKET_TZ)
                    if ts.hour == 9 and ts.minute == 15 and ts.second == 0:
                        return round(float(c[1]), 2)
            except Exception:
                continue
        return None

    async def _acquire_candle_0915_open(self, now: datetime) -> None:
        # Window: ~09:15:03 → 09:16:59 (the 1-min 09:15 bar's open is fixed at the
        # first 09:15:00 trade; we poll until Fyers serves it). Throttled to ~2s so
        # the serialized history endpoint is not saturated. Only un-confirmed strikes.
        if now.hour != 9 or now.minute < 15 or now.minute > 16:
            return
        # LIVE-13 follow-up: acquisition is DATA-DRIVEN, not clock-driven. No fixed
        # head-start delay (the old `now.second < 3` gate let the broker open_price
        # win the 09:15:00-02 race and lock the strike before the candle could be
        # tried). We poll from 09:15:00 onward and retry until Fyers serves the
        # 09:15 1-min bar; the throttle below only rate-limits the serialized
        # history endpoint between retries — it is not a delay on acquisition.
        _last = getattr(self._r, "_last_candle0915_attempt", None)
        if _last is not None and (now - _last).total_seconds() < 2.0:
            return
        self._r._last_candle0915_attempt = now

        pending = []
        for label in STRIKE_ORDER:
            s = self._r.strikes.get(label)
            sc = self._r._get_strike_config(label)
            if s is None or sc is None or not sc.enabled or s.strike_price <= 0:
                continue
            if s.day_open_confirmed:  # already owned by candle/broker/finalized
                continue
            pending.append(label)
        if not pending:
            return

        from app.models.fyers_model import fetch_symbol_history
        from app.strategy.data_engine import build_fyers_symbol
        today = now.strftime("%Y-%m-%d")
        for label in pending:
            s = self._r.strikes[label]
            ce_sym = build_fyers_symbol(self._r.config.index.value, s.strike_price, "CE",
                                        self._r.config.expiry_yy, self._r.config.expiry_mm, self._r.config.expiry_dd)
            pe_sym = build_fyers_symbol(self._r.config.index.value, s.strike_price, "PE",
                                        self._r.config.expiry_yy, self._r.config.expiry_mm, self._r.config.expiry_dd)
            try:
                ce_rows, pe_rows = await asyncio.gather(
                    fetch_symbol_history(ce_sym, resolution="1", range_from=today, range_to=today),
                    fetch_symbol_history(pe_sym, resolution="1", range_from=today, range_to=today),
                )
            except Exception as exc:  # noqa: BLE001 — never break the tick loop
                logger.info(f"CANDLE_0915_OPEN_PENDING | strike={label.value} | reason=FETCH_ERROR:{type(exc).__name__}")
                continue
            ce_o = self._r._find_0915_open(ce_rows)
            pe_o = self._r._find_0915_open(pe_rows)
            if ce_o is None or ce_o <= 0 or pe_o is None or pe_o <= 0:
                continue  # bar not served yet — retry next sweep
            await self._apply_confirmed_day_open(
                label, s,
                day_open=round(ce_o + pe_o, 2), ce_day_open=ce_o, pe_day_open=pe_o,
                source="REST_CANDLE_0915", now=now,
            )
            logger.info(
                f"ANCHOR_ACQUIRED [CANDLE_0915_1MIN_OPEN] [{label.value}]: "
                f"ce={ce_o:.2f} pe={pe_o:.2f} day_open={s.day_open:.2f} "
                f"acquiredAt={now.strftime('%H:%M:%S')} confirmed=True — "
                f"finalized 09:18 candle will corroborate"
            )

    async def _acquire_broker_option_open(self, now: datetime) -> None:
        # Window: 09:15:00 onward only (no pre-open open_price — that is yesterday's).
        if (now.hour < 9) or (now.hour == 9 and now.minute < 15):
            return

        # Strikes still needing broker open: enabled, priced, not already broker-owned.
        pending_labels = []
        for label in STRIKE_ORDER:
            s = self._r.strikes.get(label)
            sc = self._r._get_strike_config(label)
            if s is None or sc is None or not sc.enabled or s.strike_price <= 0:
                continue
            # Never overwrite an already-confirmed anchor (LIVE_TICK_0915_CONFIRMED, a
            # corroborated broker open, or any finalized/REST candle source all set
            # confirmed=True). Also skip a broker open already set this session (confirmed or
            # not) — its confirmation is upgraded later by the finalized-candle reconciliation,
            # not by re-running this acquirer.
            if s.day_open_confirmed or s.day_open_source in (
                "BROKER_OPTION_OPEN_0915", "BROKER_OPTION_OPEN_0915_PROVISIONAL"
            ):
                continue
            pending_labels.append(label)
        if not pending_labels:
            return

        from app.strategy.data_engine import build_fyers_symbol

        sym_map = {}
        all_syms = []
        for label in pending_labels:
            s = self._r.strikes[label]
            ce = build_fyers_symbol(self._r.config.index.value, s.strike_price, "CE",
                                    self._r.config.expiry_yy, self._r.config.expiry_mm, self._r.config.expiry_dd)
            pe = build_fyers_symbol(self._r.config.index.value, s.strike_price, "PE",
                                    self._r.config.expiry_yy, self._r.config.expiry_mm, self._r.config.expiry_dd)
            sym_map[label] = (ce, pe)
            all_syms.extend([ce, pe])

        try:
            from app.models.fyers_model import fetch_quotes
            resp = await asyncio.to_thread(fetch_quotes, all_syms, False)
        except Exception as exc:  # noqa: BLE001 — never break the tick loop
            logger.warning(f"BROKER_OPTION_OPEN_PENDING | reason=QUOTE_FETCH_FAILED | err={exc}")
            return
        if not resp or resp.get("s") != "ok" or not resp.get("d"):
            logger.warning("BROKER_OPTION_OPEN_PENDING | reason=QUOTE_PAYLOAD_MISSING")
            # Broker quote batch failed — still attempt finalized-candle recovery for
            # any provisional pending strike that has its 09:15 candle in _finalized_ohlc.
            # This is the same recovery as the per-strike Case 1 path; we run it here
            # because the early return would otherwise skip the per-strike loop entirely.
            _today = now.date()
            for _rl in pending_labels:
                _rs = self._r.strikes[_rl]
                if _rs.day_open_source == "FINALIZED_CANDLE_0915_RECOVERY":
                    continue
                _rfin = self._r._finalized_0915_candle(_rl, _today)
                if _rfin is not None and _rfin.get("open") is not None:
                    await self._apply_confirmed_day_open(
                        _rl, _rs,
                        day_open=round(float(_rfin["open"]), 2),
                        ce_day_open=_rfin.get("ce_open", _rs.ce_day_open),
                        pe_day_open=_rfin.get("pe_open", _rs.pe_day_open),
                        source="FINALIZED_CANDLE_0915_RECOVERY", now=now,
                    )
                    logger.warning(
                        f"BROKER_OPTION_OPEN_RECOVERY_USED | strike={_rl.value} | "
                        f"finalizedOpen={_rs.day_open:.2f} | reason=QUOTE_PAYLOAD_MISSING_RECOVERY"
                    )
            return
        qmap = {d.get("n"): (d.get("v") or {}) for d in resp["d"] if isinstance(d, dict)}

        _today = now.date()

        def _f(x):
            try:
                v = float(x)
                return v if math.isfinite(v) else None
            except (TypeError, ValueError):
                return None

        def _tt_today(v: dict) -> bool:
            # FYERS option quote `tt` behaves like a SESSION DATE-STAMP (midnight UTC
            # of the session), NOT a live last-trade epoch — so we check its DATE,
            # never an age. Absent tt cannot disprove freshness (volume guard covers it).
            tt = v.get("tt")
            if not tt:
                return True
            try:
                return datetime.fromtimestamp(int(tt), MARKET_TZ).date() == _today
            except (OSError, OverflowError, ValueError):
                return False

        for label in pending_labels:
            ce_sym, pe_sym = sym_map[label]
            strike = self._r.strikes[label]
            cev = qmap.get(ce_sym)
            pev = qmap.get(pe_sym)
            reason = None
            ce_o = pe_o = None
            ce_v = pe_v = 0
            if cev is None or pev is None:
                reason = "SYMBOL_MISMATCH" if (ce_sym not in qmap or pe_sym not in qmap) else "QUOTE_PAYLOAD_MISSING"
            else:
                ce_o = _f(cev.get("open_price"))
                pe_o = _f(pev.get("open_price"))
                ce_v = int(_f(cev.get("volume")) or 0)
                pe_v = int(_f(pev.get("volume")) or 0)
                if ce_o is None or ce_o <= 0:
                    reason = "CE_OPEN_MISSING"
                elif pe_o is None or pe_o <= 0:
                    reason = "PE_OPEN_MISSING"
                elif ce_v <= 0:
                    reason = "CE_VOLUME_ZERO"
                elif pe_v <= 0:
                    reason = "PE_VOLUME_ZERO"
                elif not (_tt_today(cev) and _tt_today(pev)):
                    reason = "TT_DATE_MISMATCH"

            if reason is not None:
                # Broker open not available THIS iteration — KEEP RETRYING next tick.
                # 09:15:03 is the SLA target, NOT a stop: this method runs every tick
                # loop iteration and re-attempts until the strike becomes broker-owned.
                # Throttle: log PENDING only when the reason changes per strike.
                _plog = getattr(self._r, "_broker_pending_logged", None)
                if _plog is None:
                    _plog = {}
                    self._r._broker_pending_logged = _plog
                if _plog.get(label) != reason:
                    _plog[label] = reason
                    logger.info(f"BROKER_OPTION_OPEN_PENDING | strike={label.value} | reason={reason}")

                # RARE recovery (Case 1): broker still unavailable AND a FINALIZED 09:15
                # candle now exists (≈09:18+, after minutes of retries). Recover from the
                # FINALIZED candle (never early REST), clearly labelled. Preferred over
                # leaving OPEN pending indefinitely; idempotent via the source guard.
                _fin = self._r._finalized_0915_candle(label, _today)
                if _fin is not None and _fin.get("open") is not None \
                        and strike.day_open_source != "FINALIZED_CANDLE_0915_RECOVERY":
                    _old_src = strike.day_open_source
                    _old_open = strike.day_open
                    await self._apply_confirmed_day_open(
                        label, strike,
                        day_open=round(float(_fin["open"]), 2),
                        ce_day_open=_fin.get("ce_open", strike.ce_day_open),
                        pe_day_open=_fin.get("pe_open", strike.pe_day_open),
                        source="FINALIZED_CANDLE_0915_RECOVERY", now=now,
                    )
                    logger.warning(
                        f"BROKER_OPTION_OPEN_RECOVERY_USED | strike={label.value} | brokerOpen=None | "
                        f"finalizedOpen={strike.day_open:.2f} | diff=None | oldSource={_old_src} | "
                        f"newSource=FINALIZED_CANDLE_0915_RECOVERY | reason=BROKER_OPEN_UNAVAILABLE | "
                        f"oldOpen={_old_open}"
                    )
                elif strike.day_open is None:
                    # No finalized candle yet — keep pending/unreliable, do NOT set a
                    # wrong REST/finalized normal-path value. Keep retrying broker.
                    strike.day_open_source = "OPEN_PENDING_BROKER_OPTION_OPEN"
                continue

            # Broker option open sets the DISPLAYED day_open value so the UI has a number from
            # 09:15:00 (no waiting for the 09:18 candle). But broker open_price has a history
            # of being stale/divergent (subscription-snapshot corruption), so it is NOT trusted
            # as confirmed on its own — it is CORROBORATED against the finalized 09:15 straddle
            # candle. confirmed=True only when the candle is available AND matches within
            # tolerance; otherwise the value is shown but openReliable stays false (honest)
            # until the finalized-candle reconciliation in _update_strike_data upgrades it.
            _bro_open = round(ce_o + pe_o, 2)
            strike.ce_day_open = ce_o
            strike.pe_day_open = pe_o
            strike.day_open = _bro_open
            strike.day_open_mismatch = False
            strike.day_open_timestamp = now.isoformat()
            # PRIMARY AUTHORITY (Session 20 — day_open determinism fix): the Fyers
            # exchange-published open_price is the single, deterministic, cross-environment-
            # identical session open. It is validated AT ACQUISITION by the per-leg guards
            # above (open_price>0, volume>0, tt==today), so it is trusted as CONFIRMED at
            # ~09:15:00 — no longer gated on the ~09:18 finalized candle. This is what makes
            # day_open available-at-09:15 AND deterministic (two subscribers receive the same
            # exchange open, unlike independently-received first ticks).
            # The finalized 09:15 candle remains the VALIDATOR/CORRECTOR: the
            # BROKER_OPTION_OPEN_0915 branch in _update_strike_data corroborates (no-op when
            # already confirmed) or, on >1.0 divergence, corrects to
            # FINALIZED_CANDLE_0915_CORRECTED_BROKER_OPEN.
            _BROKER_CORROBORATION_TOL = 1.00
            _fin_corr = self._r._finalized_0915_candle(label, _today)
            if _fin_corr is not None and _fin_corr.get("open") is not None:
                _fin_open_v = float(_fin_corr["open"])
                if abs(_bro_open - _fin_open_v) <= _BROKER_CORROBORATION_TOL:
                    # Finalized candle already present AND corroborates → confirmed.
                    # (Idempotent re-write of the display fields set above — the helper
                    # is the single owner of confirmed=True + persistence.)
                    await self._apply_confirmed_day_open(
                        label, strike,
                        day_open=_bro_open, ce_day_open=ce_o, pe_day_open=pe_o,
                        source="BROKER_OPTION_OPEN_0915", now=now,
                    )
                    _corr_note = f"CORROBORATED finalizedOpen={_fin_open_v:.2f} confirmed=True"
                else:
                    # Finalized candle already present AND diverges >tol → broker value is
                    # suspect. Keep it SHOWN but NOT confirmed; the finalized corrector in
                    # _update_strike_data reconciliation replaces it. (Safety: never confirm a
                    # broker open the independent finalized candle already contradicts.)
                    strike.day_open_source = "BROKER_OPTION_OPEN_0915_PROVISIONAL"
                    strike.day_open_confirmed = False
                    _corr_note = (
                        f"UNCORROBORATED finalizedOpen={_fin_open_v:.2f} "
                        f"diff>{_BROKER_CORROBORATION_TOL} confirmed=False"
                    )
            else:
                # NO finalized 09:15 candle yet — the normal ~09:15:00 case.
                # LIVE-13 follow-up (reverses Session-20 broker-primary): the broker
                # quote open_price is shown for observability ONLY and is NOT trusted as
                # confirmed during the acquisition window. The 09:15 1-min candle
                # (_acquire_candle_0915_open, which runs BEFORE this) is the single source
                # allowed to CONFIRM day_open while the window is open; it overwrites this
                # provisional value as soon as Fyers serves the bar. If the candle never
                # arrives, the EXISTING finalized-candle recovery confirms it unchanged:
                # Tier-2 live recovery (_process_bar) or _backfill_strikes reconciliation.
                strike.day_open_source = "BROKER_OPTION_OPEN_0915_PROVISIONAL"
                strike.day_open_confirmed = False
                _corr_note = (
                    "confirmed=False PROVISIONAL (display only — 09:15 1-min candle is the "
                    "confirming authority; broker open_price not promoted over a valid candle)"
                )
            logger.info(
                f"BROKER_OPTION_OPEN_ACQUIRED | strike={label.value} | k={strike.strike_price} | "
                f"ce={ce_sym} pe={pe_sym} | ceOpen={ce_o:.2f} peOpen={pe_o:.2f} "
                f"dayOpen={strike.day_open:.2f} | ceVol={ce_v} peVol={pe_v} | "
                f"ceTt={cev.get('tt')} peTt={pev.get('tt')} | ts={strike.day_open_timestamp} | {_corr_note}"
            )

    def _finalized_0915_candle(self, label, today_date) -> dict | None:
        """Read-only lookup of the FINALIZED 09:15 straddle candle for a label (today).

        Returns the candle dict (with 'open'/'ce_open'/'pe_open') from
        self._r._finalized_ohlc, or None if not yet present. Used only for the rare
        broker-open recovery/comparison paths — never mutates anything.
        """
        fin = getattr(self._r, "_finalized_ohlc", None)
        if not fin:
            return None
        _td = today_date.isoformat()
        for (_lk, _ik), _c in fin.items():
            if _lk == label and "09:15:00" in _ik and str(_ik)[:10] == _td:
                return _c
        return None

    async def _acquire_session_open_anchor(self, now: datetime) -> None:
        """
        Best-effort early capture of today's 09:15 session-open prices.

        Sets day_open / ce_day_open / pe_day_open only.
        Does NOT update indicators, the candle buffer, bar_index, or
        last_data_received_at. Does NOT trigger entries or exits.

        Called once per trading day from _run_loop immediately after the
        first _process_bar() that targets a pre-09:15 slot (CANDLE_MISS at
        09:12 on market-open day). Calling it AFTER _process_bar ensures the
        signal/entry loop in that same _process_bar invocation uses a
        consistent prior-session day_open rather than a mixed state.
        """
        from app.strategy.data_engine import fetch_strike_candles

        session_open = now.replace(hour=9, minute=15, second=0, microsecond=0)
        session_open_iso = session_open.isoformat()

        for label in STRIKE_ORDER:
            strike = self._r.strikes[label]
            strike_cfg = self._r._get_strike_config(label)
            if not strike_cfg or not strike_cfg.enabled:
                continue
            try:
                strike_data = await fetch_strike_candles(
                    self._r.config,
                    strike_cfg.price,
                    label,
                    session_open - timedelta(minutes=1),
                    session_open,
                    use_snapshots=False,
                )
                if not strike_data or not strike_data.straddle_candles:
                    logger.info(
                        f"SESSION_ANCHOR_UNAVAILABLE [{label.value}]: "
                        f"no candles returned for 09:15 window."
                    )
                    continue

                anchor_candle = next(
                    (c for c in reversed(strike_data.straddle_candles)
                     if c["date"] == session_open_iso),
                    None,
                )
                if not anchor_candle:
                    available = [c["date"] for c in strike_data.straddle_candles[-3:]]
                    logger.info(
                        f"SESSION_ANCHOR_UNAVAILABLE [{label.value}]: "
                        f"09:15 candle not in response (available: {available})"
                    )
                    continue

                _early_open = anchor_candle["open"]
                _early_ce   = anchor_candle.get("ce_open", _early_open)
                _early_pe   = anchor_candle.get("pe_open", _early_open)
                if strike.day_open_confirmed:
                    pass  # already confirmed by REST — early anchor cannot overwrite
                else:
                    _prov_open = strike.day_open
                    _prov_source = strike.day_open_source
                    if _prov_source == "LIVE_TICK_0915_PROVISIONAL" and _prov_open is not None:
                        _diff = abs(_early_open - _prov_open)
                        if _diff > 10.0:
                            _anchor_src, _anchor_mm = "REST_CANDLE_0915", True
                            logger.warning(
                                f"ANCHOR_MISMATCH [LIVE_TICK_VS_REST] [{label.value}]: "
                                f"tick_open={_prov_open:.2f} rest_open={_early_open:.2f} "
                                f"diff={_diff:.2f} tolerance=10.0 site=early — REST wins"
                            )
                        else:
                            _anchor_src, _anchor_mm = "REST_CONFIRMED_TICK_MATCH", False
                            logger.info(
                                f"ANCHOR_CONFIRMED [PROVISIONAL_TICK_VS_REST] [{label.value}]: "
                                f"tick={_prov_open:.2f} rest={_early_open:.2f} diff={_diff:.2f} "
                                f"site=early at {now.strftime('%H:%M:%S')} — REST canonical"
                            )
                    else:
                        _anchor_src, _anchor_mm = "REST_CANDLE_0915", False
                        logger.info(
                            f"ANCHOR_ACQUIRED [REST_CANDLE_0915] [{label.value}]: "
                            f"ce={_early_ce:.2f} pe={_early_pe:.2f} day_open={_early_open:.2f} "
                            f"captured at {now.strftime('%H:%M:%S')} (early)"
                        )
                    await self._apply_confirmed_day_open(
                        label, strike,
                        day_open=_early_open, ce_day_open=_early_ce, pe_day_open=_early_pe,
                        source=_anchor_src, now=now, mismatch=_anchor_mm,
                    )
            except Exception as e:
                logger.warning(f"SESSION_ANCHOR_FETCH_ERROR [{label.value}]: {e}")

