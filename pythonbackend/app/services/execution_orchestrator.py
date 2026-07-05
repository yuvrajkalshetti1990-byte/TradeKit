"""LIVE-13 — Execution Orchestrator (LIVE preparation + readiness STATUS authority).

SELECTED mode is the single execution ROUTING authority (see ``ExecutionService``):
routing follows the operator's selection ONLY and is never silently downgraded. This
module owns the *other* half — LIVE preparation and the readiness STATUS system — and
never re-routes execution.

Two distinct concepts:

  SELECTED mode   — the operator's desire (PAPER | LIVE). Persisted (one global
                    store ``data/execution_orchestrator.json``). The single execution
                    routing authority; the only operator execution control besides
                    Emergency Stop.
  EFFECTIVE mode  — a runtime-computed READINESS STATUS signal (``LIVE`` == "LIVE
                    execution is technically ready right now", else ``PAPER``). It is
                    ``LIVE`` only when SELECTED is LIVE *and* every prerequisite is
                    healthy *and* the market / day-open / first-tick gates are
                    satisfied. It is surfaced for status/observability only (the
                    read-only order poller gates on SELECTED mode, not this) — it is
                    NOT an execution routing input. ``ExecutionService`` routes on
                    SELECTED mode and lets the readiness gate REJECT (never re-route)
                    a not-ready LIVE order. NEVER persisted, NEVER trusted from disk —
                    recomputed each tick.

The orchestrator is the only caller of the retained enforcement services
(``live_capability``, ``live_execution_arm``, ``live_kill_switch``): when LIVE is
selected and technically ready it auto-arms them; otherwise it stands them down.
Those services remain the final hard backstop inside ``submit_live_order`` — the
orchestrator never bypasses them.

Emergency Stop is an ENTRY freeze, not a total lockdown: it blocks NEW LIVE entries
(enforced at the ``ExecutionService`` routing boundary) while leaving the LIVE broker
path armed so open positions can still be EXITED. It therefore does NOT engage the
kill switch or disarm capability/arm (either would also block exits). The kill switch
remains the separate total-lockdown control.

Fail-safe posture: default SELECTED=PAPER, default EFFECTIVE=PAPER, and the effective
readiness status can only ever become LIVE after a successful ``evaluate()``.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Orchestrator identity used when it drives the retained enforcement services.
_ORCHESTRATOR_OPERATOR = "AUTO_ORCHESTRATOR"

# ── Persisted selected-mode store (single authority) ────────────────────────────
_FIELDS = ("selectedMode", "selectedBy", "selectedAt", "emergencyStop",
           "emergencyStopBy", "emergencyStopAt", "reason")

# Execution routing has EXACTLY two states: PAPER (simulated) and LIVE (real, gated).
# Engine lifecycle (warmup/indicators/day-open/signals) is a SEPARATE concern and is
# not encoded here. Default PAPER (safe simulated routing).
_VALID_MODES = ("PAPER", "LIVE")

_DEFAULT: dict[str, Any] = {
    "selectedMode": "PAPER",
    "selectedBy": None,
    "selectedAt": None,
    "emergencyStop": False,
    "emergencyStopBy": None,
    "emergencyStopAt": None,
    "reason": None,
}

# ── Status values (effective-mode state machine) ────────────────────────────────
STATUS_PAPER = "PAPER"
STATUS_PREPARING = "PREPARING_LIVE"
STATUS_WAITING_MARKET = "WAITING_FOR_MARKET"
STATUS_WAITING_DAY_OPEN = "WAITING_FOR_DAY_OPEN"
STATUS_WAITING_FIRST_TICK = "WAITING_FOR_FIRST_TICK"
STATUS_LIVE_ACTIVE = "LIVE_ACTIVE"
STATUS_DEGRADED = "DEGRADED_PAPER"
STATUS_EMERGENCY = "EMERGENCY_STOPPED"
# Finding 2 (P0) — LIVE health degraded WHILE real broker positions are open. Effective
# mode is held at LIVE (never PAPER) so exits are not fake-closed; new entries blocked.
STATUS_DEGRADED_OPEN_POSITIONS = "LIVE_DEGRADED_OPEN_POSITIONS"

_lock = threading.RLock()


def _store_path() -> Path:
    from app.config import DATA_DIR  # type: ignore
    base = Path(DATA_DIR) if DATA_DIR else Path(__file__).resolve().parents[2] / "data"
    return base / "execution_orchestrator.json"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_state() -> dict[str, Any]:
    """Persisted selected-mode record over the default shape. Fail-safe: missing /
    unreadable / malformed → SELECTED=PAPER, emergencyStop=False."""
    data = dict(_DEFAULT)
    try:
        raw = json.loads(_store_path().read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for k in _FIELDS:
                if k in raw:
                    data[k] = raw[k]
    except FileNotFoundError:
        return data
    except Exception as exc:  # malformed → fail safe to PAPER
        logger.warning("EXEC_ORCH_LOAD_FAILED | error=%s — defaulting to PAPER", type(exc).__name__)
        return dict(_DEFAULT)
    # Coerce: routing is exactly PAPER | LIVE; anything else fails safe to PAPER.
    data["selectedMode"] = "LIVE" if str(data.get("selectedMode")).upper() == "LIVE" else "PAPER"
    data["emergencyStop"] = data.get("emergencyStop") is True
    return data


def _persist(record: dict[str, Any]) -> dict[str, Any]:
    payload = {k: record.get(k) for k in _FIELDS}
    p = _store_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp.replace(p)  # atomic
    return payload


# ── Runtime (computed) state — never persisted ──────────────────────────────────
class _Runtime:
    def __init__(self) -> None:
        self.effective_mode: str = "PAPER"   # fail-safe default
        self.status: str = STATUS_PAPER
        self.reason: str | None = None
        self.warnings: list[str] = []
        self.preparation: list[dict[str, Any]] = []
        self.prep_started_at: str | None = None
        self.last_eval_at: str | None = None
        self.last_index: str | None = None


_rt = _Runtime()


# ── Public accessors (THE single source of truth) ───────────────────────────────
def get_selected_mode() -> str:
    """Operator's desired mode: 'PAPER' | 'LIVE'. Persisted, global."""
    return load_state()["selectedMode"]


