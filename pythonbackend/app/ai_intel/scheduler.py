"""AI job scheduler (PR-6 / M1): the post-close job (Stage E -> Phase 0).

Mirrors the app.services.auto_schedule.py PATTERN — 20 s tick, IST wall-
clock, idempotent per trading date, restart-safe reconstruction (design
§7.1, §9) — a SIBLING module, never a modification of auto_schedule.py
itself (design §11-F: extending it "entangles advisory code with the module
that starts the trading engine — the worst possible coupling"). Started
from the SAME main.py lifespan hook, deliberately AFTER the existing
scheduler + live poller — the AI can never delay or interfere with trading
startup.

PR-6 added the 15:45 post-close job (Stage E -> Phase 0 pack build) + the
conditional 17:30 refinement retry. PR-9 adds the pre-open slice: a 09:05
NSE-cookie pre-warm, the 09:08:15 Phase 1 fire (design's hard watchdog is
INTERNAL to phases.run_phase1 itself — this scheduler only needs to fire it
on time, not separately enforce 09:11:00), and the conditional 09:15:30
late_open_mode re-arm (design §9: "Phase 1 late_open_mode re-arm if pre-open
price was unavailable"). All for whichever indices are configured in
ai_settings (design §8.1-B "Indices" — NOT automation_settings' defaultIndex,
a different, trading-engine concern). Phase 2, event triggers, and 15-min
timeline re-scores are later PRs (12, 13) — this scheduler grows following
the SAME shape.

Missed-window policy (design §9): "Phase 1 fires only if now <= 09:14 (else
skipped, logged SKIPPED_LATE)" — this is a restart-recovery safeguard: if the
process was down through the whole 09:08:15-09:14 window, firing Phase 1
late (say at 09:20) with a stale pre-open snapshot would be actively
misleading, not merely tardy.

Restart-safe reconstruction differs from auto_schedule's: that module
reconstructs from LIVE RUNNER STATE (a strike-master row / engine_running).
This one reconstructs from `ai_run_log` (design §9/§7.1) — the AI's own
append-only job-run record — since there is no live "did Phase 0 run"
signal to read.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

_IST = ZoneInfo("Asia/Kolkata")
_TICK_SECONDS = 20  # same cadence as auto_schedule.py

POST_CLOSE_TIME_IST = "15:45"
POST_CLOSE_REFINEMENT_TIME_IST = "17:30"

JOB_POST_CLOSE = "POST_CLOSE"
JOB_POST_CLOSE_REFINEMENT = "POST_CLOSE_REFINEMENT"

# Phase 0 rebuild statuses that warrant the 17:30 refinement retry.
_REFINEMENT_TRIGGER_STATUSES = frozenset({"PARTIAL", "MISSING", "ERROR", "SKIPPED_NO_INPUTS"})

# PR-9 — Phase 1 (pre-open). Second-level precision matters here (CLAUDE.md's
# own documented incident: a minute-only comparison for a :15-second target
# fires up to a minute early/late) — these three use _hhmmss_to_seconds, NOT
# the minute-only _hhmm_to_min above.
PHASE1_COOKIE_PREWARM_TIME_IST = "09:05:00"
PHASE1_FIRE_TIME_IST = "09:10:00"  # moved from 09:08:15 so the pre-open Phase 1
# fires AFTER the ~09:08 Strike Selection Master write and anchors the prediction
# to today's S3 (phases.reanchor_pack_to_master_atm). Hard watchdog is 09:13:00
# (phases.PHASE1_DEADLINE_HHMM); still before the 09:14 pre-open late-cutoff.
PHASE1_LATE_OPEN_REARM_TIME_IST = "09:15:30"
PHASE1_LATE_CUTOFF_TIME_IST = "09:14:00"  # design §9 missed-window policy

JOB_PRE_OPEN = "PRE_OPEN"
JOB_PRE_OPEN_REARM = "PRE_OPEN_REARM"

# PR-12 (M4) — Phase 2 (early-session) + event-driven re-runs, design §4.3/§7.2.
PHASE2_OI_BASELINE_TIME_IST = "09:15:00"     # design: "09:15 ΔOI baseline snapshot"
PHASE2_BASELINE_OFFSET_SECONDS = 15           # the ":15" in "09:18:15"/"09:21:15"
PHASE2_EVENT_ARM_UNTIL_TIME_IST = "11:00:00"  # design: "armed ... until 11:00"
# NSE's option-chain endpoint has no server-side cache (chain_features.py's own
# docstring documents this data-source finding) — checking event triggers on
# every 20s scheduler tick would hit NSE ~180x/hour just for polling. This
# throttle is a documented engineering necessity, not a design-doc number.
PHASE2_EVENT_CHECK_INTERVAL_SECONDS = 120

JOB_PHASE2 = "PHASE2"


class _Phase0InputsUnavailable(Exception):
    """Raised (never propagated past _run_phase0) when today has no Strike
    Selection Master row yet — a legitimate degraded case, not a bug."""


class _AiSchedulerState:
    def __init__(self) -> None:
        self.date: str | None = None
        self.fired: set[str] = set()  # event keys fired today, e.g. "post_close:NIFTY"
        self.last_post_close_run: str | None = None
        self.last_post_close_result: dict[str, str] = {}   # index -> status
        self.last_refinement_run: str | None = None
        self.last_phase1_run: str | None = None
        self.last_phase1_result: dict[str, str] = {}       # index -> status
        self.phase1_late_open: dict[str, bool] = {}        # index -> needs 09:15:30 re-arm
        self.last_phase1_rearm_run: str | None = None
        # PR-12 — Phase 2 state.
        self.last_phase2_run: str | None = None
        self.last_phase2_result: dict[str, str] = {}       # index -> status
        self.phase2_oi_baseline: dict[str, float] = {}      # index -> 09:15 ATM-window |OI|
        self.phase2_event_fires_today: dict[str, int] = {}  # index -> count (excl. baseline)
        self.phase2_last_event_trigger_at: dict[str, datetime] = {}
        self.phase2_last_event_check_at: dict[str, datetime] = {}
        self.phase2_prev_evidence: dict[str, dict[str, Any]] = {}  # index -> {price, vwap, priceRegime}
        # PR-13 — 15-min deterministic re-scores (design §4.6).
        self.last_rescore_at: dict[str, datetime] = {}

    def roll_date(self, today: str) -> None:
        if self.date != today:
            self.date = today
            self.fired = set()
            self.phase1_late_open = {}
            self.phase2_oi_baseline = {}
            self.phase2_event_fires_today = {}
            self.phase2_last_event_trigger_at = {}
            self.phase2_last_event_check_at = {}
            self.phase2_prev_evidence = {}
            self.last_rescore_at = {}


_state = _AiSchedulerState()
_task: asyncio.Task | None = None
_running = False


# ── helpers ───────────────────────────────────────────────────────────────────

def _now() -> datetime:
    return datetime.now(_IST)


def _hhmm_to_min(s: str) -> int:
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def _hhmmss_to_seconds(s: str) -> int:
    h, m, sec = s.split(":")
    return int(h) * 3600 + int(m) * 60 + int(sec)


def _now_seconds(now: datetime) -> int:
    return now.hour * 3600 + now.minute * 60 + now.second


def _is_market_day(index: str, now: datetime) -> bool:
    from app.models.market_session import is_market_day
    return is_market_day(index, now)


def _next_trading_date(index: str, now: datetime) -> str:
    """Calendar next trading day — reuses the EXISTING is_market_day check
    (no new calendar rules invented). The Phase 0 pack built tonight is
    tagged with this date, matching the Phase 1 prediction it will feed
    tomorrow morning (design §4.1: a pack's trading_date is the date it
    prepares FOR, not the date it was built)."""
    candidate = now + timedelta(days=1)
    for _ in range(10):  # generous bound — any realistic holiday run
        if _is_market_day(index, candidate):
            return candidate.strftime("%Y-%m-%d")
        candidate += timedelta(days=1)
    return candidate.strftime("%Y-%m-%d")  # fail-open: return something rather than hang


def _previous_trading_date(index: str, trading_date: str) -> str:
    """Calendar previous trading day strictly BEFORE `trading_date`, using the
    SAME is_market_day check `_next_trading_date` uses (no second calendar
    rule invented).

    Mirror-image of `_next_trading_date`, and the inverse operation the lazy
    pack rebuild needs: given a target date a pack is missing FOR, find the
    source date whose close would have produced it (design §4.1 — Friday's
    15:45 close prepares Monday). Takes/returns date strings because every
    caller is working in pack `trading_date` terms, not wall-clock datetimes.
    """
    candidate = datetime.strptime(trading_date, "%Y-%m-%d").replace(tzinfo=_IST) - timedelta(days=1)
    for _ in range(10):
        if _is_market_day(index, candidate):
            return candidate.strftime("%Y-%m-%d")
        candidate -= timedelta(days=1)
    return candidate.strftime("%Y-%m-%d")  # fail-open, same contract as _next_trading_date


async def _reconstruct_fired(index: str, today: str) -> None:
    """Restart-safe: if ai_run_log already has a row for today's job, it
    already ran — don't re-fire (AC: 'restart mid-day' must not double-fire).

    Phase 1's late_open_mode re-arm decision is NOT reconstructible from
    ai_run_log alone (it has no late_open_mode column) — it's read from the
    actual run_seq=1 prediction row instead (ai_predictions.late_open_mode),
    which survives a restart even though in-memory `_state.phase1_late_open`
    does not."""
    try:
        from db.ai_models import get_run_log, get_predictions_for_date
        rows = await get_run_log(today, index)
        jobs_seen = {r["job"] for r in rows}
        if JOB_POST_CLOSE in jobs_seen:
            _state.fired.add(f"post_close:{index}")
        if JOB_POST_CLOSE_REFINEMENT in jobs_seen:
            _state.fired.add(f"post_close_refinement:{index}")
        if JOB_PRE_OPEN in jobs_seen:
            _state.fired.add(f"phase1:{index}")
        if JOB_PRE_OPEN_REARM in jobs_seen:
            _state.fired.add(f"phase1_rearm:{index}")
        if JOB_PHASE2 in jobs_seen:
            _state.fired.add(f"phase2:{index}")

        predictions = await get_predictions_for_date(today, index)
        phase1_first = next(
            (p for p in predictions if p["phase"] == 1 and p["run_seq"] == 1), None,
        )
        phase1_rearm_exists = any(
            p["phase"] == 1 and p["run_seq"] == 2 for p in predictions
        )
        if phase1_first is not None and not phase1_rearm_exists:
            _state.phase1_late_open[index] = bool(phase1_first.get("late_open_mode"))

        # PR-12: reconstruct today's EVENT-fire count from the persisted
        # predictions themselves (trigger_type is the durable record — the
        # in-memory debounce timestamp is NOT reconstructed, so a restart can
        # allow one fire sooner than 10 min post-restart; this is an
        # advisory-feature tolerance, not a safety gate) so a restart cannot
        # silently exceed the daily event-rerun cap.
        event_fires = sum(
            1 for p in predictions
            if p["phase"] == 2 and str(p.get("trigger_type", "")).startswith("EVENT_")
        )
        if event_fires:
            _state.phase2_event_fires_today[index] = event_fires
    except Exception:
        pass  # best-effort reconstruction; never block the tick


# ── Phase 0 input gathering (from the EXISTING Strike Selection Master) ─────

async def _derive_today_gains(
    index: str, atm_strike: float, expiry_yy: int, expiry_mm: int, expiry_dd: int,
    today_str: str,
) -> tuple[float, float, float, float]:
    """Today's straddle close/open (combined_ltp/combined_open) + CE/PE %
    gain, all from the STORED `candles` table — the runner already wrote CE,
    PE, and straddle rows separately during the live session (data_engine.py's
    own save_candle_snapshot calls), so nothing needs fetching here. Degrades
    to zeros (a neutral/FLAT read) for whichever piece is unavailable, logged,
    never raised."""
    from app.strategy.data_engine import build_fyers_symbol
    from db.ai_models import get_stored_candles_for_symbol_date

    straddle_sym = f"STRADDLE:{index}:{int(atm_strike)}"
    straddle_bars = await get_stored_candles_for_symbol_date(straddle_sym, today_str)
    if straddle_bars:
        combined_open, combined_ltp = straddle_bars[0]["open"], straddle_bars[-1]["close"]
    else:
        logger.warning("AI_PHASE0_NO_STORED_STRADDLE | symbol=%s | date=%s", straddle_sym, today_str)
        combined_open, combined_ltp = 0.0, 0.0

    ce_sym = build_fyers_symbol(index, atm_strike, "CE", expiry_yy, expiry_mm, expiry_dd)
    pe_sym = build_fyers_symbol(index, atm_strike, "PE", expiry_yy, expiry_mm, expiry_dd)
    ce_bars = await get_stored_candles_for_symbol_date(ce_sym, today_str)
    pe_bars = await get_stored_candles_for_symbol_date(pe_sym, today_str)

    ce_gain = 0.0
    if ce_bars and ce_bars[0]["open"]:
        ce_gain = (ce_bars[-1]["close"] - ce_bars[0]["open"]) / ce_bars[0]["open"] * 100
    else:
        logger.warning("AI_PHASE0_NO_STORED_CE | symbol=%s | date=%s", ce_sym, today_str)

    pe_gain = 0.0
    if pe_bars and pe_bars[0]["open"]:
        pe_gain = (pe_bars[-1]["close"] - pe_bars[0]["open"]) / pe_bars[0]["open"] * 100
    else:
        logger.warning("AI_PHASE0_NO_STORED_PE | symbol=%s | date=%s", pe_sym, today_str)

    return combined_ltp, combined_open, ce_gain, pe_gain


async def _gather_phase0_inputs(index: str, today_str: str, next_date: str) -> dict[str, Any]:
    """Derive Phase 0's scalar inputs from the EXISTING Strike Selection
    Master (already-allowlisted, read-only) — 'ATM is always S3' (CLAUDE.md
    Architecture Law #6). Raises _Phase0InputsUnavailable (caught by the
    caller, never crashes the job) if today has no selection yet."""
    from app.services import strike_selection_master as sm

    current = await sm.get_current(index, today_str)
    if not current or not current.get("strikes"):
        raise _Phase0InputsUnavailable("no_strike_selection_master_row_for_today")

    by_label = {s.get("label"): s for s in current["strikes"] if s.get("label")}
    atm = by_label.get("S3")
    if not atm or not atm.get("strike"):
        raise _Phase0InputsUnavailable("no_s3_atm_strike")

    selected_strikes = [float(s["strike"]) for s in current["strikes"] if s.get("strike")]
    spot_price = float(current.get("quote_value") or atm["strike"])

    expiry_raw = current.get("expiry")
    if not expiry_raw:
        raise _Phase0InputsUnavailable("no_expiry_on_selection")
    expiry_date = date.fromisoformat(str(expiry_raw)[:10])
    expiry_yy, expiry_mm, expiry_dd = expiry_date.year % 100, expiry_date.month, expiry_date.day

    today_date = date.fromisoformat(today_str)
    days_to_expiry = max((expiry_date - today_date).days, 0)
    is_expiry_day = days_to_expiry == 0

    combined_ltp, combined_open, ce_gain, pe_gain = await _derive_today_gains(
        index, float(atm["strike"]), expiry_yy, expiry_mm, expiry_dd, today_str,
    )

    return {
        "index_name": index, "trading_date": next_date,
        "spot_price": spot_price, "atm_strike": float(atm["strike"]),
        "days_to_expiry": days_to_expiry, "is_expiry_day": is_expiry_day,
        "expiry_yy": expiry_yy, "expiry_mm": expiry_mm, "expiry_dd": expiry_dd,
        "selected_strikes": selected_strikes,
        "combined_ltp": combined_ltp, "combined_open": combined_open,
        "ce_gain": ce_gain, "pe_gain": pe_gain,
    }


async def _run_phase0(index: str, now: datetime, revision: int) -> tuple[str, str | None]:
    """Gather real inputs + build/persist the Context Pack for the NEXT
    trading date. Returns (status, error) — never raises."""
    from app.ai_intel import context_builder as cb

    next_date = _next_trading_date(index, now)
    today_str = now.strftime("%Y-%m-%d")
    try:
        inputs = await _gather_phase0_inputs(index, today_str, next_date)
    except _Phase0InputsUnavailable as exc:
        logger.warning("AI_PHASE0_INPUTS_UNAVAILABLE | index=%s | reason=%s", index, exc)
        return "SKIPPED_NO_INPUTS", str(exc)

    try:
        pack_row = await cb.fetch_and_build_context_pack(revision=revision, **inputs)
        return pack_row["status"], None
    except Exception as exc:
        logger.warning("AI_PHASE0_BUILD_FAILED | index=%s | date=%s | error=%s", index, next_date, exc)
        return "ERROR", str(exc)


# ── the two jobs ──────────────────────────────────────────────────────────────

async def _fire_post_close(index: str, now: datetime, today: str) -> None:
    """15:45: Stage E (score today's predictions) THEN Phase 0 (build
    tomorrow's context pack) — Stage E first so the pack embeds today's
    just-computed self-performance (design §4.1 point 6)."""
    from app.ai_intel import evaluator, safety
    from db.ai_models import write_run_log

    if not safety.is_master_enabled():
        logger.info("AI_POST_CLOSE_SKIPPED_KILL_SWITCH | index=%s | date=%s", index, today)
        return

    t0 = time.monotonic()
    logger.info("AI_POST_CLOSE_TRIGGERED | index=%s | date=%s", index, today)

    stage_e_error = None
    try:
        stage_e_result = await evaluator.evaluate_predictions_for_date(index, today)
        logger.info("AI_STAGE_E_COMPLETE | index=%s | date=%s | result=%s", index, today, stage_e_result)
    except Exception as exc:
        stage_e_error = str(exc)
        logger.warning("AI_STAGE_E_FAILED | index=%s | date=%s | error=%s", index, today, exc)

    phase0_status, phase0_error = await _run_phase0(index, now, revision=1)

    _state.last_post_close_run = now.isoformat()
    _state.last_post_close_result[index] = phase0_status
    await write_run_log({
        "run_date": today, "job": JOB_POST_CLOSE, "index_name": index,
        "status": phase0_status, "error": phase0_error or stage_e_error,
        "duration_ms": int((time.monotonic() - t0) * 1000),
    })


async def _fire_post_close_refinement(index: str, now: datetime, today: str) -> None:
    """17:30: retry Phase 0 ONLY if the 15:45 build was PARTIAL/MISSING/
    ERROR/SKIPPED (design §4.1: 'A retry/refinement pass at 17:30 re-fetches
    the chain if the 15:45 fetch failed or returned a stale cache')."""
    from app.ai_intel import safety
    from db.ai_models import write_run_log

    last_result = _state.last_post_close_result.get(index)
    if last_result not in _REFINEMENT_TRIGGER_STATUSES:
        logger.info(
            "AI_POST_CLOSE_REFINEMENT_SKIPPED_NOT_NEEDED | index=%s | last_result=%s",
            index, last_result,
        )
        return
    if not safety.is_master_enabled():
        logger.info("AI_POST_CLOSE_REFINEMENT_SKIPPED_KILL_SWITCH | index=%s", index)
        return

    t0 = time.monotonic()
    logger.info("AI_POST_CLOSE_REFINEMENT_TRIGGERED | index=%s | date=%s", index, today)
    phase0_status, phase0_error = await _run_phase0(index, now, revision=2)
    _state.last_refinement_run = now.isoformat()
    await write_run_log({
        "run_date": today, "job": JOB_POST_CLOSE_REFINEMENT, "index_name": index,
        "status": phase0_status, "error": phase0_error,
        "duration_ms": int((time.monotonic() - t0) * 1000),
    })


# ── Phase 1 (PR-9) ────────────────────────────────────────────────────────────

async def _fire_cookie_prewarm(index: str) -> None:
    """09:05 — warm the NSE cookie cache so the 09:08:15 pre-open fetch
    doesn't pay a cold-cache latency penalty (design §9). Not written to
    ai_run_log — this is a lightweight prep step with no meaningful pass/
    fail outcome to score, not a job."""
    logger.info("AI_PREOPEN_COOKIE_PREWARM_TRIGGERED | index=%s", index)
    try:
        from app.models.market_model import get_nse_cookies
        await get_nse_cookies()
    except Exception as exc:
        logger.warning("AI_PREOPEN_COOKIE_PREWARM_FAILED | error=%s", exc)


async def _fire_phase1(index: str, now: datetime, today: str) -> None:
    """09:08:15 — the initial Phase 1 fire. The 09:11:00 hard watchdog is
    enforced INSIDE phases.run_phase1 itself (it needs the absolute deadline
    to bound its own LLM call, not just a scheduler-side check) — this
    function only needs to fire on time and record the result."""
    from app.ai_intel import phases

    result = await phases.run_phase1(index, today, run_seq=1, trigger_type="SCHEDULED")
    _state.last_phase1_run = now.isoformat()
    _state.last_phase1_result[index] = result["status"]
    if result["status"] == "READY" and result.get("late_open_mode"):
        _state.phase1_late_open[index] = True
        logger.info("AI_PHASE1_LATE_OPEN_ARMED | index=%s | date=%s", index, today)


async def _fire_phase1_rearm(index: str, now: datetime, today: str) -> None:
    """09:15:30 — conditional re-arm ONLY if the 09:08:15 run reported
    late_open_mode (design §9: 'Phase 1 late_open_mode re-arm if pre-open
    price was unavailable'). By 09:15:30 the market has been open for 15
    seconds, so preopen_source's SAME Fyers-quote fallback now reads a real
    live tick instead of a pre-market snapshot — no separate tick-acquisition
    path needed, run_phase1 is called again unchanged, just later and with
    run_seq=2."""
    from app.ai_intel import phases

    result = await phases.run_phase1(
        index, today, run_seq=2, trigger_type="LATE_OPEN_REARM",
        job_name=JOB_PRE_OPEN_REARM,
    )
    _state.last_phase1_rearm_run = now.isoformat()
    logger.info(
        "AI_PHASE1_REARM_COMPLETE | index=%s | date=%s | status=%s",
        index, today, result["status"],
    )


# ── Phase 2 (PR-12) ──────────────────────────────────────────────────────────

async def _fire_phase2_oi_baseline(index: str, now: datetime, today: str) -> None:
    """09:15:00 — capture the ATM-window |OI| snapshot event_triggers.py's
    OI_SHOCK detector compares against all morning. Not written to
    ai_run_log — a lightweight capture step with no pass/fail outcome to
    score, matching the cookie-prewarm precedent above."""
    from app.ai_intel import phases

    logger.info("AI_PHASE2_OI_BASELINE_TRIGGERED | index=%s | date=%s", index, today)
    evidence = await phases.gather_phase2_evidence(index, today)
    if evidence is not None and evidence.get("atm_window_abs_oi") is not None:
        _state.phase2_oi_baseline[index] = evidence["atm_window_abs_oi"]
        logger.info(
            "AI_PHASE2_OI_BASELINE_CAPTURED | index=%s | date=%s | abs_oi=%s",
            index, today, evidence["atm_window_abs_oi"],
        )
    else:
        logger.warning("AI_PHASE2_OI_BASELINE_UNAVAILABLE | index=%s | date=%s", index, today)


async def _fire_phase2_baseline(index: str, now: datetime, today: str) -> None:
    """09:18:15/09:21:15 (settings-configurable) — the scheduled Phase 2
    baseline run, always run_seq=1 for the day."""
    from app.ai_intel import phases

    result = await phases.run_phase2(index, today, run_seq=1, trigger_type="SCHEDULED")
    _state.last_phase2_run = now.isoformat()
    _state.last_phase2_result[index] = result["status"]


async def _check_phase2_event(index: str, now: datetime, today: str) -> None:
    """Throttled (PHASE2_EVENT_CHECK_INTERVAL_SECONDS) event-trigger check,
    armed from the baseline fire until 11:00 (caller enforces the window).
    Design: 'logged even when the debounce suppresses a re-run' — a firing
    trigger condition is always logged, whether or not can_fire() allows the
    actual re-run through."""
    from app.ai_intel import phases, event_triggers as et
    from db.ai_models import get_latest_prediction

    last_check = _state.phase2_last_event_check_at.get(index)
    if last_check is not None and (now - last_check).total_seconds() < PHASE2_EVENT_CHECK_INTERVAL_SECONDS:
        return
    _state.phase2_last_event_check_at[index] = now

    standing = await get_latest_prediction(index, 2, today)
    if standing is None:
        return  # baseline degraded (e.g. SKIPPED_*) — nothing to defend yet
    direction = standing.get("direction")

    evidence = await phases.gather_phase2_evidence(index, today)
    if evidence is None:
        return

    prev = _state.phase2_prev_evidence.get(index) or {}
    evaluation = et.evaluate_triggers(
        direction=direction,
        prev_price=prev.get("price"), prev_vwap=prev.get("vwap"),
        curr_price=evidence.get("current_price"), curr_vwap=evidence.get("live_vwap"),
        open_price=evidence.get("open_price"),
        prior_price_regime=prev.get("priceRegime"), current_price_regime=evidence.get("price_regime"),
        baseline_atm_window_abs_oi=_state.phase2_oi_baseline.get(index),
        current_atm_window_abs_oi=evidence.get("atm_window_abs_oi"),
    )
    _state.phase2_prev_evidence[index] = {
        "price": evidence.get("current_price"), "vwap": evidence.get("live_vwap"),
        "priceRegime": evidence.get("price_regime"),
    }

    if not evaluation.fired:
        return

    from app.ai_intel import timeline

    from app.services import ai_settings as ais
    max_per_day = ais.load_settings().get("phase2MaxRerunsPerDay", 3)
    fires_today = _state.phase2_event_fires_today.get(index, 0)
    last_trigger_at = _state.phase2_last_event_trigger_at.get(index)

    if not et.can_fire(now, last_trigger_at, fires_today, max_per_day):
        logger.info(
            "AI_PHASE2_EVENT_DEBOUNCED | index=%s | date=%s | trigger=%s | fires_today=%d",
            index, today, evaluation.trigger_type, fires_today,
        )
        await timeline.record_event_trigger(
            today, index, evaluation.trigger_type, evaluation.reason,
            rerun_fired=False, prediction_id=standing.get("id"),
        )
        return

    from app.ai_intel.phases import _next_phase2_run_seq
    next_seq = await _next_phase2_run_seq(index, today)
    logger.info(
        "AI_PHASE2_EVENT_FIRED | index=%s | date=%s | trigger=%s | reason=%s | run_seq=%d",
        index, today, evaluation.trigger_type, evaluation.reason, next_seq,
    )
    result = await phases.run_phase2(
        index, today, run_seq=next_seq, trigger_type=evaluation.trigger_type,
    )
    await timeline.record_event_trigger(
        today, index, evaluation.trigger_type, evaluation.reason,
        rerun_fired=True, prediction_id=result.get("prediction_id"),
    )
    _state.phase2_last_event_trigger_at[index] = now
    _state.phase2_event_fires_today[index] = fires_today + 1
    _state.last_phase2_run = now.isoformat()
    _state.last_phase2_result[index] = result["status"]


# ── 15-min deterministic re-scores (PR-13, design §4.6) ─────────────────────

async def _fire_periodic_rescore(index: str, now: datetime, today: str) -> None:
    """09:18-15:15, every ~15 min: zero-LLM-cost timeline telemetry only —
    see timeline.run_periodic_rescore's own docstring for why this never
    writes a new `ai_predictions` row."""
    from app.ai_intel import timeline

    result = await timeline.run_periodic_rescore(index, today)
    _state.last_rescore_at[index] = now
    logger.info(
        "AI_RESCORE_15M | index=%s | date=%s | result=%s", index, today, result.get("status"),
    )


# ── tick ──────────────────────────────────────────────────────────────────────

async def run_tick(now: datetime | None = None) -> dict[str, Any]:
    """One scheduler evaluation. Safe to call repeatedly. Kill switch check
    happens FIRST, before any per-index work, so it suppresses everything
    within one tick (design §12 safety invariant)."""
    now = now or _now()
    today = now.strftime("%Y-%m-%d")
    _state.roll_date(today)

    from app.ai_intel import safety, timeline
    if not safety.is_master_enabled():
        return {"actions": {}, "reason": "ai_master_disabled", "date": today}

    from app.services import ai_settings as ais
    settings = ais.load_settings()
    indices = settings.get("indices") or ["NIFTY"]
    phase2_enabled = settings.get("phase2Enabled", True)
    phase2_event_reruns_enabled = settings.get("phase2EventRerunsEnabled", True)
    timeline_rescores_enabled = settings.get("timelineRescoresEnabled", True)
    phase2_baseline_fire_sec = (
        _hhmm_to_min(settings.get("phase2BaselineTime", "09:18")) * 60
        + PHASE2_BASELINE_OFFSET_SECONDS
    )

    now_min = now.hour * 60 + now.minute
    now_sec = _now_seconds(now)
    all_actions: dict[str, list[str]] = {}

    for index in indices:
        if not _is_market_day(index, now):
            all_actions[index] = []
            continue

        await _reconstruct_fired(index, today)
        actions: list[str] = []

        post_close_key = f"post_close:{index}"
        if post_close_key not in _state.fired and now_min >= _hhmm_to_min(POST_CLOSE_TIME_IST):
            _state.fired.add(post_close_key)
            actions.append("post_close")
            await _fire_post_close(index, now, today)

        refinement_key = f"post_close_refinement:{index}"
        if (post_close_key in _state.fired
                and refinement_key not in _state.fired
                and now_min >= _hhmm_to_min(POST_CLOSE_REFINEMENT_TIME_IST)):
            _state.fired.add(refinement_key)
            actions.append("post_close_refinement")
            await _fire_post_close_refinement(index, now, today)

        # PR-9 — Phase 1 (pre-open). Second-level precision throughout.
        prewarm_key = f"cookie_prewarm:{index}"
        if prewarm_key not in _state.fired and now_sec >= _hhmmss_to_seconds(PHASE1_COOKIE_PREWARM_TIME_IST):
            _state.fired.add(prewarm_key)
            actions.append("cookie_prewarm")
            await _fire_cookie_prewarm(index)

        phase1_key = f"phase1:{index}"
        if phase1_key not in _state.fired and now_sec >= _hhmmss_to_seconds(PHASE1_FIRE_TIME_IST):
            _state.fired.add(phase1_key)
            if now_sec > _hhmmss_to_seconds(PHASE1_LATE_CUTOFF_TIME_IST):
                # Missed-window policy (design §9): a stale pre-open snapshot
                # this late would be actively misleading, not merely tardy.
                actions.append("phase1_skipped_late")
                logger.warning(
                    "AI_PHASE1_SKIPPED_LATE | index=%s | date=%s | now=%s",
                    index, today, now.strftime("%H:%M:%S"),
                )
                from db.ai_models import write_run_log
                await write_run_log({
                    "run_date": today, "job": JOB_PRE_OPEN, "index_name": index,
                    "status": "SKIPPED_LATE",
                })
            else:
                actions.append("phase1")
                await _fire_phase1(index, now, today)

        rearm_key = f"phase1_rearm:{index}"
        if (_state.phase1_late_open.get(index)
                and rearm_key not in _state.fired
                and now_sec >= _hhmmss_to_seconds(PHASE1_LATE_OPEN_REARM_TIME_IST)):
            _state.fired.add(rearm_key)
            actions.append("phase1_rearm")
            await _fire_phase1_rearm(index, now, today)

        # PR-12 — Phase 2 (early-session) + event-driven re-runs.
        if phase2_enabled:
            oi_baseline_key = f"phase2_oi_baseline:{index}"
            if (oi_baseline_key not in _state.fired
                    and now_sec >= _hhmmss_to_seconds(PHASE2_OI_BASELINE_TIME_IST)):
                _state.fired.add(oi_baseline_key)
                actions.append("phase2_oi_baseline")
                await _fire_phase2_oi_baseline(index, now, today)

            phase2_key = f"phase2:{index}"
            if phase2_key not in _state.fired and now_sec >= phase2_baseline_fire_sec:
                _state.fired.add(phase2_key)
                actions.append("phase2")
                await _fire_phase2_baseline(index, now, today)

            if (phase2_key in _state.fired
                    and phase2_event_reruns_enabled
                    and now_sec <= _hhmmss_to_seconds(PHASE2_EVENT_ARM_UNTIL_TIME_IST)):
                actions.append("phase2_event_check")
                await _check_phase2_event(index, now, today)

        # PR-13 — 15-min deterministic re-scores (design §4.6), gated on the
        # existing timelineRescoresEnabled settings key.
        if timeline_rescores_enabled and timeline.is_within_rescore_window(now):
            last_rescore = _state.last_rescore_at.get(index)
            if last_rescore is None or (now - last_rescore).total_seconds() >= timeline.RESCORE_INTERVAL_SECONDS:
                actions.append("rescore_15m")
                await _fire_periodic_rescore(index, now, today)

        all_actions[index] = actions

    return {"actions": all_actions, "date": today}


def scheduler_status() -> dict[str, Any]:
    """Display-only scheduler state (feeds the /status endpoint, PR-9+)."""
    return {
        "schedulerWired": _running,
        "lastPostCloseRun": _state.last_post_close_run,
        "lastPostCloseResult": dict(_state.last_post_close_result),
        "lastRefinementRun": _state.last_refinement_run,
        "lastPhase1Run": _state.last_phase1_run,
        "lastPhase1Result": dict(_state.last_phase1_result),
        "phase1LateOpen": dict(_state.phase1_late_open),
        "lastPhase1RearmRun": _state.last_phase1_rearm_run,
        "lastPhase2Run": _state.last_phase2_run,
        "lastPhase2Result": dict(_state.last_phase2_result),
        "phase2EventFiresToday": dict(_state.phase2_event_fires_today),
        "lastRescoreAt": {k: v.isoformat() for k, v in _state.last_rescore_at.items()},
    }


# ── lifecycle ─────────────────────────────────────────────────────────────────

async def _loop() -> None:
    logger.info("AI_SCHEDULER_STARTED")
    while _running:
        try:
            await run_tick()
        except Exception as exc:  # never let the loop die
            logger.warning("AI_SCHEDULER_TICK_ERROR | %s: %s", type(exc).__name__, exc)
        await asyncio.sleep(_TICK_SECONDS)
    logger.info("AI_SCHEDULER_STOPPED")


def start_scheduler() -> None:
    global _task, _running
    if _running:
        return
    _running = True
    _task = asyncio.create_task(_loop())


async def stop_scheduler() -> None:
    global _task, _running
    _running = False
    if _task is not None:
        _task.cancel()
        try:
            await _task
        except (asyncio.CancelledError, Exception):
            pass
        _task = None
