"""LIVE-13 — Automatic LIVE preparation, assessment, and recovery.

The orchestrator (``execution_orchestrator``) calls into this module each tick to:
  * ``ensure_engine_running(index)`` — auto-start the engine if it is not running,
  * ``assess(index)``               — build a health report (technical prerequisites
                                       + market/day-open/first-tick gates), and
  * ``auto_recover(index, report)`` — repair recoverable prerequisites automatically
                                       (instrument-master download, WS warm).

It reuses the EXISTING machinery only — it never re-implements readiness checks. All
strategy / signal / entry / exit / strike / risk / reconciliation logic is untouched;
this module only observes runtime health and triggers recoverable repairs.

Every internal blocker is translated into an operator-friendly message here (no
internal gate names ever leak to the operator).
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

_IST = ZoneInfo("Asia/Kolkata")

# Default timeout deadlines (overridable via automation_settings).
_DEFAULT_WARN_IST = "09:12"
_DEFAULT_CRIT_IST = "09:15"

def _hhmm_to_min(s: str) -> int:
    try:
        h, m = str(s).split(":")
        return int(h) * 60 + int(m)
    except Exception:
        return 9 * 60 + 15


def _index_enum(index: str):
    from app.strategy.types import IndexType
    return IndexType(index)


def _get_runner(index: str):
    try:
        from app.runtime.registry import get_runner
        return get_runner(_index_enum(index))
    except Exception:
        return None


def _engine_running(runner: Any) -> bool:
    return bool(getattr(getattr(runner, "state", None), "engine_running", False))


def has_active_positions(index: str) -> bool:
    """True if the runner currently tracks any active trade. In a LIVE-selected session
    these correspond to real open broker positions, so the orchestrator must NEVER
    silently route their exits to PAPER (Finding 2 — open-position orphan guard)."""
    runner = _get_runner(index)
    if runner is None:
        return False
    try:
        return bool(getattr(runner.state, "active_trades", []))
    except Exception:
        return False


async def unresolved_live_exposure(index: str) -> dict[str, Any]:
    """Single authority for the LIVE→PAPER routing invariant: does ANY unresolved LIVE
    broker exposure exist that must block a switch to PAPER routing?

    Checks three independent signals (fail-CLOSED — an unknown/unreadable signal counts
    as blocking, never as "flat"):
      1. OPEN_LIVE_POSITIONS      — runtime active trades (real open broker positions).
      2. PENDING_LIVE_ORDERS      — non-terminal ``live_orders`` in the CURRENT IST session.
      3. RECONCILIATION_REQUIRED  — any current-session ``live_orders`` row escalated to
                                    RECONCILIATION_REQUIRED (it is an OPEN state, so it
                                    is surfaced here and reported distinctly).

    LIVE-20 SESSION SCOPE: only orders created in the current IST trading session are
    live exposure. Prior-session rows are history — they are archived to
    reconciliation_status='ARCHIVED_PRIOR_DAY' by startup and must not trigger the
    PAPER→LIVE auto-heal.  Using the all-time get_open_live_orders() previously caused
    stale rows from prior dev/test sessions to force selectedMode=LIVE on every
    orchestrator tick, overriding an explicit PAPER selection. The session-scoped query
    uses the same LIVE-20 infrastructure as reconcile_live_state() so there is a single
    source of session truth — this class of drift cannot reappear.

    Returns ``{"blocked": bool, "reasons": [...], "evidence": {...}}``. ``reasons`` are
    stable codes; the caller maps them to an operator-facing message. This is the ONLY
    place the invariant is computed — every enforcement point calls THIS."""
    reasons: list[str] = []
    evidence: dict[str, Any] = {}

    # 1. Runtime open positions.
    try:
        pos = has_active_positions(index)
    except Exception:
        pos = True  # fail-closed
    evidence["openPositions"] = pos
    if pos:
        reasons.append("OPEN_LIVE_POSITIONS")

    # 2 + 3. Non-terminal live_orders — CURRENT SESSION ONLY (LIVE-20).
    #
    #  Before (bug): get_open_live_orders() — ALL-TIME non-terminal rows. Prior-session
    #    rows from dev/test runs triggered EXEC_MODE_INVARIANT_HEAL every 20 s, forcing
    #    selectedMode PAPER → LIVE even when operator explicitly selected PAPER.
    #
    #  After (fix): get_current_session_live_orders() → filter non-terminal. Reuses the
    #    LIVE-20 session-scoped helper also used by reconcile_live_state(), giving a
    #    SINGLE session-truth source. Prior-day rows are already archived on startup by
    #    archive_prior_day_open_orders() (main.py lifespan) but even if that step is
    #    skipped, the date filter here prevents them from blocking the invariant.
    #
    # Unknown / unreadable → fail-closed (block, never assume flat).
    try:
        from db.live_models import (
            get_current_session_live_orders,
            _OPEN_LIVE_ORDER_STATES,
        )
        all_today = await get_current_session_live_orders()
        open_orders = [o for o in all_today if o.get("status") in _OPEN_LIVE_ORDER_STATES]
    except Exception:
        evidence["openOrders"] = None
        reasons.append("LIVE_ORDER_STATE_UNKNOWN")
        return {"blocked": True, "reasons": reasons, "evidence": evidence}

    recon = [o for o in open_orders if o.get("status") == "RECONCILIATION_REQUIRED"]
    pending = [o for o in open_orders if o.get("status") != "RECONCILIATION_REQUIRED"]
    evidence["openOrders"] = len(pending)
    evidence["reconRequired"] = len(recon)
    if pending:
        reasons.append("PENDING_LIVE_ORDERS")
    if recon:
        reasons.append("RECONCILIATION_REQUIRED")

    return {"blocked": bool(reasons), "reasons": reasons, "evidence": evidence}


# ── Engine auto-start ───────────────────────────────────────────────────────────
async def ensure_engine_running(index: str) -> bool:
    """Start the engine if it is not already running. Returns True if a start was
    triggered. Warmup pre-market is intentional (no market-hours gate). Never raises."""
    runner = _get_runner(index)
    if runner is not None and _engine_running(runner):
        return False
    try:
        from app.strategy.config import StrategyConfig
        from app.runtime.registry import start_runner
        config = StrategyConfig.load_from_disk(_index_enum(index))
        logger.warning("EXEC_ORCH_AUTOSTART_ENGINE | index=%s | reason=LIVE selected, engine not running", index)
        await start_runner(config)
        return True
    except Exception as exc:  # noqa: BLE001 — auto-start failure must not crash the tick
        logger.warning("EXEC_ORCH_AUTOSTART_FAILED | index=%s | %s", index, type(exc).__name__)
        return False


# ── Warmup health (observability only — never starts the engine) ────────────────
# By this IST time on a trading day the engine should already be warmed (auto-start
# default 09:01) so the 09:15 day-open is captured EARLY (within the tick-loop window
# 09:15:03–09:16:59). If it is not running by then, the day-open finalizes late
# (~09:18 via the 3-min candle) and IND/T.MODE/T.TYPE stay blank until then. This only
# OBSERVES and reports — it never force-starts the engine, because a running PAPER
# engine auto-places paper trades; warmup auto-start is owned by auto_schedule and is
# (correctly) gated on the operator's auto-start setting.
_WARMUP_EXPECTED_BY_IST = "09:12"
_MARKET_CLOSE_MIN = 15 * 60 + 30  # 15:30 IST


def warmup_warning(index: str, now: datetime | None = None) -> str | None:
    """Operator-visible warning when, on a trading day between the warmup deadline and
    market close, the engine is NOT running (Day Open + indicators will be delayed).
    Read-only; never raises; never starts the engine."""
    try:
        now = now or datetime.now(_IST)
        try:
            from app.models.market_session import is_market_day as _is_market_day
            if not _is_market_day(index, now):
                return None
        except Exception:
            if now.weekday() >= 5:  # fail-safe: weekday only
                return None
        now_min = now.hour * 60 + now.minute
        if now_min < _hhmm_to_min(_WARMUP_EXPECTED_BY_IST) or now_min > _MARKET_CLOSE_MIN:
            return None
        runner = _get_runner(index)
        if runner is not None and _engine_running(runner):
            return None
        return ("Engine is not warmed — Day Open and indicators (IND/T.MODE/T.TYPE) will "
                "be delayed. Enable auto-start (autoStartEngineEnabled, pre-09:15) or "
                "start the engine now.")
    except Exception:
        return None


# ── Individual technical checks (reuse existing sources) ────────────────────────
def _check_session() -> tuple[bool, bool, str]:
    """(ok, recoverable, message). Zerodha execution session readiness.

    LIVE-17 — readiness is the SINGLE Broker Capability Authority's verdict (login
    AND the protected orderbook/tradebook/positions endpoints), NOT the profile-only
    `connected` flag. Production proved /user/profile can be 200 while the trading
    endpoints return 403; a login-only session must never read as ready here. Same
    authority /auth/status, LIVE readiness, and runtime reconciliation consume."""
    try:
        from app.services.broker_registry import get_strategy_execution_session_status
        from app.services.broker_capability_authority import evaluate_broker_capabilities
        ss = get_strategy_execution_session_status()
    except Exception:
        return False, False, "Broker login required."
    try:
        caps = evaluate_broker_capabilities("ZERODHA")
    except Exception:
        caps = {"liveReady": False, "loginOk": False, "tradingOk": False}
    if caps.get("liveReady"):
        return True, False, "Broker session connected (trading capabilities authorized)."
    # Login exists but the protected trading endpoints are unauthorized (e.g. 403) —
    # recoverable via re-auth; must never be reported as connected.
    if caps.get("loginOk") and not caps.get("tradingOk"):
        return False, True, ("Broker login OK but trading APIs unauthorized "
                             "(orderbook/positions returned 403). Re-authenticate broker.")
    token_status = str(ss.get("tokenStatus") or "").upper()
    if token_status == "EXPIRED":
        return False, True, "Broker session expired. Automatic retry in progress."
    return False, False, "Broker login required."


def _check_instrument_master() -> tuple[bool, bool, str]:
    try:
        from app.adapters.zerodha_resolver import master_freshness
        fr = master_freshness()
    except Exception:
        return False, True, "Refreshing instrument master…"
    if fr.get("masterPresent") and not fr.get("stale"):
        return True, False, "Instrument master ready."
    # missing or stale → recoverable via download
    return False, True, "Refreshing instrument master…"


def _check_risk_config() -> tuple[bool, bool, str]:
    try:
        from app.services.live_risk_config import get_risk_config
        rc = get_risk_config()
    except Exception:
        return False, False, "Risk configuration missing."
    if bool(rc.get("riskLimitsConfigured")):
        return True, False, "Risk configuration valid."
    return False, False, "Risk configuration missing."


async def _check_static_ip() -> tuple[bool | None, bool, str]:
    """(ok|None, recoverable, message). LIVE-15 — consumes the SINGLE managed M2 proof
    via ``m2_proof.ensure_fresh()``, which owns freshness/TTL/refresh/locking/persistence.
    No independent egress check or cache lives here."""
    from app.services import m2_proof
    proof = await m2_proof.ensure_fresh()
    if proof is None:
        return None, False, "Static IP is not allowlisted."
    ok = bool(proof.get("staticIpv4Ok"))
    return (True, False, "Static IP allowlisted.") if ok else (False, False, "Static IP is not allowlisted.")


async def _check_reconciliation() -> tuple[bool, bool, str]:
    try:
        from app.services.live_lifecycle_runtime import scan_in_flight_live_orders
        s = await scan_in_flight_live_orders()
    except Exception:
        return False, True, "Reconciling open positions…"
    dirty = (s.get("active_count", 0) or 0) + (s.get("unknown_count", 0) or 0) + (s.get("recon_count", 0) or 0)
    if dirty == 0:
        return True, False, "Reconciliation clean."
    return False, True, "Reconciling open positions…"


def _check_adapter_health() -> tuple[bool, bool, str]:
    try:
        from app.adapters.zerodha_live_adapter import is_live_execution_available
        if is_live_execution_available():
            return True, False, "Execution service available."
    except Exception:
        pass
    return False, True, "Execution service unavailable. Retrying."


# ── Market / day-open / first-tick gates (runner-derived; not failures) ─────────
def _enabled_strikes(runner: Any) -> list[Any]:
    out = []
    try:
        for _label, strike in runner.strikes.items():
            if float(getattr(strike, "strike_price", 0) or 0) > 0:
                out.append(strike)
    except Exception:
        pass
    return out


def _market_open() -> bool:
    try:
        from app.models.market_model import is_market_open
        return bool(is_market_open())
    except Exception:
        return False


def _market_data_fresh(runner: Any) -> bool:
    try:
        status = runner.tick_feed_status()
        return bool(status.get("usable"))
    except Exception:
        return False


def _day_open_ok(runner: Any) -> bool:
    """All enabled strikes have a CONFIRMED day-open (provisional tick anchor is not
    enough to trade LIVE)."""
    strikes = _enabled_strikes(runner)
    if not strikes:
        return False
    for s in strikes:
        if getattr(s, "day_open", None) is None or not bool(getattr(s, "day_open_confirmed", False)):
            return False
    return True


def _first_tick_ok(runner: Any) -> bool:
    """Fresh LTP on both legs of every enabled strike."""
    strikes = _enabled_strikes(runner)
    if not strikes:
        return False
    for s in strikes:
        if float(getattr(s, "ce_close", 0) or 0) <= 0 or float(getattr(s, "pe_close", 0) or 0) <= 0:
            return False
    return True


# ── Assessment ──────────────────────────────────────────────────────────────────
async def assess(index: str) -> dict[str, Any]:
    """Build the health report consumed by the orchestrator. Never raises."""
    runner = _get_runner(index)

    steps: list[dict[str, Any]] = []

    def _add(name: str, ok: bool | None, recoverable: bool, message: str) -> None:
        steps.append({"step": name, "ok": bool(ok) if ok is not None else None,
                      "recoverable": recoverable, "message": message})

    # Technical prerequisites (order matters — first failure becomes operator_reason).
    s_ok, s_rec, s_msg = _check_session();              _add("brokerSession", s_ok, s_rec, s_msg)
    im_ok, im_rec, im_msg = _check_instrument_master();  _add("instrumentMaster", im_ok, im_rec, im_msg)
    rk_ok, rk_rec, rk_msg = _check_risk_config();        _add("riskConfig", rk_ok, rk_rec, rk_msg)
    ip_ok, ip_rec, ip_msg = await _check_static_ip();    _add("staticIp", ip_ok, ip_rec, ip_msg)
    rc_ok, rc_rec, rc_msg = await _check_reconciliation();_add("reconciliation", rc_ok, rc_rec, rc_msg)
    ah_ok, ah_rec, ah_msg = _check_adapter_health();     _add("executionService", ah_ok, ah_rec, ah_msg)

    technical_steps = steps[:]  # snapshot of technical-only steps
    technical_ready = all(st["ok"] is True for st in technical_steps)
    failed = [st for st in technical_steps if st["ok"] is not True]
    has_blocking_failure = len(failed) > 0
    all_failures_recoverable = bool(failed) and all(st["recoverable"] for st in failed)
    operator_reason = failed[0]["message"] if failed else None

    # Market / day-open / first-tick (expected preparation states, not failures).
    market_open = _market_open()
    market_data_fresh = _market_data_fresh(runner) if runner is not None else False
    day_open_ok = _day_open_ok(runner) if runner is not None else False
    first_tick_ok = (_first_tick_ok(runner) and market_data_fresh) if runner is not None else False
    _add("marketOpen", market_open, True, "Waiting for market open." if not market_open else "Market open.")
    _add("dayOpen", day_open_ok, True, "Waiting for Day Open." if not day_open_ok else "Day Open captured.")
    _add("firstTick", first_tick_ok, True,
         "Waiting for first market tick." if not first_tick_ok else "First tick received.")

    now = datetime.now(_IST)
    now_min = now.hour * 60 + now.minute
    try:
        from app.services import automation_settings as au
        settings = au.load_settings()
    except Exception:
        settings = {}
    warn_hhmm = str(settings.get("livePrepWarnTimeIst") or _DEFAULT_WARN_IST)
    crit_hhmm = str(settings.get("livePrepCriticalTimeIst") or _DEFAULT_CRIT_IST)

    return {
        "steps": steps,
        "technical_ready": technical_ready,
        "has_blocking_failure": has_blocking_failure,
        "recoverable_pending": has_blocking_failure and all_failures_recoverable,
        "operator_reason": operator_reason,
        "market_open": market_open,
        "market_data_fresh": market_data_fresh,
        "day_open_ok": day_open_ok,
        "first_tick_ok": first_tick_ok,
        "static_ipv4_ok": ip_ok,           # bool | None — forwarded to readiness
        "now_min_ist": now_min,
        "prep_warn_min": _hhmm_to_min(warn_hhmm),
        "prep_crit_min": _hhmm_to_min(crit_hhmm),
        "prep_warn_hhmm": warn_hhmm,
        "prep_crit_hhmm": crit_hhmm,
        # Recovery hints (consumed by auto_recover).
        "_instrument_recoverable": (im_ok is not True),
        "_ws_recoverable": (runner is not None and not market_data_fresh and market_open),
        "recovered_any": False,
    }


# ── Auto-recovery ────────────────────────────────────────────────────────────────
async def auto_recover(index: str, report: dict[str, Any]) -> dict[str, Any]:
    """Repair recoverable prerequisites automatically. Mutates report['recovered_any'].
    Never raises."""
    recovered = False

    # Instrument master missing/stale → download (only when stale/missing).
    if report.get("_instrument_recoverable"):
        try:
            from app.adapters.zerodha_instruments_download import download_instruments
            res = await download_instruments()
            if res.get("downloaded"):
                logger.warning("EXEC_ORCH_INSTRUMENT_REFRESHED | rows=%s", res.get("rowCount"))
                recovered = True
        except Exception as exc:  # noqa: BLE001
            logger.warning("EXEC_ORCH_INSTRUMENT_REFRESH_FAILED | %s", type(exc).__name__)

    # Market feed not fresh while market open → warm/reconnect WS.
    if report.get("_ws_recoverable"):
        runner = _get_runner(index)
        try:
            if runner is not None and not bool(getattr(runner, "_market_data_armed", False)):
                if getattr(getattr(runner, "state", None), "is_ready_for_market", False):
                    runner._start_ws()
                    recovered = True
        except Exception as exc:  # noqa: BLE001
            logger.warning("EXEC_ORCH_WS_WARM_FAILED | %s", type(exc).__name__)

    report["recovered_any"] = recovered
    return report