def get_effective_mode() -> str:
    """READINESS STATUS signal — NOT a routing input. Returns 'LIVE' when all
    prerequisites are met and market gates are satisfied, else 'PAPER'.
    ``get_selected_mode()`` is the sole routing authority (see ExecutionService._mode).
    Retained for status/observability and UI compatibility only."""
    with _lock:
        return _rt.effective_mode


def is_emergency_stopped() -> bool:
    return load_state()["emergencyStop"] is True


def get_state() -> dict[str, Any]:
    """Full state for the status API. Combines persisted selected + runtime effective."""
    st = load_state()
    with _lock:
        return {
            "selectedMode": st["selectedMode"],
            "effectiveMode": _rt.effective_mode,
            "status": _rt.status,
            "reason": _rt.reason,
            "warnings": list(_rt.warnings),
            "preparation": [dict(s) for s in _rt.preparation],
            "emergencyStop": st["emergencyStop"],
            "selectedBy": st["selectedBy"],
            "selectedAt": st["selectedAt"],
            "prepStartedAt": _rt.prep_started_at,
            "lastEvalAt": _rt.last_eval_at,
        }


def _set_runtime(*, effective: str, status: str, reason: str | None,
                 warnings: list[str] | None = None,
                 preparation: list[dict[str, Any]] | None = None) -> None:
    with _lock:
        prev = _rt.effective_mode
        _rt.effective_mode = "LIVE" if str(effective).upper() == "LIVE" else "PAPER"
        _rt.status = status
        _rt.reason = reason
        if warnings is not None:
            _rt.warnings = list(warnings)
        if preparation is not None:
            _rt.preparation = list(preparation)
        _rt.last_eval_at = _now_iso()
    if prev != _rt.effective_mode:
        logger.warning("EXEC_EFFECTIVE_MODE_CHANGED | %s -> %s | status=%s | reason=%s",
                       prev, _rt.effective_mode, status, reason)


