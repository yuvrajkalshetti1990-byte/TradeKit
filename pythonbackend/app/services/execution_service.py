"""ExecutionService — the single mode-dispatch boundary between StrategyRunner's
post-signal execution and the actual order path.

    StrategyRunner signal decision
      → ExecutionService.execute_entry / execute_exit
        → PAPER: PaperExecutionAdapter   (UNCHANGED — byte-identical delegation)
        → LIVE : readiness gate → live_execution_service (guarded, DORMANT)

PAPER is the default and is delegated straight through to the existing adapter —
no behavior change. LIVE is fail-closed: it requires the readiness gate to pass
AND every guard in live_execution_service (kill switch, capability, rate-limit,
submit-gate, duplicate, shape, correlation) — all OFF/blocking today, so LIVE
never reaches the broker. StrategyRunner imports THIS service, never a broker
adapter directly.
"""
from __future__ import annotations

import asyncio
import logging
import math
from typing import Any
from app.strategy.config import resolve_lots

logger = logging.getLogger(__name__)


# RC1 — EXIT legs must cross the spread so a risk-reducing close actually fills.
# A passive LIMIT at LTP can rest unfilled when the option ticks away, leaving a
# naked leg AND a stale resting order that can fill late and re-open the opposite
# position (2026-07-17 S3 incident). The exit LIMIT is therefore made marketable:
# priced past LTP by the DEEPER of a % of LTP or a min-tick floor, tick-aligned
# toward the fill side. ENTRIES are unaffected (an unfilled entry is harmless).
# NOTE: this bounds slippage, not fill certainty — an intrabar spike larger than
# the buffer can still miss; the complete backstop is a fill-timeout escalation
# (deferred Stage 2). Tunable here (1-line + redeploy); intentionally NOT wired
# into the fail-closed 4-field live_risk_config, where a missing field blocks LIVE.
_EXIT_MARKETABLE_PCT = 0.03        # cross at least 3% of LTP …
_EXIT_MARKETABLE_MIN_TICKS = 15    # … or 15 ticks, whichever is deeper
_DEFAULT_TICK = 0.05               # NSE options tick

# Kite Connect rejects a MARKET order sent via the API with no explicit
# market_protection value ("Market orders without market protection are not
# allowed via API..." — 2026-07-21 P0, 154/154 LIVE MARKET entries rejected
# all day). -1 = Zerodha's own automatic protection band applied per their
# current guidelines (kiteconnect 5.2.0 KiteConnect.place_order docstring),
# not a percentage we would have to pick and keep in sync with their policy.
_MARKET_PROTECTION_AUTO = -1

# Bounded automatic exit lifecycle (2026-07-17 S3 RC — layer 2: prevent(#83) →
# auto-recover(here) → operator(#84)). A stuck exit leg (still working past the
# timeout — the timeout lives in live_fill_bridge, the DETECTOR) is cancelled,
# broker-confirmed terminal, then the REMAINING qty is replaced at a WIDER
# marketable buffer, up to a bounded number of attempts; then it fails closed to
# RECONCILIATION_REQUIRED. Actuator constants (module constants, not the fail-closed
# risk store — #83 precedent).
_EXIT_MAX_REPRICE = 2              # cancel→replace cycles before terminal fail-closed
_EXIT_REPRICE_PCT_LADDER = (0.03, 0.06, 0.10)  # buffer by attempt index (initial, 1, 2)
_CANCEL_CONFIRM_ATTEMPTS = 3       # broker re-fetches to confirm a cancel terminal
_CANCEL_CONFIRM_INTERVAL_S = 3.0
_ORDER_TERMINAL_STATES = frozenset({"CANCELLED", "REJECTED", "EXPIRED"})


def _marketable_exit_price(ltp: float, side: str, tick: float = _DEFAULT_TICK,
                           pct: float = _EXIT_MARKETABLE_PCT) -> float:
    """Cross-the-spread LIMIT price for an EXIT leg. BUY-to-close → above LTP
    (aligned UP); SELL-to-close → below LTP (aligned DOWN, floored at one tick).
    Buffer = max(pct·LTP, min_ticks·tick); ``pct`` widens on each reprice attempt.
    Returns LTP unchanged for a non-positive LTP — the downstream LIMIT-price gate
    rejects that as BAD_LIMIT_PRICE."""
    eff_tick = tick if tick and tick > 0 else _DEFAULT_TICK
    if not isinstance(ltp, (int, float)) or ltp <= 0:
        return ltp
    buf = max(pct * ltp, _EXIT_MARKETABLE_MIN_TICKS * eff_tick)
    if str(side).upper() == "BUY":
        return round(math.ceil((ltp + buf) / eff_tick) * eff_tick, 2)
    proposed = math.floor((ltp - buf) / eff_tick) * eff_tick
    return round(proposed if proposed > 0 else eff_tick, 2)


# ── Bounded-exit-lifecycle default collaborators (injection seams for tests) ──
async def _default_cancel_live_order(*, broker_order_id: str) -> dict[str, Any]:
    from app.services.live_execution_service import cancel_live_order
    return await cancel_live_order(broker_order_id=broker_order_id)


async def _default_sync_order(live_order_id: Any) -> dict[str, Any]:
    from app.services.live_order_sync import sync_order_status_from_broker
    from app.adapters.zerodha_readonly import get_readonly_zerodha_creds
    creds = get_readonly_zerodha_creds()
    if not creds:
        return {"result": "BLOCKED", "reason": "NO_CREDS"}
    api_key, access_token = creds
    return await sync_order_status_from_broker(
        live_order_id, api_key=api_key, access_token=access_token)


def _default_halt_live(reason: str) -> None:
    """Halt LIVE after an untracked-position recovery: freeze NEW ENTRIES, keep exits
    transmittable.

    Emergency Stop, NOT the kill switch. The kill switch gates EVERY broker mutation at
    live_execution_service gate #1 (assert_broker_mutation_allowed), which includes exits
    and even cancels — so engaging it would leave healthy positions on OTHER strikes
    unmanageable by the engine, recreating the very "live position nobody can act on"
    class this recovery exists to prevent. set_emergency_stop is the codebase's own tool
    for exactly this trade-off; its docstring notes it deliberately does not engage the
    kill switch "either would also block exits".

    This still satisfies the invariant: no NEW LIVE entry can be opened while local state
    is inconsistent (enforced at the ExecutionService routing boundary), and the caller
    additionally returns reconciliationRequired=True, which independently blocks submits
    until an operator resolves it."""
    from app.services.execution_orchestrator import set_emergency_stop
    set_emergency_stop(True, reason=reason, updated_by="SYSTEM_UNTRACKED_POSITION")


def _event_meta(event: dict[str, Any]) -> dict[str, Any]:
    import json
    m = event.get("meta")
    if isinstance(m, dict):
        return m
    try:
        return json.loads(m) if m else {}
    except Exception:  # noqa: BLE001
        return {}


# LIVE-14 — translate readiness blockers (UNKNOWN_*/NOT_READY_*) into explicit
# operator reasons so a blocked LIVE entry never reports a bare "UNKNOWN_*".
_LIVE_BLOCK_REASON = {
    "marketDataFresh": "MARKET_DATA_STALE",
    "dayOpenOk": "DAY_OPEN_NOT_AVAILABLE",
    "staticIpv4Ok": "STATIC_IP_NOT_ALLOWED",
    "tokenValid": "BROKER_SESSION_EXPIRED",
    "brokerSessionReady": "BROKER_SESSION_EXPIRED",
    "brokerValidationRecent": "BROKER_SESSION_EXPIRED",
    # (Project B3D) The A6 `SIDE_AWARE_RECON_REQUIRED` reason was removed with the fence:
    # both-side LIVE is now gated per side by the reconciliation verdict at the submit
    # boundary, not by a config-level block.
}


def _map_block_reasons(blockers: list[str]) -> list[str]:
    """Map readiness blockers to explicit operator reasons. Unmapped blockers
    (e.g. EXECUTION_NOT_ARMED, KILL_SWITCH:*) pass through unchanged so nothing is
    hidden. Order preserved; duplicates collapsed."""
    out: list[str] = []
    for b in blockers:
        key = b.replace("UNKNOWN_", "").replace("NOT_READY_", "")
        mapped = _LIVE_BLOCK_REASON.get(key, b)
        if mapped not in out:
            out.append(mapped)
    return out


