"""Server-side IST scheduler (Phase C) for the Auto Start + Auto Strike workflow.

PAPER-ONLY. Drives two daily events for the configured default index:

  09:01 IST (prepare): wake, verify market-day + token presence, mark auto-start
                       pending. NO warmup, NO orders, NO strike-specific state.
  09:08 IST (select) : run the read-only LIVE-quote Auto Strike Preview, save to
                       the Strike Selection Master (fail-closed on stale quote;
                       never overwrite MANUAL), APPLY the final strikes to the
                       PAPER config, then start (or hot-reload) the PAPER engine
                       and let it warm up.

HARD GUARANTEES:
  - No LIVE enablement, no broker order submit/cancel/modify, no broker mutation.
  - execution_mode is forced to PAPER on every apply/start.
  - Idempotent: once per trading date per index; restart-safe (state reconstructed
    from the Strike Selection Master + live engine state).
  - If the engine is running with an ACTIVE trade, strikes are NOT changed
    (fail-closed). If the 09:08 quote is stale/missing, nothing is saved/started.
  - NOT a browser timer — runs as an asyncio task in the FastAPI lifespan.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.services import automation_settings as au
from app.services import strike_selection_master as sm

logger = logging.getLogger(__name__)

_IST = ZoneInfo("Asia/Kolkata")
_TICK_SECONDS = 20  # loop cadence; events fire on the first tick at/after their time

# Daily straddle-report ledger (advisory analytics). Hardcoded like the ai_intel
# scheduler's fixed times — deliberately NOT in automation_settings so the report
# runs every market day independent of the auto-start/auto-select toggles.
# 09:20: the first three 1-min option candles exist (09:15/16/17), so 1-min & 3-min
# P&L are computable. 15:45: post-close, after the AI evaluator has scored the day.
STRADDLE_REPORT_TIME_IST = "09:20"
STRADDLE_ENRICH_TIME_IST = "15:45"
# Retry cutoff for both jobs. Before this fix the day was marked fired BEFORE the
# attempt, so a single failed minute consumed the whole day's only try.
# Observed 2026-08-03: Fyers `history` returned {'s': 'no_data'} for every symbol
# between ~09:15 and 10:42 (554 errors in the 09:00 hour alone) while `quotes` kept
# working. The 09:20 job fired into that window, wrote nothing, marked itself done,
# and never retried — even though history was healthy from 10:42 for the next five
# hours. Now the jobs retry on each scheduler tick until they actually succeed.
# 15:30 = market close: after that a genuine no-data day should stop retrying rather
# than hammer Fyers all evening. The enrich job needs a later bound since it starts
# at 15:45 — it is capped separately below.
STRADDLE_RETRY_CUTOFF_IST = "15:30"
STRADDLE_ENRICH_CUTOFF_IST = "23:30"


class _SchedulerState:
    def __init__(self) -> None:
        self.date: str | None = None
        self.fired: set[str] = set()          # event keys fired today, e.g. "prepare:NIFTY"
        self.last_prepare: str | None = None
        self.last_select: str | None = None
        self.last_start: str | None = None
        self.warmup_status: str = "PENDING"   # PENDING | READY | FAILED | SKIPPED | APPLIED_NO_ENGINE
        self.last_select_result: str | None = None

    def roll_date(self, today: str) -> None:
        if self.date != today:
            self.date = today
            self.fired = set()
            self.warmup_status = "PENDING"


_state = _SchedulerState()
_task: asyncio.Task | None = None
_running = False


# ── helpers ───────────────────────────────────────────────────────────────────

def _now() -> datetime:
    return datetime.now(_IST)


def _hhmm_to_min(s: str) -> int:
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def _is_market_day(index: str, now: datetime) -> bool:
    """Delegates to app.models.market_session.is_market_day (moved there in
    Phase 3 — calendar rules belong to the models layer). Kept as an alias so
    existing callers/tests keep working."""
    from app.models.market_session import is_market_day
    return is_market_day(index, now)


def _apply_strikes_to_config(config: Any, strikes: list[dict[str, Any]]) -> int:
    """Set per-label strike price on the config from the selection. Returns the
    count applied. Only known S1..S5 labels with a positive strike are applied."""
    by_label = {str(s.get("label")): s for s in (strikes or []) if s.get("label")}
    applied = 0
    for sc in config.strikes:
        sel = by_label.get(sc.label)
        if sel and sel.get("strike"):
            sc.price = float(sel["strike"])
            applied += 1
    return applied


# ── 09:01 prepare ─────────────────────────────────────────────────────────────

async def _fire_prepare(index: str, now: datetime) -> None:
    logger.info(f"AUTO_ENGINE_PREPARE_TRIGGERED | index={index} | now={now.strftime('%H:%M:%S')} IST")
    # Read-only readiness signal only — NO engine start, NO warmup, NO orders,
    # NO broker call. Token presence is checked by file existence only.
    token_present = False
    try:
        from pathlib import Path
        from app.config import DATA_DIR
        base = Path(DATA_DIR) if DATA_DIR else Path(__file__).resolve().parents[2] / "data"
        tok = base / "fyers-token.json"
        token_present = tok.exists() and tok.stat().st_size > 0
    except Exception:
        token_present = False  # honest unknown → False
    _state.last_prepare = now.isoformat()
    logger.info(
        f"AUTO_ENGINE_PREPARE_STATUS | index={index} | marketDay=True | tokenPresent={token_present}"
    )


# ── 09:08 select + apply + start ──────────────────────────────────────────────

async def _resolve_selection(index: str, today: str, settings: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """Resolve final strikes for today. Returns (selection, source_or_reason).
    selection is a dict with a 'strikes' list, or None when nothing usable."""
    status = await sm.get_status(index, today)
    if status["source"] == sm.SOURCE_MANUAL:
        logger.info(f"AUTO_STRIKE_SELECTION_SKIPPED_MANUAL_OVERRIDE | index={index} | date={today}")
        current = await sm.get_current(index, today)
        return ({"strikes": (current or {}).get("strikes", [])}, sm.SOURCE_MANUAL)

    if not settings.get("autoStrikeSelectionEnabled"):
        # Auto strike disabled — use whatever is already in the master/config.
        current = await sm.get_current(index, today)
        return ({"strikes": (current or {}).get("strikes", [])} if current else None, "AUTO_STRIKE_DISABLED")

    logger.info(f"AUTO_STRIKE_SELECTION_TRIGGERED | index={index} | date={today}")
    preview = await sm.run_auto_strike_preview(index)
    selection, reason = sm.extract_selection_from_preview(preview)
    if selection is None:
        logger.warning(f"AUTO_STRIKE_SELECTION_FAILED_STALE_QUOTE | index={index} | reason={reason}")
        return (None, reason or "PREVIEW_FAILED")
    saved = await sm.save_auto_selection(index, today, selection)
    if not saved["saved"]:
        # stale quote / manual override → fail closed; do NOT proceed to start
        return (None, saved["reason"])
    return (selection, sm.SOURCE_AUTO)


async def _apply_and_start(index: str, selection: dict[str, Any], today: str,
                            *, auto_start_enabled: bool = True) -> None:
    """Apply final strikes to the PAPER config — ALWAYS, once a selection is
    valid and the active-trade guard passes. Then either hot-reload an
    already-running engine (unconditional — an already-running engine must
    never be left trading yesterday's strikes while the persisted config says
    otherwise) or start a stopped engine (only when auto_start_enabled).

    2026-07-23: Auto Strike Selection and Auto Start Engine are independent
    controls. auto_start_enabled=False means "do not START a currently
    stopped engine" — it must never mean "do not apply the new strikes/expiry"
    or "do not keep an already-running engine synchronized with them".

    Fail-closed if a running engine has an ACTIVE trade (unrelated to either
    toggle — protects strikes on a live-trading strike)."""
    from app.strategy.config import StrategyConfig
    from app.strategy.types import IndexType
    from app.runtime.registry import get_runner, start_runner

    idx = IndexType(index)
    runner = get_runner(idx)
    runner_running = runner is not None and getattr(runner.state, "engine_running", False)

    # Running engine with an active trade → do NOT change strikes (rule 3).
    if runner_running:
        active = any(getattr(t, "is_active", False) for t in runner.state.active_trades)
        if active:
            logger.warning(
                f"AUTO_APPLY_SKIPPED_ACTIVE_TRADE | index={index} | date={today} "
                f"| strikes unchanged (fail-closed)"
            )
            _state.warmup_status = "SKIPPED"
            return

    config = StrategyConfig.load_from_disk(idx)
    config.execution_mode = "PAPER"  # PAPER-only, always
    applied = _apply_strikes_to_config(config, selection.get("strikes", []))
    # EXP-ROLL (2026-07-08): the selection's resolved expiry (CURRENT_WEEKLY =
    # nearest future expiry; the monthly contract during the monthly-expiry
    # week) is applied to config alongside the strikes, so the expiry rolls
    # forward automatically every session — no manual date entry. Fail-open:
    # a missing/invalid expiry leaves the saved config value unchanged.
    _exp_raw = selection.get("expiry")
    if _exp_raw:
        try:
            _exp = date.fromisoformat(str(_exp_raw).strip())
            config.expiry_dd, config.expiry_mm, config.expiry_yy = _exp.day, _exp.month, _exp.year % 100
            logger.info(f"AUTO_EXPIRY_APPLIED | index={index} | expiry={_exp.isoformat()}")
        except ValueError:
            logger.warning(f"AUTO_EXPIRY_INVALID | index={index} | expiry={_exp_raw!r} | config expiry unchanged")
    else:
        logger.warning(f"AUTO_EXPIRY_MISSING | index={index} | selection had no expiry | config expiry unchanged")
    config.save_to_disk()

    # 2026-07-14 P0 — pre-open reconciliation. The LIVE submit gate needs a CLEAN
    # verdict recorded in the CURRENT IST session; a backend that has been up since a
    # previous session has none, so every entry (incl. the 09:15:40 market-open entry)
    # would be rejected with SUBMIT_GATE:RECONCILIATION_STATE_BLOCKING. Establish it
    # here — before the engine starts trading. Read-only, fail-closed, never blocks the
    # PAPER path: a failure only means LIVE entries stay blocked (and says so loudly).
    try:
        from app.services.live_lifecycle_runtime import ensure_session_reconciliation_clean
        session_recon = await ensure_session_reconciliation_clean(reason="PRE_OPEN_0908")
        logger.info(f"AUTO_PRE_OPEN_RECONCILIATION | index={index} | "
                    f"clean={session_recon.get('clean')} | reason={session_recon.get('reason')}")
    except Exception as exc:  # noqa: BLE001 — never break the auto-start path
        logger.warning(f"AUTO_PRE_OPEN_RECONCILIATION_ERROR | {type(exc).__name__}: {exc}")

    if runner_running:
        # Keep an already-running engine synchronized regardless of
        # auto_start_enabled — that toggle governs STARTING a stopped engine,
        # not whether a running one may drift from the persisted config.
        logger.info(f"AUTO_PAPER_ENGINE_HOT_RELOAD | index={index} | strikesApplied={applied}")
        logger.info(f"AUTO_WARMUP_STARTED | index={index}")
        await runner.hot_reload_config(config, reason="AUTO_0908_STRIKE_APPLY")
    elif auto_start_enabled:
        logger.info(f"AUTO_PAPER_ENGINE_START_TRIGGERED | index={index} | strikesApplied={applied}")
        logger.info(f"AUTO_WARMUP_STARTED | index={index}")
        runner = await start_runner(config)
    else:
        logger.info(
            f"AUTO_STRIKE_APPLIED_ENGINE_NOT_STARTED | index={index} | strikesApplied={applied} "
            f"| autoStartEngineEnabled=False | config updated on disk, no engine running, "
            f"left stopped — start manually or enable Auto Start Engine"
        )
        _state.last_start = _now().isoformat()
        await sm.mark_applied(index, today)
        _state.warmup_status = "APPLIED_NO_ENGINE"
        return

    _state.last_start = _now().isoformat()
    await sm.mark_applied(index, today)
    # Bounded, non-blocking-ish warmup confirmation (does not gate trading).
    for _ in range(30):
        if not getattr(runner.state, "is_warming_up", True):
            _state.warmup_status = "READY"
            logger.info(f"AUTO_WARMUP_COMPLETED | index={index}")
            return
        await asyncio.sleep(1)
    _state.warmup_status = "PENDING"  # still warming; existing warmup logs continue


async def _fire_select(index: str, now: datetime, today: str, settings: dict[str, Any]) -> None:
    selection, source = await _resolve_selection(index, today, settings)
    _state.last_select = now.isoformat()
    _state.last_select_result = source
    if source == sm.SOURCE_AUTO:
        logger.info(f"AUTO_STRIKE_SELECTION_SAVED | index={index} | date={today}")
    if selection is None or not selection.get("strikes"):
        logger.warning(f"AUTO_SELECT_FAILED_CLOSED | index={index} | reason={source} | engine NOT started")
        _state.warmup_status = "FAILED"
        return
    # 2026-07-23: Auto Strike Selection and Auto Start Engine are independent
    # controls. A successful selection is ALWAYS applied to StrategyConfig;
    # autoStartEngineEnabled only gates whether a STOPPED engine gets started
    # (an already-running engine is always hot-reloaded to stay in sync — see
    # _apply_and_start).
    await _apply_and_start(
        index, selection, today,
        auto_start_enabled=bool(settings.get("autoStartEngineEnabled")),
    )


# ── tick + reconstruction ─────────────────────────────────────────────────────

async def _reconstruct_fired(index: str, today: str) -> None:
    """Restart-safe: if today's master row already exists, the select event is
    considered done; if the engine is already running, prepare is done too."""
    try:
        current = await sm.get_current(index, today)
        # The select step is "done" only if the scheduler already ran it: an AUTO
        # row means auto-save ran; applied_to_strategy_config means apply+start ran.
        # A user's pre-09:08 MANUAL row that is NOT yet applied must still trigger
        # the 09:08 apply+start (using the manual strikes).
        if current is not None and (
            current["source"] == sm.SOURCE_AUTO or current["applied_to_strategy_config"]
        ):
            _state.fired.add(f"select:{index}")
        from app.strategy.types import IndexType
        from app.runtime.registry import get_runner
        runner = get_runner(IndexType(index))
        if runner is not None and getattr(runner.state, "engine_running", False):
            _state.fired.add(f"prepare:{index}")
    except Exception:
        pass  # best-effort reconstruction; never block the tick


async def _maybe_fire_straddle_report(now: datetime, today: str) -> list[str]:
    """Fire daily straddle-report generation (09:20) and outcome enrichment
    (15:45). Independent of the auto-start/auto-select toggles — an analytics
    ledger runs every market day. Fail-open: never raises into the tick loop.

    RETRY SEMANTICS (fixed 2026-08-03): the day is marked done only when the job
    actually SUCCEEDS. Previously `_state.fired.add()` ran before the attempt, and
    because `generate_and_persist` swallows per-index failures and returns
    {written, skipped} rather than raising, a failed run looked identical to a
    successful one — the key was already set, so nothing retried for the rest of
    the day. A ~90-minute Fyers `history` outage at 09:20 therefore cost the entire
    day's report even though the API recovered at 10:42 and stayed healthy.

    Now: retry on every scheduler tick until something is written, then stop.
    Bounded by STRADDLE_RETRY_CUTOFF_IST so a genuinely dataless day (holiday,
    delisted instrument) stops retrying at market close instead of looping all
    night. Still idempotent — the service upserts, so a duplicate run is harmless.
    """
    actions: list[str] = []
    now_min = now.hour * 60 + now.minute

    report_key = f"straddle_report:{today}"
    if (report_key not in _state.fired
            and now_min >= _hhmm_to_min(STRADDLE_REPORT_TIME_IST)
            and now_min <= _hhmm_to_min(STRADDLE_RETRY_CUTOFF_IST)):
        actions.append("straddle_report")
        try:
            from app.services.straddle_report_service import generate_and_persist
            summary = await generate_and_persist(now.date())
            written = summary.get("written") or []
            if written:
                _state.fired.add(report_key)   # success — done for today
                logger.info(
                    "STRADDLE_REPORT_DONE | date=%s | written=%s | skipped=%s",
                    today, written, summary.get("skipped") or [],
                )
            else:
                # Nothing written. Do NOT mark fired — the next tick tries again.
                logger.warning(
                    "STRADDLE_REPORT_RETRY | date=%s | nothing written (skipped=%s) "
                    "— will retry until %s IST",
                    today, summary.get("skipped") or [], STRADDLE_RETRY_CUTOFF_IST,
                )
        except Exception as exc:
            # Also does not mark fired: an exception is at least as retryable as a
            # skip, and the previous code silently burned the day here too.
            logger.warning(f"STRADDLE_REPORT_FIRE_ERROR | {type(exc).__name__}: {exc}")

    enrich_key = f"straddle_enrich:{today}"
    if (enrich_key not in _state.fired
            and now_min >= _hhmm_to_min(STRADDLE_ENRICH_TIME_IST)
            and now_min <= _hhmm_to_min(STRADDLE_ENRICH_CUTOFF_IST)):
        actions.append("straddle_enrich")
        try:
            from app.services.straddle_report_service import enrich_with_outcome
            result = await enrich_with_outcome(now.date())
            if result.get("enriched"):
                _state.fired.add(enrich_key)
                logger.info("STRADDLE_ENRICH_DONE | date=%s", today)
            else:
                # `no_report` is the common transient case: enrichment ran before the
                # report existed (e.g. the report itself was still retrying). Retrying
                # lets the two self-order without a hard dependency between them.
                logger.warning(
                    "STRADDLE_ENRICH_RETRY | date=%s | reason=%s — will retry until %s IST",
                    today, result.get("reason"), STRADDLE_ENRICH_CUTOFF_IST,
                )
        except Exception as exc:
            logger.warning(f"STRADDLE_ENRICH_FIRE_ERROR | {type(exc).__name__}: {exc}")

    return actions


async def run_tick(now: datetime | None = None) -> dict[str, Any]:
    """One scheduler evaluation. Safe to call repeatedly. Returns actions taken."""
    now = now or _now()
    today = now.strftime("%Y-%m-%d")
    _state.roll_date(today)
    settings = au.load_settings()
    index = settings.get("defaultIndex", "NIFTY")
    actions: list[str] = []

    # Advisory straddle-report ledger — market-day gated, but independent of the
    # automation-enabled gate below so it runs even when auto-start/select are off.
    if _is_market_day(index, now):
        actions.extend(await _maybe_fire_straddle_report(now, today))

    if not (settings.get("autoStartEngineEnabled") or settings.get("autoStrikeSelectionEnabled")):
        return {"actions": actions, "reason": "automation_disabled"}
    if not _is_market_day(index, now):
        return {"actions": actions, "reason": "not_market_day"}

    await _reconstruct_fired(index, today)
    now_min = now.hour * 60 + now.minute

    prepare_key = f"prepare:{index}"
    if (settings.get("autoStartEngineEnabled")
            and prepare_key not in _state.fired
            and now_min >= _hhmm_to_min(settings["autoStartEngineTimeIst"])):
        _state.fired.add(prepare_key)
        actions.append("prepare")
        await _fire_prepare(index, now)

    select_key = f"select:{index}"
    if (select_key not in _state.fired
            and now_min >= _hhmm_to_min(settings["autoStrikeSelectionTimeIst"])):
        _state.fired.add(select_key)
        actions.append("select")
        await _fire_select(index, now, today, settings)

    return {"actions": actions, "index": index, "date": today}


def _next_run_ist(settings: dict[str, Any], now: datetime) -> str | None:
    times = []
    if settings.get("autoStartEngineEnabled"):
        times.append(settings["autoStartEngineTimeIst"])
    if settings.get("autoStrikeSelectionEnabled"):
        times.append(settings["autoStrikeSelectionTimeIst"])
    if not times:
        return None
    now_min = now.hour * 60 + now.minute
    upcoming = sorted(t for t in times if _hhmm_to_min(t) > now_min)
    if upcoming:
        return f"{now.strftime('%Y-%m-%d')} {upcoming[0]} IST"
    nxt = (now + timedelta(days=1)).strftime("%Y-%m-%d")
    return f"{nxt} {sorted(times)[0]} IST"


def scheduler_status() -> dict[str, Any]:
    """Display-only scheduler state for the automation /status endpoint."""
    settings = au.load_settings()
    return {
        "schedulerWired": _running,
        "lastPrepareRun": _state.last_prepare,
        "lastSelectRun": _state.last_select,
        "lastSelectResult": _state.last_select_result,
        "lastStartRun": _state.last_start,
        "warmupStatus": _state.warmup_status,
        "nextRunIst": _next_run_ist(settings, _now()),
    }


# ── lifecycle ─────────────────────────────────────────────────────────────────

async def _loop() -> None:
    logger.info("AUTO_SCHEDULER_STARTED")
    while _running:
        try:
            await run_tick()
        except Exception as exc:  # never let the loop die
            logger.warning(f"AUTO_SCHEDULER_TICK_ERROR | {type(exc).__name__}: {exc}")
        # LIVE-13 — drive the execution orchestrator on the same cadence. It is
        # internally fail-safe (any error → effective PAPER) and cheap when the
        # selected mode is PAPER, so it is safe to call every tick unconditionally.
        try:
            from app.services import execution_orchestrator as _orch
            await _orch.evaluate()
        except Exception as exc:  # never let the loop die
            logger.warning(f"EXEC_ORCH_TICK_ERROR | {type(exc).__name__}: {exc}")
        await asyncio.sleep(_TICK_SECONDS)
    logger.info("AUTO_SCHEDULER_STOPPED")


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