# ── Driving the retained enforcement services (orchestrator is the only caller) ──
def _arm_live(reason: str) -> None:
    """Auto-enable capability + arm + disengage kill switch. Idempotent; never raises."""
    from app.services.live_capability import set_capability, is_capability_enabled
    from app.services.live_execution_arm import set_arm_state, is_execution_armed
    from app.adapters.live_kill_switch import disengage_kill_switch, is_engaged
    try:
        if not is_capability_enabled():
            set_capability(enabled=True, reason=reason, updated_by=_ORCHESTRATOR_OPERATOR)
    except Exception as exc:  # noqa: BLE001
        logger.warning("EXEC_ARM_CAPABILITY_FAILED | %s", type(exc).__name__)
    try:
        if not is_execution_armed():
            set_arm_state(armed=True, reason=reason, updated_by=_ORCHESTRATOR_OPERATOR)
    except Exception as exc:  # noqa: BLE001
        logger.warning("EXEC_ARM_STATE_FAILED | %s", type(exc).__name__)
    try:
        if is_engaged():
            disengage_kill_switch(operator=_ORCHESTRATOR_OPERATOR, reason=reason)
    except Exception as exc:  # noqa: BLE001
        logger.warning("EXEC_KILLSWITCH_DISENGAGE_FAILED | %s", type(exc).__name__)


def _stand_down_live(reason: str, *, engage_kill_switch: bool = True) -> None:
    """Disarm capability + arm and (optionally) engage the kill switch. The default
    safe posture whenever effective mode is not LIVE. Idempotent; never raises."""
    from app.services.live_capability import set_capability, is_capability_enabled
    from app.services.live_execution_arm import set_arm_state, is_execution_armed
    from app.adapters.live_kill_switch import engage_kill_switch as _engage, is_engaged
    try:
        if is_capability_enabled():
            set_capability(enabled=False, reason=reason, updated_by=_ORCHESTRATOR_OPERATOR)
    except Exception as exc:  # noqa: BLE001
        logger.warning("EXEC_DISARM_CAPABILITY_FAILED | %s", type(exc).__name__)
    try:
        if is_execution_armed():
            set_arm_state(armed=False, reason=reason, updated_by=_ORCHESTRATOR_OPERATOR)
    except Exception as exc:  # noqa: BLE001
        logger.warning("EXEC_DISARM_STATE_FAILED | %s", type(exc).__name__)
    if engage_kill_switch:
        try:
            if not is_engaged():  # guard: avoid re-engaging (log spam) when already safe
                _engage(reason=f"STAND_DOWN:{reason}")
        except Exception as exc:  # noqa: BLE001
            logger.warning("EXEC_KILLSWITCH_ENGAGE_FAILED | %s", type(exc).__name__)


# ── LIVE→PAPER routing invariant ─────────────────────────────────────────────────
# A switch to PAPER routing is FORBIDDEN while any unresolved LIVE broker exposure
# exists (open position, pending/in-flight order, or reconciliation-required item):
# routing a subsequent exit to the PAPER adapter would fake-close a real broker
# position. The switch is REJECTED with an explicit reason — never queued, never
# silently accepted. ``live_preparation.unresolved_live_exposure`` is the single
# authority; ``request_selected_mode`` is the guarded entry every mode-change path uses.
class ModeSwitchRejected(Exception):
    """Raised when a mode-change request violates the LIVE→PAPER routing invariant."""
    def __init__(self, message: str, *, reasons: list[str], evidence: dict[str, Any]):
        super().__init__(message)
        self.code = "LIVE_EXPOSURE_OPEN"
        self.reasons = reasons
        self.evidence = evidence


_EXPOSURE_REASON_TEXT = {
    "OPEN_LIVE_POSITIONS": "open LIVE broker position(s)",
    "PENDING_LIVE_ORDERS": "pending/in-flight LIVE order(s)",
    "RECONCILIATION_REQUIRED": "LIVE order(s) requiring reconciliation",
    "LIVE_ORDER_STATE_UNKNOWN": "LIVE order state could not be verified",
}


def _exposure_message(reasons: list[str]) -> str:
    parts = [_EXPOSURE_REASON_TEXT.get(r, r) for r in reasons] or ["unresolved LIVE exposure"]
    return ("Cannot switch to PAPER while unresolved LIVE exposure exists: "
            + "; ".join(parts)
            + ". Close all LIVE positions and resolve any pending orders / reconciliation, "
              "then switch to PAPER.")