class ExecutionService:
    def __init__(self, runner: Any, *, live_send_adapter: Any = None) -> None:
        self._runner = runner
        # Optional test hook so a mocked all-green LIVE path can reach a fake send
        # without a real adapter. None in production.
        self._live_send_adapter = live_send_adapter

    @property
    def _mode(self) -> str:
        """SELECTED execution mode — the SINGLE routing authority (operator intent).

        Routing follows SELECTED mode ONLY. Readiness is NOT a routing input: it is a
        gate that either lets a LIVE order through or REJECTS it with an explicit
        reason — it never silently re-routes LIVE→PAPER. This is the deliberate
        replacement of the old effective-mode routing (which quietly paper-traded a
        LIVE selection whenever a prerequisite was unmet).

        This NEVER reads ``config.execution_mode`` (demoted to a non-authoritative
        compat field). Fail-safe: any error reading the selected-mode store → PAPER, so
        a broker order is never routed LIVE on a state-read fault (the selected-mode
        load is itself fail-safe to PAPER)."""
        try:
            from app.services.execution_orchestrator import get_selected_mode
            return get_selected_mode()
        except Exception:
            return "PAPER"

    def _is_live(self) -> bool:
        return str(self._mode).upper() == "LIVE"

    def _emergency_stopped(self) -> bool:
        """Emergency Stop is an ENTRY freeze under Selected-mode routing: it blocks new
        LIVE entries but leaves LIVE exits transmittable (so open positions can always
        be flattened). Fail-closed: if the state cannot be read, treat as stopped so a
        new LIVE entry is never placed on a state-read fault."""
        try:
            from app.services.execution_orchestrator import is_emergency_stopped
            return is_emergency_stopped()
        except Exception:
            return True

    # ── Entry ────────────────────────────────────────────────────────────────
    # Execution routing is exactly two states and is decided ONLY here (the routing
    # boundary), and it follows the operator's SELECTED mode ONLY. Engine lifecycle
    # (warmup/indicators/day-open/signals) is a separate concern and runs regardless of
    # which routing is selected.
    async def execute_entry(self, **kwargs: Any) -> Any:
        """PAPER-selected → PaperExecutionAdapter (simulated).
        LIVE-selected → guarded live path; the readiness gate REJECTS with an explicit
        reason when a prerequisite is unmet — it NEVER silently downgrades to PAPER.

        Emergency Stop freezes new entries in BOTH modes (exits stay allowed): an entry
        under E-Stop is rejected with an explicit EMERGENCY_STOP reason, never silently
        downgraded or paper-faked. E-Stop does NOT close open positions — flattening is
        Square Off All / the kill-switch paths, so the freeze stays reversible.

        LIVE-21 — ``is_forced_entry`` (default False) is popped here and threaded to the
        readiness gate. It relaxes ONLY the ``day_open_ok`` entry-readiness fact for a
        forced 09:15 timed entry (which fires before the 09:18 candle confirms day_open);
        EVERY other gate — market-data freshness, static IP, kill switch, arm, capability,
        session, risk — is enforced unchanged. It is NOT forwarded to the PAPER adapter."""
        is_forced_entry = bool(kwargs.pop("is_forced_entry", False))
        # Emergency Stop is mode-agnostic and is evaluated BEFORE the PAPER/LIVE
        # branch: it freezes NEW ENTRIES in both modes. Ordering is load-bearing —
        # while this check sat below the PAPER return, E-Stop had zero effect on
        # PAPER, so signal and market-open forced entries kept opening paper trades
        # under an engaged stop. Exits are deliberately never gated (see execute_exit).
        if self._emergency_stopped():
            mode = "LIVE" if self._is_live() else "PAPER"
            logger.warning("SR_ENTRY_BLOCKED | reason=EMERGENCY_STOP | mode=%s", mode)
            return self._result(
                False, "EMERGENCY_STOP",
                f"{mode} entry rejected: Emergency Stop engaged. Clear Emergency Stop to "
                "resume entries.",
                {"blockers": ["EMERGENCY_STOP"]})
        if not self._is_live():
            return await self._runner.paper_execution_adapter.open_strategy_trade(**kwargs)
        # C6 — single-leg LIVE entries are NOT reconciliation-certified.
        # docs/BLOCKER_SINGLE_LEG_LIVE_RECONCILIATION.md: _reconcile_with_broker
        # assumes every strategy position is CE+PE. A CE_ONLY/PE_ONLY position
        # trips `if not ce_pos or not pe_pos` -> "Broker flat" -> engine resets to
        # flat while the leg is STILL OPEN at the broker (orphaned live leg, the
        # 2026-07-16 naked-leg failure class). PR #141 made _build_live_legs able
        # to emit one leg; nothing then stopped LIVE + CE_ONLY from reaching it.
        # Fail closed HERE — before _live_entry, therefore before _readiness_ok,
        # _build_live_legs and any broker submission. ENTRY ONLY: execute_exit is
        # deliberately NOT guarded, so an already-open single-leg position can
        # always be flattened. Lift this when reconciliation is leg-aware.
        _ot = getattr(kwargs.get("option_type"), "value", kwargs.get("option_type"))
        if _ot in ("CE", "PE"):
            logger.error(
                "SR_ENTRY_BLOCKED | reason=SINGLE_LEG_LIVE_NOT_CERTIFIED | "
                "mode=LIVE | optionType=%s | action=DROP_TRADE", _ot)
            return self._result(
                False, "SINGLE_LEG_LIVE_BLOCKED",
                f"LIVE entry rejected: openingTradeMode {_ot}_ONLY is not "
                "reconciliation-certified for LIVE execution (single-leg positions "
                "are mis-reconciled as flat). Use BOTH for LIVE, or run "
                f"{_ot}_ONLY in PAPER.",
                {"blockers": ["SINGLE_LEG_LIVE_NOT_CERTIFIED"], "optionType": _ot})
        return await self._live_entry(is_forced_entry=is_forced_entry, **kwargs)

    # ── Exit ─────────────────────────────────────────────────────────────────
    async def execute_exit(self, **kwargs: Any) -> Any:
        """PAPER-selected → PaperExecutionAdapter.
        LIVE-selected → guarded live exit behind the minimal transmit-only readiness
        gate. Exits are ALWAYS attempted when LIVE is selected — including under
        Emergency Stop — so an open broker position can be flattened. A not-ready exit
        is REJECTED with an explicit reason, never routed to PAPER (that would
        fake-close a real broker position)."""
        if not self._is_live():
            return await self._runner.paper_execution_adapter.close_strategy_trade(**kwargs)
        return await self._live_exit(**kwargs)

    # ── LIVE (dormant / fail-closed) ─────────────────────────────────────────
    async def _readiness_ok(self, is_forced_entry: bool = False) -> tuple[bool, list[str]]:
        """ENTRY readiness — the full entry-grade gate (live_readiness), evaluated
        with the SAME runtime facts the UI/orchestrator readiness uses.

        LIVE-14 fix: the three caller-injected facts (marketDataFresh, dayOpenOk,
        staticIpv4Ok) are sourced from the live runner state + the CACHED static-IP
        proof via the shared collector — NO network call at submit time. This removes
        the UNKNOWN_* blockers that previously rejected every LIVE entry even when the
        UI showed READY. Fail-closed: any fact genuinely unavailable stays a blocker.
        Returns explicit operator reasons (never a bare UNKNOWN_* when the value is
        actually available).

        LIVE-21 — ``is_forced_entry=True`` overrides ONLY the ``day_open_ok`` fact to
        True for the readiness verdict. Rationale: a forced 09:15 timed entry (ignore-
        logic exact-time path) legitimately fires BEFORE the ~09:18 candle confirms
        day_open, and the normal candle-signal entry path does NOT require day_open to
        be *confirmed* (it gates on day_open being present via ``signal_ready``, not on
        ``day_open_confirmed``). day_open_ok in the readiness gate is a proxy for
        "indicators warmed"; a forced timed entry is intentionally pre-warmup, so this
        single fact is relaxed. Every OTHER fact (market_data_fresh, static_ipv4_ok) is
        passed through UNCHANGED from the collector, and every internal gate (kill
        switch, arm, capability, session, risk, DB-clean) is enforced unchanged."""
        from app.services.live_readiness import (
            evaluate_live_readiness, collect_runtime_readiness_facts,
        )
        # LIVE-15 — read the MANAGED M2 proof only. NO network egress at submit time and
        # NO ensure_fresh() here (that refreshes over the network); freshness is owned by
        # the readiness route + orchestrator. Deterministic submit latency, fail-closed.
        # LIVE-22 — context-aware fact selection lives in the collector (single
        # fact authority): for forced entries it returns tick-authority
        # market_data_fresh and the LIVE-21 day_open_ok relaxation. This method
        # forwards context and evaluates — it selects nothing itself.
        facts = collect_runtime_readiness_facts(
            runner=self._runner, is_forced_entry=is_forced_entry)
        verdict = await evaluate_live_readiness(
            market_data_fresh=facts["market_data_fresh"],
            day_open_ok=facts["day_open_ok"],
            static_ipv4_ok=facts["static_ipv4_ok"],
        )
        allowed = bool(verdict.get("strategyRunnerLiveAllowed"))
        raw_blockers = list(verdict.get("blockers", []))
        # ── Project B3D — A6 fence REMOVED ────────────────────────────────────────────
        # The Project A `SIDE_AWARE_RECON_REQUIRED` guardrail (which blocked LIVE whenever
        # BOTH legs were enabled) is gone: side-aware reconciliation now exists (Project B).
        # Independent LONG/SHORT LIVE is gated PER SIDE at the submit boundary
        # (is_new_live_submit_blocked(strategy_side=...) → the per-side reconciliation
        # verdict), not by a config-level both-sides block here. Every other LIVE safety
        # gate (kill switch, static IP, broker session, capability, risk, market-data
        # freshness, per-strike mutex, per-side reconciliation verdict) still applies.
        reasons = _map_block_reasons(raw_blockers)
        if not allowed:
            logger.warning(
                "LIVE entry blocked | reasons=%s | forced=%s | runtimeFacts: "
                "marketDataFresh=%s dayOpenOk=%s staticIpv4Ok=%s | "
                "rawBlockers=%s | factEvidence=%s",
                reasons, is_forced_entry, facts["market_data_fresh"],
                facts["day_open_ok"], facts["static_ipv4_ok"],
                raw_blockers, facts.get("evidence"),
            )
        return allowed, reasons

    async def _exit_readiness_ok(self) -> tuple[bool, list[str]]:
        """EXIT readiness — minimal transmit conditions only (LIVE-13 P0). Never
        blocked by entry-grade conditions, so an open position can always be closed
        as long as the broker order can be transmitted."""
        from app.services.live_readiness import evaluate_exit_readiness
        verdict = await evaluate_exit_readiness()
        return bool(verdict.get("exitReady")), list(verdict.get("blockers", []))

    # ── Bounded automatic exit lifecycle (stuck-leg corrective recovery) ────────
    async def resolve_stuck_exit_leg(
        self, trade: Any, leg_order: dict[str, Any], *,
        cancel_fn: Any = None, sync_fn: Any = None,
        readiness_fn: Any = None, submit_fn: Any = None,
    ) -> dict[str, Any]:
        """Corrective recovery of ONE stuck LIVE exit leg (layer 2: prevent(#83) →
        auto-recover(here) → operator(#84)). Cancel the working order, broker-confirm it
        terminal, then replace the REMAINING qty at a wider marketable buffer — bounded by
        _EXIT_MAX_REPRICE, else fail closed to RECONCILIATION_REQUIRED. Reuses the existing
        gated primitives (cancel_live_order, _submit_leg with intent=EXIT,
        sync_order_status_from_broker) and the established EXIT readiness gate — no gate
        weakened, no parallel path.

        INVARIANT: never submit a replacement until the prior order is broker-confirmed
        terminal with a known filled_qty; replace only (requested − filled). Any UNKNOWN /
        fetch failure / unconfirmed cancel / exhausted attempts → escalate, never resubmit.
        Injection seams keep it fully offline in tests."""
        from db.live_models import (
            get_trade_execution_id, get_execution_events, emit_execution_event,
        )
        trade_id = getattr(trade, "trade_id", None)
        boid = leg_order.get("broker_order_id")
        symbol = str(leg_order.get("broker_symbol") or "")
        live_order_id = leg_order.get("id")
        exit_side = str(leg_order.get("order_side") or leg_order.get("side") or "").upper()
        execution_id = await get_trade_execution_id(trade_id) if trade_id else None

        # Attempt budget from the LIVE-24 timeline (no schema change — the approved
        # structured-event mechanism).
        events = await get_execution_events(execution_id) if execution_id else []
        attempts = sum(
            1 for e in events if e.get("event_type") == "EXIT_REPRICE_ATTEMPT"
            and str(_event_meta(e).get("brokerSymbol")) == symbol)
        if attempts >= _EXIT_MAX_REPRICE:
            return await self._escalate_stuck_exit(symbol, boid, "MAX_REPRICE_EXHAUSTED")
        if not boid:
            return await self._escalate_stuck_exit(symbol, boid, "NO_BROKER_ORDER_ID")

        # RESTART-BOUND INVARIANT: record the attempt on the LIVE-24 timeline (committed to
        # DB) BEFORE any broker mutation. The retry budget is reconstructed from these
        # persisted events keyed by the trade's persisted execution_id, so a restart at ANY
        # point in the cancel→confirm→replace cycle can never lose an attempt — reprices are
        # STRICTLY bounded by _EXIT_MAX_REPRICE regardless of restart timing (an attempt that
        # a restart interrupts still counts, which only bounds tighter → escalate, never loop).
        new_attempt = attempts + 1
        await emit_execution_event(execution_id, "EXIT_REPRICE_ATTEMPT", {
            "attempt": new_attempt, "priorBrokerOrderId": boid, "brokerSymbol": symbol,
        }, unique=False)

        # 1) Cancel the working order (existing gated primitive).
        cres = await (cancel_fn or _default_cancel_live_order)(broker_order_id=boid)
        if not cres.get("sent"):
            return await self._escalate_stuck_exit(
                symbol, boid, f"CANCEL_REFUSED:{cres.get('reason')}")

        # 2) Broker-confirm terminal + read filled_qty (bounded).
        confirmed = await self._confirm_cancel_terminal(live_order_id, trade_id, sync_fn=sync_fn)
        status, filled = confirmed.get("status"), confirmed.get("filled_qty")
        if status == "FILLED":  # cancel lost the race — leg is filled; let the bridge book.
            return {"action": "filled_during_cancel", "brokerOrderId": boid, "symbol": symbol}
        if status not in _ORDER_TERMINAL_STATES or filled is None:  # UNKNOWN/unconfirmed
            return await self._escalate_stuck_exit(symbol, boid, f"CANCEL_UNCONFIRMED:{status}")

        # 3) Remaining qty — INVARIANT: only after confirmed terminal, only the remainder.
        remaining = int(leg_order.get("requested_qty") or 0) - int(filled or 0)
        if remaining <= 0:  # fully filled before the cancel landed → nothing to replace.
            return {"action": "already_flat", "brokerOrderId": boid, "symbol": symbol}

        # 4) Inherit the established EXIT readiness gate (kill switch / broker session /
        #    capability-while-position-open per the orchestrator invariant). A genuine
        #    safety block → escalate, never force.
        ok, blockers = await (readiness_fn or self._exit_readiness_ok)()
        if not ok:
            return await self._escalate_stuck_exit(symbol, boid, f"EXIT_NOT_READY:{blockers}")

        # 5) Build + submit the replacement (remaining qty, wider marketable buffer, EXIT
        #    intent → inherits every exit gate incl. the phantom-exit proof).
        pct = _EXIT_REPRICE_PCT_LADDER[min(new_attempt, len(_EXIT_REPRICE_PCT_LADDER) - 1)]
        leg = "CE" if symbol.upper().endswith("CE") else "PE"
        strike = self._runner.strikes.get(getattr(trade, "strike_label", None))
        ltp = getattr(strike, "ce_close" if leg == "CE" else "pe_close", None)
        limit_price = _marketable_exit_price(ltp, exit_side, _DEFAULT_TICK, pct) if ltp else ltp
        group_id = f"SR_EXIT_REPRICE{new_attempt}_{leg}_{boid}"
        replacement = {
            "broker_symbol": symbol, "side": exit_side, "qty": remaining,
            "product": "MIS", "order_type": "LIMIT", "limit_price": limit_price,
            "leg": leg, "intent": "EXIT", "straddle_group_id": group_id,
            "correlation_id": f"{group_id}_{leg}", "execution_id": execution_id,
        }
        sres = await (submit_fn or self._submit_leg)(replacement)
        if not (sres.get("sent") and str(sres.get("status", "")).upper()
                not in ("REJECTED", "FAILED")):
            return await self._escalate_stuck_exit(
                symbol, boid, f"REPLACE_BLOCKED:{sres.get('reason') or sres.get('status')}")

        logger.warning(
            "EXIT_LEG_REPRICED | trade=%s | leg=%s | attempt=%d | remaining=%d | "
            "priorOrder=%s | newLimit=%s",
            trade_id, leg, new_attempt, remaining, boid, limit_price)
        return {"action": "repriced", "attempt": new_attempt, "remainingQty": remaining,
                "brokerSymbol": symbol, "newLimitPrice": limit_price}

    async def _confirm_cancel_terminal(
        self, live_order_id: Any, trade_id: Any, *, sync_fn: Any = None,
    ) -> dict[str, Any]:
        """Bounded broker re-fetch until the order is terminal. Returns {status,
        filled_qty}. UNKNOWN / unconfirmed within the window → filled_qty=None so the
        caller fails closed and never replaces."""
        from db.live_models import get_live_orders_for_trade
        _sync = sync_fn or _default_sync_order
        status = None
        for i in range(_CANCEL_CONFIRM_ATTEMPTS):
            await _sync(live_order_id)
            row = next((o for o in await get_live_orders_for_trade(trade_id)
                        if o.get("id") == live_order_id), None)
            if row is not None:
                status = str(row.get("status") or "").upper()
                if status == "FILLED" or status in _ORDER_TERMINAL_STATES:
                    return {"status": status, "filled_qty": int(row.get("filled_qty") or 0)}
            if i + 1 < _CANCEL_CONFIRM_ATTEMPTS:
                await asyncio.sleep(_CANCEL_CONFIRM_INTERVAL_S)
        return {"status": status, "filled_qty": None}

    async def _escalate_stuck_exit(self, symbol: str, boid: Any, reason: str) -> dict[str, Any]:
        """Terminal fail-closed: persist RECONCILIATION_REQUIRED (blocks new LIVE entries,
        routes the operator to Reconcile & Recover / Adopt) + emit LIVE_EXIT_LEG_UNRESOLVED.
        Never resubmits."""
        try:
            from app.adapters.live_reconciliation import mark_manual_intervention_required
            await mark_manual_intervention_required(
                f"LIVE_EXIT_LEG_UNRESOLVED:{reason} symbol={symbol} order={boid}")
        except Exception as exc:  # noqa: BLE001
            logger.error("STUCK_EXIT_ESCALATE_PERSIST_FAILED | %s", type(exc).__name__)
        logger.critical(
            "LIVE_EXIT_LEG_UNRESOLVED | symbol=%s | order=%s | reason=%s — automation "
            "stopped, RECONCILIATION_REQUIRED; operator recovery required",
            symbol, boid, reason)
        return {"action": "escalated", "reason": reason, "symbol": symbol, "brokerOrderId": boid}

    def _result(self, accepted: bool, code: str, message: str, raw: dict | None = None) -> Any:
        # Same OrderResult type the PaperExecutionAdapter returns (models, not
        # contracts) so the runner's adapter_result handling is identical.
        from app.adapters.models import OrderResult
        return OrderResult(accepted=accepted, error_code=None if accepted else code,
                           message=message, raw=raw or {})

    # ── LIVE order construction (LIVE-7A T2B) ────────────────────────────────
    # A straddle action is TWO legs (CE + PE). The order is built ONLY from the
    # resolver-backed Zerodha tradingsymbol — never a string-concatenated or
    # label fallback. Expiry has a SINGLE authority: runner config. If the
    # resolver fails (incl. MASTER_MISSING) we fail closed — no order is built.
    #
    # SINGLE SYMBOL AUTHORITY (LIVE-7A precheck): the canonical instrument and its
    # resolution use the SAME path a manual Zerodha order uses —
    # CanonicalInstrument(segment=Segment.OPTIDX.value) + the shared _INDEX_EXCHANGE
    # map (resolver.py) → resolve_zerodha_instrument() → the one instruments master.
    # No private exchange map, no literal segment, no duplicate resolver flow.

    def _expiry_date(self):
        """Single expiry authority: runner config expiry_yy/mm/dd. No other source."""
        from datetime import date
        cfg = self._runner.config
        yy = int(cfg.expiry_yy)
        year = yy + 2000 if yy < 100 else yy
        return date(year, int(cfg.expiry_mm), int(cfg.expiry_dd))

    def _canonical(self, option_type: str, strike_price: float):
        """Build the broker-neutral CanonicalInstrument the resolver expects, using
        the SAME segment value + index→exchange authority as every other path
        (manual order, dry-run, FYERS resolver). No duplicate mapping logic."""
        from app.adapters.instruments import CanonicalInstrument, Segment
        from app.adapters.resolver import _INDEX_EXCHANGE
        idx = str(self._runner.config.index.value).upper()
        return CanonicalInstrument(
            exchange=_INDEX_EXCHANGE.get(idx, "NSE"),
            underlying=idx, segment=Segment.OPTIDX.value,
            expiry=self._expiry_date(), strike=strike_price,
            option_type=option_type.upper(),
        )

    def _resolve_instrument(self, option_type: str, strike_price: float) -> Any:
        """Resolve the Zerodha instrument ref (tradingsymbol + lot_size + …) — the SAME
        resolve_zerodha_instrument used by manual orders. Raises ZerodhaResolutionError
        (MASTER_MISSING / NOT_FOUND / AMBIGUOUS) — caller fails closed. Never guesses.
        Returns the full ref so the caller sizes the order from the instrument's real
        lot_size (see _effective_lot_size) rather than a hardcoded constant."""
        from app.adapters.zerodha_resolver import (
            resolve_zerodha_instrument, ZerodhaResolutionError,
        )
        ref = resolve_zerodha_instrument(self._canonical(option_type, strike_price))
        if not getattr(ref, "tradingsymbol", None):
            raise ZerodhaResolutionError("RESOLVER_RETURNED_NO_TRADINGSYMBOL")
        return ref

    def _effective_lot_size(self, ref: Any) -> int:
        """Lot size for the ORDER quantity, auto-sourced from the resolved Zerodha
        instrument. Its lot_size comes from the local Zerodha instruments master, which
        tracks the CURRENT NSE/BSE contract, so an exchange lot-size change is picked up
        automatically (no code edit) for NIFTY, BANKNIFTY and SENSEX alike.

        Fail-safe: falls back to the strategy-config constant (constants.py, per index)
        when the instrument does not carry a usable (> 0) lot_size — a real order must
        never be sized from a missing/zero value. Logs LOT_SIZE_AUTO_ADAPTED when the
        live value differs from the constant (so an exchange change is visible in the
        logs) and LOT_SIZE_FALLBACK_CONSTANT when it falls back."""
        constant = int(self._runner.config.index_config.lot_size)
        raw = getattr(ref, "lot_size", None)
        try:
            instrument_lot = int(raw) if raw is not None else 0
        except (TypeError, ValueError):
            instrument_lot = 0
        if instrument_lot <= 0:
            logger.warning(
                "LOT_SIZE_FALLBACK_CONSTANT | symbol=%s instrument_lot_size=%r unusable "
                "→ using strategy constant=%d",
                getattr(ref, "tradingsymbol", "?"), raw, constant)
            return constant
        if instrument_lot != constant:
            logger.warning(
                "LOT_SIZE_AUTO_ADAPTED | symbol=%s zerodha_lot_size=%d != constant=%d — "
                "sizing the order from the live Zerodha (exchange) value",
                getattr(ref, "tradingsymbol", "?"), instrument_lot, constant)
        return instrument_lot

    def _build_live_legs(self, *, label, is_long: bool, intent: str,
                         time_tag: Any, execution_id: str | None = None,
                         exit_qty_by_leg: dict[str, int] | None = None,
                         option_type: Any = None,
                         leg_set: tuple[str, ...] | None = None) -> list[dict[str, Any]]:
        """Order-leg list for one strategy action. Default (STR/None): the classic
        two-leg (CE, PE) straddle — byte-identical to pre-feature behavior.
        Opening Trade Mode: option_type CE/PE builds a SINGLE leg (the opening
        trade's instrument); a group of one is valid under the group-aware gate.
        ENTRY side = BUY(long)/SELL(short); EXIT side = opposite. Per-leg LIMIT
        price = that leg's live LTP (ce_close / pe_close) — NEVER the synthetic
        straddle close. Raises on resolver failure.

        C6 Phase 3 — ``leg_set`` (explicit ("CE",)/("PE",)/("CE","PE")) takes precedence
        over ``option_type`` and is how the EXIT path passes a leg set it has PROVEN
        from broker orders (see ``_live_exit``). ``option_type`` remains the ENTRY
        path's convenience form and is mapped through the same single authority,
        ``position_shape.legs_of_shape`` — leg selection no longer lives here."""
        strike = self._runner.strikes.get(label)
        strike_price = float(getattr(strike, "strike_price", 0) or 0)
        if strike_price <= 0:
            from app.adapters.zerodha_resolver import ZerodhaResolutionError
            raise ZerodhaResolutionError("STRIKE_PRICE_UNAVAILABLE")
        entry_side = "BUY" if is_long else "SELL"
        side = entry_side if intent == "ENTRY" else ("SELL" if is_long else "BUY")
        # LIVE-10B — the strategy lot count (execution lot source); carried on the leg
        # so the runtime risk gate can enforce the maxLotsPerOrder safety ceiling.
        # qty is computed PER LEG below (lots × the resolved instrument's lot_size).
        lots = int(resolve_lots(self._runner.config, label, is_long))
        # LIVE-7A T2D — ONE deterministic straddle_group_id shared by BOTH legs of
        # this single strategy action, so the group-aware submit gate treats CE+PE
        # as one action (not two concurrent orders). Per-leg correlation_id stays
        # unique (group_id + leg) so the duplicate guard remains per-leg.
        direction = "LONG" if is_long else "SHORT"
        group_id = f"SR_{direction}_{intent}_{getattr(label,'value',label)}_{time_tag}"
        is_exit = str(intent).upper() == "EXIT"
        # Opening Trade Mode: leg selection by instrument. STR/None → CE+PE pair
        # (unchanged); CE/PE → single leg. group_id/correlation_id shapes unchanged.
        # C6 Phase 3 — the selection itself is owned by position_shape.legs_of_shape,
        # the same authority reconciliation uses. An explicit leg_set (EXIT, proven
        # from broker orders) wins; otherwise option_type is mapped through it. An
        # UNRESOLVABLE option_type still yields the classic CE+PE pair, preserving the
        # pre-feature default for STR/None/legacy callers byte-for-byte.
        from app.strategy.position_shape import legs_of_shape
        _price_of = {"CE": getattr(strike, "ce_close", None),
                     "PE": getattr(strike, "pe_close", None)}
        if leg_set is not None:
            # An EXPLICIT empty leg set is a caller bug, never "build the default pair".
            # _live_two_leg refuses an unresolvable exit before reaching here; this is
            # the defence-in-depth so a future direct caller cannot silently turn
            # "I don't know what to close" into a straddle.
            if not leg_set:
                raise ValueError("EMPTY_LEG_SET: refusing to build legs for an "
                                 "unresolved position shape")
            _legs = tuple(leg_set)
        else:
            _legs = legs_of_shape(option_type) or ("CE", "PE")
        _pairs = [(leg, _price_of[leg]) for leg in _legs if leg in _price_of]
        legs = []
        for leg, price in _pairs:
            ref = self._resolve_instrument(leg, strike_price)
            # EXIT: marketable LIMIT (#83) — crosses the spread so a close fills instead
            # of resting as a passive limit / leaving a stale order.
            # ENTRY: MARKET — both straddle legs must fill TOGETHER in ~ms. A passive
            # LIMIT@LTP entry leg rests whenever its price ticks away in the moment after
            # placement, leaving a NAKED single leg (2026-07-20: a PE entry LIMIT@96.5
            # rested ~57s → ~56s naked short CE). Zerodha allows MARKET for NIFTY/BANKNIFTY
            # current+near weekly/monthly, non-deep-ITM (<5%); a restricted contract rejects
            # → the existing _partial_fail_closed flattens the filled sibling (never a naked
            # leg). The recorded entry price is the REAL broker fill (live_fill_bridge),
            # never a limit — so PAPER / replay / parity are unaffected.
            if is_exit:
                order_type = "LIMIT"
                limit_price = price
                market_protection = None
                if price is not None:
                    tick = float(getattr(ref, "tick_size", 0) or _DEFAULT_TICK)
                    limit_price = _marketable_exit_price(price, side, tick)
            else:
                order_type = "MARKET"
                limit_price = None
                # Required by Kite for API-submitted MARKET orders (see
                # _MARKET_PROTECTION_AUTO above) — carried explicitly on the leg,
                # same as limit_price, rather than left as an adapter-only default.
                market_protection = _MARKET_PROTECTION_AUTO
            if is_exit and exit_qty_by_leg and int(exit_qty_by_leg.get(leg, 0)) > 0:
                # EXIT closes EXACTLY the opened quantity (broker-fill truth of what this
                # position holds) — never a recompute. This is the invariant that keeps
                # an exit correct even if the instrument lot_size changed between entry
                # and exit (e.g. a mid-session master refresh) or the trade record's
                # lot_size diverges from the master-sized entry order.
                qty = int(exit_qty_by_leg[leg])
            else:
                # ENTRY (and the exit fallback when the opened qty is unavailable):
                # auto-size from the resolved Zerodha instrument's lot_size (tracks the
                # current exchange contract), fail-safe to the strategy constant. Both
                # straddle legs share underlying/expiry, so they size equally.
                qty = lots * self._effective_lot_size(ref)
                if is_exit:
                    logger.warning(
                        "EXIT_QTY_FALLBACK_RECOMPUTE | leg=%s label=%s — opened quantity "
                        "unavailable; sizing exit from resolved lot_size (%d)",
                        leg, getattr(label, "value", label), qty)
            legs.append({
                "broker_symbol": ref.tradingsymbol,
                "side": side, "qty": qty, "product": "MIS", "order_type": order_type,
                "limit_price": limit_price, "market_protection": market_protection,
                "leg": leg, "intent": intent,
                "lots": lots,
                "straddle_group_id": group_id,
                # LIVE-24 (24B): the ONE execution_id shared by both legs of this
                # action, carried onto the leg → submit → live_orders row.
                "execution_id": execution_id,
                "correlation_id": f"{group_id}_{leg}",
                # Project B (B1, observational): logical strategy side (SHORT|LONG),
                # carried leg → submit → live_orders/broker_fills row. Write-path only —
                # reconciliation stays account-scoped in B1. No behavior change. The side
                # is ALSO already broker-visible via the group_id prefix (SR_<direction>_).
                "strategy_side": direction,
            })
        return legs

    async def _submit_leg(self, leg: dict[str, Any]) -> dict[str, Any]:
        from app.services.live_execution_service import submit_live_order
        # LIVE-24 (24C): per-leg submit timeline event (not unique — one per leg).
        await self._emit(leg.get("execution_id"), "BROKER_SUBMIT",
                         {"leg": leg.get("leg"), "intent": leg.get("intent"),
                          "correlation_id": leg.get("correlation_id")}, unique=False)
        res = await submit_live_order(order=leg, correlation_id=leg["correlation_id"],
                                      send_adapter=self._live_send_adapter)
        res = dict(res or {})
        res["leg"] = leg["leg"]
        res["_order"] = leg
        return res

    @staticmethod
    async def _emit(execution_id: str | None, event_type: str,
                    meta: dict[str, Any] | None = None, *, unique: bool | None = None) -> None:
        """Fire-and-forget execution-timeline emit (LIVE-24 24C). Never blocks or
        raises the trading path — a timeline write failure must not fail an order."""
        if not execution_id:
            return
        try:
            from db.live_models import emit_execution_event
            await emit_execution_event(execution_id, event_type, meta, unique=unique)
        except Exception as exc:  # noqa: BLE001 — timeline is audit, never blocking
            logger.warning("EXECUTION_EVENT_EMIT_FAILED | execution_id=%s | event=%s | %s",
                           execution_id, event_type, type(exc).__name__)

    async def _partial_fail_closed(self, *, intent: str, succeeded: dict, failed: dict) -> Any:
        """AUTO-FLATTEN + HALT + ALERT, using existing primitives only.

        Synchronously a leg is at most ACKNOWLEDGED (fills come later via recon),
        so we: (1) best-effort CANCEL the acknowledged leg, (2) mark
        reconciliationRequired=True so the EXISTING reconciliation/square-off path
        flattens any confirmed fill (no new recon architecture), (3) ALERT, and
        (4) return fail-closed — the position is NEVER marked open/closed here."""
        from app.services.live_execution_service import cancel_live_order
        boid = (succeeded.get("result") or {}).get("brokerOrderId") if isinstance(
            succeeded.get("result"), dict) else succeeded.get("brokerOrderId")
        cancel_res = None
        if boid:
            try:
                cancel_res = await cancel_live_order(broker_order_id=str(boid),
                                                     send_adapter=self._live_send_adapter)
            except Exception as exc:  # noqa: BLE001 — flatten attempt must not raise
                cancel_res = {"sent": False, "reason": f"CANCEL_ERROR:{type(exc).__name__}"}
        logger.critical(
            "LIVE_PARTIAL_LEG_FAILURE | intent=%s | succeededLeg=%s | failedLeg=%s | "
            "action=AUTO_FLATTEN+HALT+ALERT | cancel=%s | reconciliationRequired=True",
            intent, succeeded.get("leg"), failed.get("leg"), cancel_res,
        )
        code = "LIVE_PARTIAL_ENTRY_FLATTENED" if intent == "ENTRY" else "LIVE_PARTIAL_EXIT_UNRESOLVED"
        return self._result(False, code,
                            f"Partial {intent} leg failure — flatten+halt; reconciliation required.",
                            {"reconciliationRequired": True, "halted": True,
                             "succeededLeg": succeeded.get("leg"), "failedLeg": failed.get("leg"),
                             "cancel": cancel_res, "blockFurtherSubmits": True})

    async def _live_two_leg(self, *, label, is_long: bool, intent: str, time_tag: Any,
                            is_forced_entry: bool = False, execution_id: str | None = None,
                            exit_qty_by_leg: dict[str, int] | None = None,
                            option_type: Any = None,
                            leg_set: tuple[str, ...] | None = None) -> Any:
        """Shared LIVE entry/exit: readiness gate → build two legs (fail closed on
        resolver error) → submit both → success only if BOTH sent; else fail-closed
        partial policy. submit is NOT a fill (broker-confirmed lifecycle via recon).

        ENTRY uses the full entry-grade readiness gate; EXIT uses the minimal
        transmit-only readiness (LIVE-13 P0) so an open position is never trapped by
        entry-grade conditions (stale market data, day-open, risk, in-flight, ...).

        LIVE-22 — ``is_forced_entry`` is forwarded to the ENTRY readiness gate only
        (EXIT path unaffected). Context-aware fact selection lives entirely in
        collect_runtime_readiness_facts: for forced entries it relaxes day_open_ok
        and derives market_data_fresh from tick receive ages (see
        ``_readiness_ok``)."""
        if str(intent).upper() == "EXIT":
            ok, blockers = await self._exit_readiness_ok()
        elif is_forced_entry:
            ok, blockers = await self._readiness_ok(is_forced_entry=True)
        else:
            ok, blockers = await self._readiness_ok()
        if not ok:
            logger.warning("SR_LIVE_%s_BLOCKED | readiness NO-GO | blockers=%s", intent, blockers)
            return self._result(False, "LIVE_NOT_READY",
                                "StrategyRunner LIVE not ready: " + ",".join(blockers),
                                {"blockers": blockers})
        # C6 Phase 3 — an EXIT must PROVE which legs it is closing before building any.
        # `leg_set` is None for ENTRY (option_type drives selection) and a resolved
        # tuple for EXIT; an EMPTY tuple means neither this trade's entry orders nor
        # the trade record could establish the shape. Refuse rather than guess a
        # straddle and submit a leg the position never opened (see _live_exit).
        # Deliberately placed AFTER the readiness gate: readiness is the older and
        # broader contract ("LIVE is not permitted right now"), and inverting the two
        # would change which blocker an operator sees when both apply.
        if leg_set is not None and not leg_set:
            logger.error(
                "LIVE_EXIT_SHAPE_UNKNOWN | label=%s — no ENTRY live_orders and no "
                "active-trade shape; refusing to build exit legs (would have to guess). "
                "Reconcile (Chain B), then square off via the broker terminal if the "
                "position is real.", getattr(label, "value", label))
            await self._emit(execution_id, "EXIT_BLOCKED", {"reason": "EXIT_SHAPE_UNKNOWN"})
            return self._result(
                False, "EXIT_SHAPE_UNKNOWN",
                "LIVE exit rejected: cannot prove which legs this position holds "
                "(no entry orders on record). Reconcile before exiting.",
                {"blockers": ["EXIT_SHAPE_UNKNOWN"]})
        # LIVE-24 (24C): readiness passed → READY (entry only; exit has its own path).
        if str(intent).upper() != "EXIT":
            await self._emit(execution_id, "READY", {"forced": is_forced_entry})
        # Build (fail closed on any resolver failure — incl. MASTER_MISSING).
        from app.adapters.zerodha_resolver import ZerodhaResolutionError
        try:
            legs = self._build_live_legs(label=label, is_long=is_long, intent=intent,
                                         time_tag=time_tag, execution_id=execution_id,
                                         exit_qty_by_leg=exit_qty_by_leg,
                                         option_type=option_type, leg_set=leg_set)
        except ZerodhaResolutionError as exc:
            logger.error("LIVE_%s_SYMBOL_UNRESOLVED | reason=%s — fail closed, no order built",
                         intent, exc)
            return self._result(False, "LIVE_SYMBOL_UNRESOLVED",
                                f"Resolver failed ({exc}); no LIVE order constructed.",
                                {"reason": str(exc)})
        # Submit both legs CONCURRENTLY. Was sequential (CE, then PE) — PE waited on CE's
        # full broker round-trip, so a slow leg-1 ack widened the naked-leg window to
        # seconds. Firing both together shrinks that window to ~the scheduling gap.
        # Safe because:
        #  * the submit/in-flight gate is straddle-group-aware and PROVEN race-safe — it
        #    excludes a same-group sibling whether or not the sibling's live_orders row
        #    exists yet at check time (both concurrent orderings pass). See
        #    tests/test_live7a_t2d_group_gate.py::test_same_group_acknowledged_does_not_block.
        #  * per-leg correlation_id ({group}_{leg}) keeps the duplicate guard per-leg.
        #  * the live_orders row is written AFTER the send (in _persist_place_result), so
        #    neither leg's gate check depends on the other having reserved a row.
        # return_exceptions=True so a raise in one leg cannot cancel the sibling
        # mid-flight; an exception is mapped to a FAILED leg → the existing
        # accepted/failed split + _partial_fail_closed handle it unchanged. Order is
        # preserved by gather (results[0]=CE, results[1]=PE).
        raw = await asyncio.gather(*(self._submit_leg(leg) for leg in legs),
                                   return_exceptions=True)
        results = []
        for leg, r in zip(legs, raw):
            if isinstance(r, BaseException):
                logger.error("LIVE_LEG_SUBMIT_EXCEPTION | leg=%s | %s — treated as a "
                             "failed leg (fail-closed partial policy applies)",
                             leg.get("leg"), type(r).__name__)
                results.append({"sent": False, "leg": leg.get("leg"),
                                "reason": f"SUBMIT_EXCEPTION:{type(r).__name__}",
                                "status": "FAILED"})
            else:
                results.append(r)
        # A leg is ACCEPTED only when it both reached the broker AND was acknowledged.
        # `sent` means "transmitted to the adapter" — a REJECTED / UNKNOWN / blocked
        # leg is NOT accepted. (A submit is never a fill; fills arrive via recon.)
        def _accepted(r: dict) -> bool:
            return bool(r.get("sent")) and r.get("status") == "ACKNOWLEDGED"
        accepted = [r for r in results if _accepted(r)]
        failed = [r for r in results if not _accepted(r)]
        if not accepted:
            # No leg opened a position (all blocked / rejected / unknown). Nothing to
            # flatten — fail-closed with the per-leg reasons.
            def _leg_summary(r: dict) -> str:
                # A gate block (kill switch / capability / rate-limit / submit-gate)
                # never reaches the adapter — submit_live_order() returns the real
                # reason directly in `reason` (e.g. "KILL_SWITCH:..."), no "result".
                # Once the adapter IS reached, submit_live_order() ALWAYS returns
                # reason="SENT" regardless of outcome — that shadowed the real
                # terminal result for every ENTRY_REJECTED_BY_ADAPTER line before this
                # fix (2026-07-21: 58 real broker rejections all logged as "CE:SENT;
                # PE:SENT"). Only in that reason=="SENT" case do we need `status` (the
                # actual persisted terminal status) + `result['reason']` (the adapter's
                # own detail, e.g. "BROKER_REJECT:InputException") instead.
                reason = r.get("reason")
                if reason and reason != "SENT":
                    return f"{r['leg']}:{reason}"
                status = r.get("status") or "UNKNOWN"
                detail = (r.get("result") or {}).get("reason")
                return f"{r['leg']}:{status}:{detail}" if detail else f"{r['leg']}:{status}"
            return self._result(False, "LIVE_SEND_BLOCKED",
                                "; ".join(_leg_summary(r) for r in results),
                                {"legs": results})
        if failed:
            # One leg acknowledged, the other failed → naked-leg risk → fail-closed
            # flatten+halt+alert on the accepted leg.
            return await self._partial_fail_closed(intent=intent, succeeded=accepted[0],
                                                   failed=failed[0])
        # Both legs acknowledged (broker-confirmed lifecycle: ACK now, fills via recon).
        # LIVE-24 (24C): BROKER_ACK (entry) / EXIT_ACK (exit) — both legs ACKNOWLEDGED.
        await self._emit(execution_id,
                         "EXIT_ACK" if str(intent).upper() == "EXIT" else "BROKER_ACK",
                         {"legs": [r.get("leg") for r in results]})
        return self._result(True, "", f"LIVE {intent} both legs acknowledged (broker-confirmed lifecycle)",
                            {"legs": results})

    async def _link_legs_to_trade(self, legs: list[dict[str, Any]], trade_id: str | None) -> None:
        """Join each acknowledged leg's live_orders row to its strategy trade so the
        order poller / fill bridge can reconcile fills → trade → P&L."""
        if not trade_id:
            return
        from db.live_models import set_live_order_trade_id
        for r in legs or []:
            loid = r.get("liveOrderId")
            if not loid:
                continue
            try:
                await set_live_order_trade_id(loid, trade_id)
            except Exception as exc:  # noqa: BLE001
                logger.warning("LIVE_LINK_ORDER_FAILED | order=%s | trade=%s | %s",
                               loid, trade_id, type(exc).__name__)

    def _mark_exit_pending(self, trade_id: str | None, reason: Any) -> None:
        """Stash the exit reason on the in-memory trade; the poller books the close
        (realized P&L from fills) when both exit legs FILL."""
        if not trade_id:
            return
        try:
            trade = next((t for t in self._runner.state.active_trades
                          if t.trade_id == trade_id), None)
            if trade is not None:
                trade._live_exit_pending = True
                trade._live_exit_reason = reason
        except Exception:  # noqa: BLE001 — marker only; never block the exit
            pass

    async def _flatten_after_trade_row_failure(self, *, intent: str,
                                               legs: list[dict[str, Any]], reason: Any,
                                               sync_fn: Any = None, submit_fn: Any = None,
                                               halt_fn: Any = None) -> Any:
        """Broker legs are live but the strategy trade row could not be persisted → a real
        broker position with no strategy tracking.

        CANCELLING IS NOT ENOUGH (2026-08-27 P0). Entry legs are MARKET orders and fill
        essentially instantly; a filled order cannot be cancelled, so the previous
        cancel-only handler could not have flattened anything even if it had run. The
        exposure has to be CLOSED, not called back.

        Per leg: verify the fill at the BROKER (never assume), then
          * filled_qty > 0            -> square off: reversed side, MARKET, exactly the
                                         filled quantity
          * filled_qty == 0           -> cancel (correct and harmless for a working order)
          * fill status UNKNOWN       -> CANCEL, never square off. Squaring off a position
                                         we may not hold would OPEN an opposite one, so a
                                         blind closing order is not a safe default. A cancel
                                         is harmless either way (no-op on a filled order),
                                         and the halt + reconciliation block below is the
                                         real containment for an unverifiable leg.
        Then halt LIVE and require reconciliation. Injection seams keep it fully offline
        in tests."""
        from app.services.live_execution_service import cancel_live_order
        squared: list[str] = []
        cancelled: list[str] = []
        failed: list[str] = []
        unresolved: list[str] = []   # fill status could not be verified at the broker

        for r in legs or []:
            order = dict(r.get("_order") or {})
            leg_name = r.get("leg") or order.get("leg") or "?"
            boid = (r.get("result") or {}).get("brokerOrderId") if isinstance(r.get("result"), dict) \
                else r.get("brokerOrderId")
            loid = r.get("liveOrderId") or order.get("live_order_id")

            filled: int | None = None
            try:
                summary = await (sync_fn or _default_sync_order)(loid) if loid else {}
                if isinstance(summary, dict) and summary.get("filled_qty") is not None:
                    filled = int(summary.get("filled_qty") or 0)
            except Exception:  # noqa: BLE001 — unverifiable; handled as the cancel case below
                filled = None

            # UNKNOWN (None) or provably unfilled (0) -> cancel, never trade blind.
            if filled is None or filled == 0:
                if filled is None:
                    unresolved.append(leg_name)
                if boid:
                    try:
                        await cancel_live_order(broker_order_id=str(boid),
                                                send_adapter=self._live_send_adapter)
                        cancelled.append(leg_name)
                    except Exception:  # noqa: BLE001 — flatten attempt must never raise
                        failed.append(leg_name)
                else:
                    failed.append(leg_name)
                continue

            qty = int(filled)
            if not qty or not order:
                failed.append(leg_name)
                continue
            rev = dict(order)
            rev["side"] = "BUY" if str(order.get("side", "")).upper() == "SELL" else "SELL"
            rev["order_type"] = "MARKET"
            rev["limit_price"] = None
            rev["market_protection"] = _MARKET_PROTECTION_AUTO
            rev["qty"] = qty
            rev["intent"] = "EXIT"
            rev["correlation_id"] = f"{order.get('correlation_id', 'FLATTEN')}_FLATTEN"
            try:
                res = await (submit_fn or self._submit_leg)(rev)
                (squared if res and res.get("sent") else failed).append(leg_name)
            except Exception:  # noqa: BLE001
                failed.append(leg_name)

        try:
            (halt_fn or _default_halt_live)(
                f"TRADE_ROW_FAILED:{intent}:{reason}")
        except Exception:  # noqa: BLE001 — halt is best-effort; the block below still stands
            logger.critical("LIVE_HALT_FAILED after trade-row failure — LIVE may still be armed")

        logger.critical(
            "LIVE_%s_TRADE_ROW_FAILED | reason=%s | action=SQUAREOFF/CANCEL+HALT | "
            "squaredOff=%s | cancelled=%s | unresolvedFills=%s | failed=%s | "
            "reconciliationRequired=True",
            intent, reason, squared, cancelled, unresolved, failed)
        return self._result(
            False, "LIVE_TRADE_ROW_FAILED",
            f"{intent} legs acknowledged but trade row creation failed — squared off + halted.",
            {"reconciliationRequired": True, "halted": True,
             "squaredOff": squared, "cancelled": cancelled,
             "unresolvedFills": unresolved, "flattenFailed": failed})

    async def _live_entry(self, **kwargs: Any) -> Any:
        """LIVE entry: (1) place the two real broker legs, (2) create the strategy
        trade row via the SAME persistence the PAPER path uses (execution-agnostic
        position tracking — identical trades-row shape), (3) join both live_orders to
        the trade so fills reconcile. The entry price is provisional (combined LTP)
        until the poller confirms fills and locks it to the broker average.

        LIVE-21 — ``is_forced_entry`` (popped in ``execute_entry``) is forwarded to the
        two-leg readiness gate only; it is NOT passed to the PAPER trade-row creation
        (paper_execution_adapter.open_strategy_trade) below, whose kwargs are unchanged.

        LIVE-24 — one ``execution_id`` is minted HERE (the primary, sanctioned
        generation point) and threaded through both legs, the trades row, and the
        timeline. 24A invariant: the trades row is created ONLY after BOTH broker legs
        are ACKNOWLEDGED (``leg_result.accepted``). 24D: a consistency validator runs
        after linking — DETECT-ONLY (the position is real and ACKed; never flattened
        on a mismatch)."""
        import uuid
        is_forced_entry = bool(kwargs.pop("is_forced_entry", False))
        # LIVE-24 (24B): execution identity — minted EXACTLY ONCE, before any leg.
        execution_id = uuid.uuid4().hex
        label = kwargs.get("label")
        is_long = bool(getattr(self._runner.strikes.get(label), "is_long", False))
        await self._emit(execution_id, "REQUESTED",
                         {"label": getattr(label, "value", str(label)),
                          "is_long": is_long, "forced": is_forced_entry})
        leg_result = await self._live_two_leg(
            label=label, is_long=is_long, intent="ENTRY", time_tag=kwargs.get("current_time"),
            is_forced_entry=is_forced_entry, execution_id=execution_id,
            # Opening Trade Mode: CE/PE opening entry places a single leg; STR/None
            # keeps the classic CE+PE pair. kwargs retains option_type for the
            # trade-row creation below (paper adapter stamps it on the trade).
            option_type=kwargs.get("option_type"))
        # 24A INVARIANT: no trades row, no position write, until BOTH legs ACKNOWLEDGED.
        if not getattr(leg_result, "accepted", False):
            return leg_result
        assert getattr(leg_result, "accepted", False), (
            "LIVE-24 invariant violated: trade-row creation reached without both "
            "legs ACKNOWLEDGED")
        # SAFETY INVARIANT (2026-08-27 P0): from here on the broker legs are ACKNOWLEDGED
        # and may already be FILLED. Every failure in this region — returned rejection OR
        # raised exception — must converge on the same recovery: verify fills, square off
        # what filled, halt LIVE, require reconciliation. There must never be a state where
        # the broker holds a position and TradeKit keeps trading without a local record.
        #
        # The `try` is what was missing. open_strategy_trade RAISED IntegrityError
        # ("UNIQUE constraint failed: trades.trade_id") on 2026-08-27; the exception flew
        # straight past the accepted-check below, so the flatten path never ran and a real
        # filled S3 straddle went untracked for 108 minutes. _stamp_trade_execution_id,
        # _emit, _link_legs_to_trade and _run_entry_validator are each internally guarded
        # and cannot raise — open_strategy_trade was the only unguarded call in the region.
        try:
            trade_result = await self._runner.paper_execution_adapter.open_strategy_trade(**kwargs)
        except Exception as exc:  # noqa: BLE001 — broker exposure exists; never propagate
            logger.critical(
                "LIVE_ENTRY_TRADE_ROW_EXCEPTION | %s: %s | broker legs are LIVE — "
                "entering flatten+halt", type(exc).__name__, exc)
            return await self._flatten_after_trade_row_failure(
                intent="ENTRY", legs=leg_result.raw.get("legs", []),
                reason=f"{type(exc).__name__}:{exc}")
        if not getattr(trade_result, "accepted", False):
            return await self._flatten_after_trade_row_failure(
                intent="ENTRY", legs=leg_result.raw.get("legs", []),
                reason=getattr(trade_result, "error_code", "TRADE_ROW_REJECTED"))
        # LIVE-24 (24B): stamp the execution_id onto the trades row (additive UPDATE,
        # off the frozen save_trade path). LIVE-24 (24C): TRADE_CREATED timeline event.
        trade_id = trade_result.order_id
        await self._stamp_trade_execution_id(trade_id, execution_id)
        await self._emit(execution_id, "TRADE_CREATED", {"trade_id": trade_id})
        await self._link_legs_to_trade(leg_result.raw.get("legs", []), trade_id)
        await self._emit(execution_id, "POSITION_OPEN", {"trade_id": trade_id})
        # LIVE-24 (24D): consistency validator — detect-only; surface but never flatten.
        await self._run_entry_validator(execution_id, trade_id, trade_result)
        return trade_result

    @staticmethod
    async def _stamp_trade_execution_id(trade_id: str | None, execution_id: str) -> None:
        if not trade_id:
            return
        try:
            from db.live_models import set_trade_execution_id
            await set_trade_execution_id(trade_id, execution_id)
        except Exception as exc:  # noqa: BLE001 — stamp is metadata, never blocks
            logger.warning("EXECUTION_ID_STAMP_FAILED | trade=%s | execution_id=%s | %s",
                           trade_id, execution_id, type(exc).__name__)

    async def _run_entry_validator(self, execution_id: str, trade_id: str | None,
                                   trade_result: Any) -> None:
        """LIVE-24 (24D) — run the post-ACK consistency validator. DETECT-ONLY: on a
        ConsistencyError we log + surface it in the returned result's raw, but do NOT
        flatten (the broker legs are ACKed and the trade row exists — a real position)."""
        try:
            from app.services.execution_consistency_validator import (
                ExecutionConsistencyValidator, ConsistencyError,
            )
            await ExecutionConsistencyValidator().validate_entry(execution_id, trade_id)
        except Exception as exc:  # noqa: BLE001
            name = type(exc).__name__
            logger.error("EXECUTION_CONSISTENCY_ERROR | execution_id=%s | trade=%s | %s: %s",
                         execution_id, trade_id, name, exc)
            try:
                raw = getattr(trade_result, "raw", None)
                if isinstance(raw, dict):
                    raw["consistencyError"] = str(exc)
                    raw["consistencyOk"] = False
            except Exception:  # noqa: BLE001
                pass

    async def _opened_qty_by_leg(self, trade_id: str | None, *,
                                 opening_side: str) -> dict[str, int]:
        """Actual opened quantity per leg (CE/PE) from this trade's ENTRY broker orders —
        broker-fill truth of what the position holds. The exit closes exactly this, so it
        can never be mis-sized by a lot-size change between entry and exit, nor by a
        trade-record vs order-qty divergence.

        Only the OPENING side is counted (BUY for a long, SELL for a short), so a retried
        exit whose opposite legs are already linked cannot inflate the count. Prefers
        filled_qty (real fill) and falls back to requested_qty. Returns {} when it cannot
        be determined — the caller then falls back to a resolved-lot_size recompute (and
        logs it), because trapping an open position is worse than an intraday recompute."""
        if not trade_id:
            return {}
        try:
            from db.live_models import get_live_orders_for_trade
            rows = await get_live_orders_for_trade(trade_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("EXIT_OPENED_QTY_LOOKUP_FAILED | trade=%s | %s",
                           trade_id, type(exc).__name__)
            return {}
        out: dict[str, int] = {}
        for r in rows:
            side = (r.get("transaction_type") or r.get("order_side") or "").upper()
            if side != opening_side:
                continue  # skip exit/opposite legs — count only what OPENED the position
            sym = (r.get("broker_symbol") or "").upper()
            leg = "CE" if sym.endswith("CE") else ("PE" if sym.endswith("PE") else None)
            if leg is None:
                continue
            qty = int(r.get("filled_qty") or 0) or int(r.get("requested_qty") or 0)
            if qty > 0:
                out[leg] = out.get(leg, 0) + qty
        return out

    async def _live_exit(self, **kwargs: Any) -> Any:
        """LIVE exit: two-leg opposite-side close (NOT a cancel). Place exit legs, link
        them to the trade, stash the exit reason. The position is NOT marked exited
        here — the order poller books the close with realized P&L computed from the
        actual broker fills when both exit legs FILL. Partial leg failure is
        fail-closed (flatten + halt + recon-required) inside _live_two_leg."""
        label = kwargs.get("label")
        trade_id = kwargs.get("trade_id")
        # LIVE-24 (24B): NEVER regenerate on exit — read the entry's execution_id back
        # from the trades row. Legacy (pre-LIVE-24) trades have NULL → proceed with
        # execution_id=None and log; do NOT fail the exit for legacy trades.
        execution_id = await self._read_trade_execution_id(trade_id)
        if trade_id and not execution_id:
            logger.info("EXECUTION_ID_MISSING_LEGACY | trade=%s — exit proceeds without "
                        "execution timeline", trade_id)
        await self._emit(execution_id, "EXIT_REQUESTED", {"trade_id": trade_id})
        entry_is_long = bool(getattr(self._runner.strikes.get(label), "is_long", False))
        # Close EXACTLY the opened quantity per leg (broker-fill truth), never a recompute
        # (see _build_live_legs). opening side = BUY for a long, SELL for a short.
        opening_side = "BUY" if entry_is_long else "SELL"
        exit_qty_by_leg = await self._opened_qty_by_leg(trade_id, opening_side=opening_side)
        # ── C6 Phase 3 — the exit leg set is PROVEN, never guessed ───────────────
        # Previously this read option_type off the in-memory active_trades entry and
        # fell back to OptionType.STR when the trade was not found. That fallback
        # could build a leg the position never opened: exit_qty_by_leg has no entry
        # for it, so the qty fell through to the config recompute
        # (EXIT_QTY_FALLBACK_RECOMPUTE) and a full-size marketable-LIMIT order was
        # sent for an instrument we did not hold. Exiting a SHORT that way opens a
        # new long; exiting a LONG opens a NAKED SHORT — engine-invisible either way,
        # with the phantom leg's fill silently inflating trade.exit_price in
        # live_fill_bridge._book_live_close.
        #
        # exit_qty_by_leg already carries the answer: it is built from THIS trade's
        # ENTRY rows in live_orders. The quantity was always taken from it ("close
        # exactly what was opened"); now the leg set is too, via the same authority
        # reconciliation uses. The trade row is only a fallback, and disagreement is
        # loud rather than silent.
        from app.strategy.position_shape import (
            EXIT_SRC_OVERRIDE, EXIT_SRC_TRADE_ROW, resolve_exit_leg_set,
        )
        _trades = getattr(getattr(self._runner, "state", None), "active_trades", None) or []
        _trade = next((t for t in _trades if t.trade_id == trade_id), None)
        leg_set, leg_src = resolve_exit_leg_set(
            opened_legs=exit_qty_by_leg,
            trade_option_type=getattr(_trade, "option_type", None))
        # An empty leg_set is NOT rejected here — it is carried into _live_two_leg and
        # refused there, AFTER the readiness gate, so readiness keeps its precedence as
        # the blocker an operator sees. Nothing is built or sent either way.
        if not leg_set:
            logger.error(
                "LIVE_EXIT_SHAPE_UNRESOLVED | trade=%s | label=%s — no ENTRY live_orders "
                "and no active-trade shape; the exit will be refused rather than guess "
                "a straddle.", trade_id, getattr(label, "value", label))
        elif leg_src == EXIT_SRC_OVERRIDE:
            logger.error(
                "LIVE_EXIT_SHAPE_DISAGREEMENT | trade=%s | brokerOrders=%s | tradeRow=%s "
                "— closing the legs actually opened at the broker",
                trade_id, sorted(exit_qty_by_leg),
                getattr(getattr(_trade, "option_type", None), "value", None))
        elif leg_src == EXIT_SRC_TRADE_ROW:
            logger.warning(
                "LIVE_EXIT_LEGS_FROM_TRADE_ROW | trade=%s | legs=%s — no ENTRY "
                "live_orders rows; leg set taken from the trade record",
                trade_id, list(leg_set))
        leg_result = await self._live_two_leg(label=label, is_long=entry_is_long,
                                              intent="EXIT", time_tag=kwargs.get("exit_time"),
                                              execution_id=execution_id,
                                              exit_qty_by_leg=exit_qty_by_leg,
                                              leg_set=leg_set)
        if not getattr(leg_result, "accepted", False):
            return leg_result
        await self._link_legs_to_trade(leg_result.raw.get("legs", []), trade_id)
        self._mark_exit_pending(trade_id, kwargs.get("exit_reason"))
        return leg_result

    @staticmethod
    async def _read_trade_execution_id(trade_id: str | None) -> str | None:
        if not trade_id:
            return None
        try:
            from db.live_models import get_trade_execution_id
            return await get_trade_execution_id(trade_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("EXECUTION_ID_READ_FAILED | trade=%s | %s",
                           trade_id, type(exc).__name__)
            return None