def _current_index() -> str:
    with _lock:
        idx = _rt.last_index
    return idx or _default_index()


# ── Operator controls ───────────────────────────────────────────────────────────
def set_selected_mode(mode: str, *, reason: str | None = None,
                      updated_by: str = "OPERATOR") -> dict[str, Any]:
    """Persist the operator's selected mode (PAPER | LIVE). Low-level persist used by
    the guarded ``request_selected_mode`` entry. Returns the persisted record. Does NOT
    itself route or place orders — the next ``evaluate()`` recomputes readiness status.
    When switching to PAPER, LIVE is immediately stood down.

    Hard sync safety-net: persisting PAPER while the runtime tracks open LIVE positions
    is FORBIDDEN (fake-close risk) and raises ``ModeSwitchRejected`` — so no caller can
    bypass the invariant even on the sync path. The full DB-backed guard (pending
    orders + reconciliation) lives in ``request_selected_mode``."""
    m = "LIVE" if str(mode).upper() == "LIVE" else "PAPER"
    if m == "PAPER":
        try:
            from app.services.live_preparation import has_active_positions
            _pos = has_active_positions(_current_index())
        except Exception:
            _pos = True  # fail-closed
        if _pos:
            reasons = ["OPEN_LIVE_POSITIONS"]
            logger.warning("EXEC_MODE_SWITCH_REJECTED | LIVE->PAPER | reasons=%s", reasons)
            raise ModeSwitchRejected(_exposure_message(reasons),
                                     reasons=reasons, evidence={"openPositions": True})
    record = load_state()
    record["selectedMode"] = m
    record["selectedBy"] = str(updated_by) or "OPERATOR"
    record["selectedAt"] = _now_iso()
    record["reason"] = (str(reason).strip() if reason else None)
    _persist(record)
    logger.warning("EXEC_SELECTED_MODE_SET | mode=%s | by=%s | reason=%s",
                   m, record["selectedBy"], record["reason"])
    if m == "PAPER":
        # Immediate safe stand-down; routing flips to PAPER at once (no waiting for tick).
        _stand_down_live("operator selected PAPER")
        _set_runtime(effective="PAPER", status=STATUS_PAPER, reason=None,
                     warnings=[], preparation=[])
        with _lock:
            _rt.prep_started_at = None
    else:
        with _lock:
            _rt.prep_started_at = _now_iso()
            _rt.status = STATUS_PREPARING
            _rt.reason = "Preparing LIVE…"
    return record


async def request_selected_mode(mode: str, *, index: str | None = None,
                                reason: str | None = None,
                                updated_by: str = "OPERATOR") -> dict[str, Any]:
    """The single GUARDED mode-change entry point. EVERY mode-change path (UI, API,
    shim, automation) MUST call this — it enforces the LIVE→PAPER routing invariant
    across all of them.

    A LIVE→PAPER request is REJECTED (raises ``ModeSwitchRejected``) when any unresolved
    LIVE broker exposure exists — the request is neither queued nor persisted. Switching
    to LIVE, or PAPER→PAPER, is always permitted. On success delegates to the
    ``set_selected_mode`` persist and returns the record."""
    m = "LIVE" if str(mode).upper() == "LIVE" else "PAPER"
    idx = index or _current_index()
    if m == "PAPER" and get_selected_mode() == "LIVE":
        from app.services.live_preparation import unresolved_live_exposure
        exposure = await unresolved_live_exposure(idx)
        if exposure["blocked"]:
            reasons = exposure["reasons"]
            logger.warning("EXEC_MODE_SWITCH_REJECTED | LIVE->PAPER | index=%s | reasons=%s | evidence=%s",
                           idx, reasons, exposure["evidence"])
            raise ModeSwitchRejected(_exposure_message(reasons),
                                     reasons=reasons, evidence=exposure["evidence"])
    return set_selected_mode(m, reason=reason, updated_by=updated_by)


def set_emergency_stop(engaged: bool, *, reason: str | None = None,
                       updated_by: str = "OPERATOR") -> dict[str, Any]:
    """The single retained manual override. Emergency Stop is an ENTRY freeze: engaging
    blocks NEW LIVE entries (enforced at the ExecutionService routing boundary) while
    leaving LIVE exits transmittable so open positions can be flattened. It therefore
    does NOT engage the kill switch or disarm capability/arm — either would also block
    exits. SELECTED mode is unchanged. Clearing allows the orchestrator to resume the
    normal readiness evaluation on the next tick."""
    record = load_state()
    record["emergencyStop"] = bool(engaged)
    record["emergencyStopBy"] = str(updated_by) or "OPERATOR"
    record["emergencyStopAt"] = _now_iso()
    if reason:
        record["reason"] = str(reason).strip()
    _persist(record)
    logger.warning("EXEC_EMERGENCY_STOP | engaged=%s | by=%s", bool(engaged), record["emergencyStopBy"])
    if engaged:
        # Entry freeze only — DO NOT stand down the LIVE broker path (that would trap
        # exits). Effective status shows EMERGENCY (readiness indicator, not routing).
        _set_runtime(effective="PAPER", status=STATUS_EMERGENCY,
                     reason="Emergency stop engaged — new LIVE entries frozen; exits allowed.",
                     warnings=[], preparation=[])
    return record


# ── The periodic evaluation (effective-mode state machine) ──────────────────────
async def evaluate(index: str | None = None) -> dict[str, Any]:
    """One orchestration tick. Computes effective mode, drives the enforcement
    services, derives status/reason/warnings. Safe to call repeatedly; never raises."""
    try:
        return await _evaluate_inner(index)
    except Exception as exc:  # never let a tick fail unsafely — fall back to PAPER
        logger.exception("EXEC_ORCH_EVALUATE_ERROR | %s", type(exc).__name__)
        _stand_down_live(f"evaluate error: {type(exc).__name__}")
        _set_runtime(effective="PAPER", status=STATUS_DEGRADED,
                     reason="Switched to PAPER because LIVE execution is currently unavailable.")
        return get_state()


def _default_index() -> str:
    try:
        from app.services import automation_settings as au
        return str(au.load_settings().get("defaultIndex", "NIFTY"))
    except Exception:
        return "NIFTY"


async def _evaluate_inner(index: str | None) -> dict[str, Any]:
    st = load_state()
    selected = st["selectedMode"]
    idx = index or st.get("_index") or _default_index()
    with _lock:
        _rt.last_index = idx

    from app.services import live_preparation as prep
    # ENGINE LIFECYCLE (warmup) is a SEPARATE concern from execution routing and is
    # owned by auto_schedule (AutoStartEngine) — the engine warms regardless of
    # PAPER/LIVE. The orchestrator only decides routing and surfaces a warmup-health
    # warning so a late/absent warmup (which delays Day Open + indicators) is never silent.
    _ww = prep.warmup_warning(idx)

    # PAPER selected → route simulated PAPER (engine warms independently of routing).
    if selected != "LIVE":
        # Restart / inconsistent-state invariant heal: PAPER routing is FORBIDDEN while
        # unresolved LIVE broker exposure exists (open position / pending order /
        # reconciliation) — routing an exit to the PAPER adapter would fake-close a real
        # position. If detected (e.g. after a restart into a hand-edited PAPER state),
        # force SELECTED → LIVE so exits route to the broker until the position is closed
        # or reconciled. Loud + audited; never silent.
        exposure = await prep.unresolved_live_exposure(idx)
        if exposure["blocked"]:
            logger.critical(
                "EXEC_MODE_INVARIANT_HEAL | selected=PAPER but unresolved LIVE exposure "
                "→ forcing SELECTED=LIVE | index=%s | reasons=%s | evidence=%s",
                idx, exposure["reasons"], exposure["evidence"])
            set_selected_mode("LIVE", reason="auto-heal: unresolved LIVE exposure while PAPER",
                               updated_by="AUTO_ORCHESTRATOR_INVARIANT")
            selected = "LIVE"  # fall through to the LIVE preparation path below
        else:
            _stand_down_live("selected PAPER")
            _set_runtime(effective="PAPER", status=STATUS_PAPER, reason=None,
                         warnings=([_ww] if _ww else []), preparation=[])
            return get_state()

    # 2. Emergency stop → ENTRY freeze. Do NOT stand down the LIVE broker path: exits
    #    must remain transmittable so open positions can be flattened. The entry freeze
    #    is enforced at the ExecutionService routing boundary (is_emergency_stopped()).
    #    Effective status shows EMERGENCY (readiness indicator, not routing).
    if st["emergencyStop"]:
        _set_runtime(effective="PAPER", status=STATUS_EMERGENCY,
                     reason="Emergency stop engaged — new LIVE entries frozen; exits allowed.",
                     warnings=[], preparation=[])
        return get_state()

    # 3. LIVE selected, no emergency → prepare, recover, and decide.
    from app.services import live_preparation as prep

    # 3a. Auto-start the engine if it is not running (warmup is intentional pre-market).
    await prep.ensure_engine_running(idx)

    # 3b. Assess + auto-recover recoverable prerequisites.
    report = await prep.assess(idx)
    await prep.auto_recover(idx, report)
    # Re-assess once after recovery so a just-fixed prerequisite is reflected this tick.
    if report.get("recovered_any"):
        report = await prep.assess(idx)

    steps = report["steps"]

    # 3c. Drive the enforcement services from technical readiness (everything except
    #     capability/arm/kill-switch, which the orchestrator owns).
    if report["technical_ready"]:
        _arm_live("orchestrator auto-prep: technical prerequisites healthy")
    else:
        # Not technically ready → keep LIVE stood down, but DO NOT engage the kill
        # switch aggressively mid-session if we are only waiting on market/day-open;
        # engage it when a real prerequisite failed.
        _stand_down_live("technical prerequisites not ready",
                         engage_kill_switch=report["has_blocking_failure"])

    # 3d. Final readiness verdict (capability/arm/kill-switch now reflect 3c).
    from app.services.live_readiness import evaluate_live_readiness
    verdict = await evaluate_live_readiness(
        market_data_fresh=report["market_data_fresh"],
        day_open_ok=report["day_open_ok"],
        static_ipv4_ok=report["static_ipv4_ok"],
    )
    live_allowed = bool(verdict.get("strategyRunnerLiveAllowed"))

    # 3e. Derive status + reason + effective mode.
    effective, status, reason = _derive(report, verdict, live_allowed)

    # 3e′. FINDING 2 (P0) — open-position orphan guard. NEVER demote LIVE→PAPER while
    # there are open positions from the LIVE session: routing a subsequent exit to the
    # PAPER adapter would fake-close the strategy trade (booking LTP P&L) while the REAL
    # broker position stays open and unmanaged — unbounded loss. Instead hold effective
    # LIVE so exits route to the broker (blocked by readiness until the session is
    # restored — never faked), keep new entries blocked, and raise a CRITICAL alert.
    if effective == "PAPER" and prep.has_active_positions(idx):
        effective = "LIVE"
        status = STATUS_DEGRADED_OPEN_POSITIONS
        reason = ("CRITICAL: broker health degraded with open LIVE position(s). New "
                  "entries are blocked; exits will execute only when the broker session "
                  "is restored. Manual intervention may be required.")
        logger.critical("EXEC_LIVE_DEGRADED_OPEN_POSITIONS | %s", reason)

    # 3f. Timeout overlay (warning ~09:12, critical ~09:15) — never silent.
    warnings = _timeout_overlay(report, effective, status, reason)
    # Warmup-health: if the engine is not warmed by the deadline, Day Open + indicators
    # are delayed — surface it (observability only; never starts the engine).
    _ww = prep.warmup_warning(idx)
    if _ww and _ww not in warnings:
        warnings.insert(0, _ww)

    _set_runtime(effective=effective, status=status, reason=reason,
                 warnings=warnings, preparation=steps)
    return get_state()


def _derive(report: dict[str, Any], verdict: dict[str, Any],
            live_allowed: bool) -> tuple[str, str, str | None]:
    """Map the preparation report + readiness verdict to (effective, status, reason).
    Market-open / day-open / first-tick are EXPECTED preparation states, never
    failures."""
    # A non-market prerequisite is not yet satisfied. If every failed prerequisite is
    # auto-recoverable we are still PREPARING; otherwise we DEGRADE transparently.
    if report["has_blocking_failure"]:
        if report.get("recoverable_pending"):
            return "PAPER", STATUS_PREPARING, report["operator_reason"]
        return "PAPER", STATUS_DEGRADED, report["operator_reason"]

    # Pre-market / day-open / first-tick gating (not failures).
    if not report["market_open"]:
        return "PAPER", STATUS_WAITING_MARKET, "Waiting for market open."
    if not report["day_open_ok"]:
        return "PAPER", STATUS_WAITING_DAY_OPEN, "Waiting for Day Open."
    if not report["first_tick_ok"]:
        return "PAPER", STATUS_WAITING_FIRST_TICK, "Waiting for first market tick."

    # Market is open, day-open captured, first tick seen. Final readiness decides.
    if live_allowed:
        return "LIVE", STATUS_LIVE_ACTIVE, None

    # Readiness still NO-GO for some recoverable reason → degrade transparently.
    reason = report.get("operator_reason") or \
        "Switched to PAPER because LIVE execution is currently unavailable."
    return "PAPER", STATUS_DEGRADED, reason


# Grace (minutes AFTER market open) before slow LIVE preparation becomes a warning.
# Some preparation (first tick, Day Open) can ONLY complete after the market opens, so
# a warning anchored to a fixed clock deadline (~09:15 == open) would fire every day
# during normal pre-market / at-open. Anchor to elapsed-since-open instead, and NEVER
# warn before the market is open — pre-market "waiting for market open" is a normal
# phase, not a failure.
_MARKET_OPEN_MIN = 9 * 60 + 15          # 09:15 IST (all indices open at 09:15)
_PREP_WARN_AFTER_OPEN_MIN = 3
_PREP_CRIT_AFTER_OPEN_MIN = 5


def _timeout_overlay(report: dict[str, Any], effective: str, status: str,
                     reason: str | None) -> list[str]:
    """Post-open-only preparation warnings. Returns [] while effective mode is LIVE and
    (critically) BEFORE the market opens — normal pre-market waiting is never surfaced
    as a warning. After open, a warning appears only once preparation exceeds a
    reasonable grace, anchored to minutes-since-open, not a fixed clock deadline."""
    warnings: list[str] = []
    if effective == "LIVE" or not report.get("market_open"):
        return warnings
    mins_since_open = max(0, int(report["now_min_ist"]) - _MARKET_OPEN_MIN)
    pending = (reason or "completing LIVE preparation").rstrip(".")
    if mins_since_open >= _PREP_CRIT_AFTER_OPEN_MIN:
        warnings.append(f"Market has been open for {mins_since_open} min — LIVE preparation is "
                        f"taking longer than expected. Still {pending.lower()}.")
    elif mins_since_open >= _PREP_WARN_AFTER_OPEN_MIN:
        warnings.append(f"Market has been open for {mins_since_open} min — still {pending.lower()}.")
    return warnings


# ── Periodic driver loop (piggyback alternative if not hooked into auto_schedule) ─
_task: asyncio.Task | None = None
_running = False
_TICK_SECONDS = 20


async def _loop() -> None:
    logger.info("EXEC_ORCH_LOOP_STARTED")
    while _running:
        try:
            await evaluate()
        except Exception as exc:  # never let the loop die
            logger.warning("EXEC_ORCH_LOOP_TICK_ERROR | %s: %s", type(exc).__name__, exc)
        await asyncio.sleep(_TICK_SECONDS)
    logger.info("EXEC_ORCH_LOOP_STOPPED")


def start_orchestrator_loop() -> None:
    """Optional dedicated loop. If auto_schedule already calls ``evaluate()`` each
    tick, this is not needed; kept for environments where the scheduler is disabled."""
    global _task, _running
    if _running:
        return
    _running = True
    _task = asyncio.create_task(_loop())


async def stop_orchestrator_loop() -> None:
    global _task, _running
    _running = False
    if _task is not None:
        _task.cancel()
        try:
            await _task
        except (asyncio.CancelledError, Exception):
            pass
        _task = None


def reset_for_tests() -> None:
    """Restore default runtime state (test helper). Does not touch the disk store."""
    global _rt
    with _lock:
        _rt = _Runtime()
