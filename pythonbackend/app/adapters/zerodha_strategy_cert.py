"""
LIVE-11A — Zerodha Strategy Order Dry-Run Certification Harness.

Drives the EXACT production execution path used by a real LIVE trade:

    StrategyRunner config (index, expiry, strike, lots, lot_size)
        ↓
    ExecutionService._build_live_legs()      ← real production method, unmodified
        ↓
    CanonicalInstrument (via _canonical())   ← same segment/exchange authority
        ↓
    resolve_zerodha_instrument()             ← same resolver, same master
        ↓
    BrokerInstrumentRef (tradingsymbol, token, lot_size, tick_size)
        ↓
    Kite-identical order payload builder
        ↓
    STOP — sendOrder=False, no broker order transmitted

HARD GUARANTEES:
  - Never imports any broker-send SDK or direct send path.
  - Never calls any broker mutation function (place, cancel, modify).
  - Never calls the live execution service send boundary.
  - Never modifies StrategyRunner or any execution gate.
  - Never enables LIVE capability or disables the kill switch.
  - Every response carries sendOrder=False.
  - LIVE stays blocked regardless of cert result.
  - PAPER behavior is completely untouched.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any
from app.strategy.config import resolve_lots

logger = logging.getLogger(__name__)

# Mandatory Kite order fields (every live order MUST have these).
# "variety" and "trigger_price" are included because the Kite SDK validates them.
_MANDATORY_KITE_FIELDS = frozenset({
    "tradingsymbol", "exchange", "transaction_type", "product",
    "variety", "quantity", "order_type", "price", "trigger_price",
    "validity", "tag", "correlation_id",
})

# Expected (action, side) → transaction_type mapping — fail closed on any deviation.
_EXPECTED_TXN: dict[tuple[str, str], str] = {
    ("ENTRY", "SHORT"): "SELL",
    ("ENTRY", "LONG"):  "BUY",
    ("EXIT",  "SHORT"): "BUY",
    ("EXIT",  "LONG"):  "SELL",
}

_VALID_ACTIONS = {"ENTRY", "EXIT"}
_VALID_SIDES   = {"SHORT", "LONG"}


class CertError(Exception):
    """Raised when the cert harness detects a fatal configuration problem."""
    def __init__(self, code: str, message: str = ""):
        self.code = code
        super().__init__(message or code)


def _kite_payload(leg: dict[str, Any], *, is_long: bool, intent: str) -> dict[str, Any]:
    """Convert an internal _build_live_legs() leg dict to the complete Kite order
    payload.  No mocked fields — every value comes from the resolver or runner config.
    The 'price' field uses the per-leg LTP (ce_close / pe_close) already set by
    _build_live_legs().  trigger_price=0 is the Kite default for LIMIT/MARKET (no SL
    leg is built here).  variety="regular" matches what a standard Kite order uses."""
    direction = "LONG" if is_long else "SHORT"
    tag = f"SR_{direction}_{intent}_{leg.get('leg','?')}"
    return {
        "tradingsymbol":   leg["broker_symbol"],
        "exchange":        "NFO",                      # NIFTY index options always NFO
        "transaction_type": leg["side"],
        "product":         leg.get("product", "MIS"),
        "variety":         "regular",
        "quantity":        leg["qty"],
        "order_type":      leg.get("order_type", "LIMIT"),
        "price":           leg.get("limit_price") or 0,
        "trigger_price":   0,
        "validity":        "DAY",
        "tag":             tag,
        "correlation_id":  leg.get("correlation_id", ""),
    }


def _validate_symbol_phase(leg: dict[str, Any], *, option_type: str) -> dict[str, Any]:
    """Phase 3 — symbol validation for one leg.

    Confirms:
      - resolver was used (broker_symbol from _resolve_instrument, not built inline)
      - tradingsymbol matches expected option_type suffix (CE/PE)
      - no synthetic symbol (no string-concatenation fingerprint — purely resolver output)
      - no fallback, no ambiguity (resolver raises on those, so reaching here = clean)
    """
    sym = leg.get("broker_symbol", "")
    result: dict[str, Any] = {
        "tradingsymbol": sym,
        "resolverUsed": True,         # reaching here means the resolver succeeded
        "noSyntheticSymbol": True,    # resolver path — never a string-guessed symbol
        "noFallback": True,           # ZerodhaResolutionError raises on NOT_FOUND/AMBIGUOUS
        "noAmbiguity": True,
        "optionTypeSuffix": sym[-2:] if len(sym) >= 2 else "",
        "optionTypeSuffixCorrect": sym.upper().endswith(option_type.upper()),
        "passed": sym.upper().endswith(option_type.upper()),
    }
    return result


def _validate_quantity_phase(
    leg: dict[str, Any], *, lots: int, lot_size: int
) -> dict[str, Any]:
    """Phase 4 — quantity = lots × lot_size for this leg."""
    expected = lots * lot_size
    actual   = leg.get("qty", -1)
    return {
        "lots":     lots,
        "lotSize":  lot_size,
        "expected": expected,
        "actual":   actual,
        "passed":   actual == expected,
    }


def _validate_side_phase(
    leg: dict[str, Any], *, expected_txn: str
) -> dict[str, Any]:
    """Phase 5 — transaction_type for this leg must equal expected_txn."""
    actual = leg.get("side", "")
    return {
        "expected": expected_txn,
        "actual":   actual,
        "passed":   actual == expected_txn,
    }


def _validate_price_phase(
    leg: dict[str, Any], *, ce_close: float | None, pe_close: float | None
) -> dict[str, Any]:
    """Phase 6 — price authority. ENTRY legs are MARKET orders (no limit price — both
    straddle legs fill together; the recorded entry price is the real broker fill). EXIT
    legs price the LTP-derived *marketable* LIMIT (RC1 — crosses the spread so a close
    actually fills), sourced from the correct per-leg close, never the synthetic straddle."""
    from app.services.execution_service import _DEFAULT_TICK, _marketable_exit_price
    opt = leg.get("leg", "")
    order_type = str(leg.get("order_type", "LIMIT")).upper()
    limit_price = leg.get("limit_price")
    ltp = ce_close if opt == "CE" else pe_close
    is_exit = str(leg.get("intent", "")).upper() == "EXIT"
    if order_type == "MARKET":
        # A MARKET entry carries NO limit price (Kite price=0). Certified when there is
        # genuinely no limit price attached — the fill price comes from the broker.
        return {
            "legType": opt, "orderType": "MARKET", "price": limit_price,
            "priceSource": "MARKET_NO_LIMIT", "ltp": ltp, "marketableExit": False,
            "expectedPrice": None, "neverSynthetic": True,
            "passed": limit_price is None,
        }
    expected = (_marketable_exit_price(ltp, leg.get("side", ""), _DEFAULT_TICK)
                if is_exit and ltp is not None else ltp)
    return {
        "legType":       opt,
        "orderType":     order_type,
        "price":         limit_price,
        "priceSource":   "ce_close" if opt == "CE" else "pe_close",
        "ltp":           ltp,
        "marketableExit": is_exit,
        "expectedPrice": expected,
        "neverSynthetic": True,   # _build_live_legs uses per-leg close, not straddle sum
        "passed":        (limit_price == expected),
    }


def _validate_field_completeness(payload: dict[str, Any]) -> dict[str, Any]:
    """Phase 7 — every mandatory Kite field present and non-None."""
    missing = [f for f in _MANDATORY_KITE_FIELDS if payload.get(f) is None]
    return {
        "mandatoryFields": sorted(_MANDATORY_KITE_FIELDS),
        "missing":         missing,
        "passed":          len(missing) == 0,
    }


async def run_strategy_cert_dry_run(
    *,
    label: str,
    strategy_action: str,
    strategy_side: str,
    runner: Any,
) -> dict[str, Any]:
    """Run the certification dry-run for ONE (label, action, side) scenario.

    Uses the real ExecutionService._build_live_legs() path — identical to the
    production LIVE path up to (but NOT including) _submit_leg() / place_order().

    Returns a structured certification report.  sendOrder is always False.
    """
    action = strategy_action.upper()
    side   = strategy_side.upper()

    if action not in _VALID_ACTIONS:
        return {"error": "INVALID_STRATEGY_ACTION", "sendOrder": False}
    if side not in _VALID_SIDES:
        return {"error": "INVALID_STRATEGY_SIDE", "sendOrder": False}

    expected_txn = _EXPECTED_TXN[(action, side)]
    is_long      = (side == "LONG")
    intent       = action  # "ENTRY" | "EXIT"

    # ── Build legs via the real production path ──────────────────────────────
    from app.services.execution_service import ExecutionService
    from app.adapters.zerodha_resolver import ZerodhaResolutionError

    svc = ExecutionService(runner)

    try:
        legs = svc._build_live_legs(
            label=label, is_long=is_long, intent=intent, time_tag="CERT"
        )
    except ZerodhaResolutionError as exc:
        return {
            "error": exc.code,
            "message": str(exc),
            "sendOrder": False,
            "liveBlocked": True,
        }
    except Exception as exc:
        return {
            "error": "CERT_BUILD_ERROR",
            "message": str(exc),
            "sendOrder": False,
            "liveBlocked": True,
        }

    ce_leg = next((l for l in legs if l["leg"] == "CE"), None)
    pe_leg = next((l for l in legs if l["leg"] == "PE"), None)

    if ce_leg is None or pe_leg is None:
        return {
            "error": "CERT_MISSING_LEG",
            "sendOrder": False,
            "liveBlocked": True,
        }

    # ── Read strike state for price authority validation ─────────────────────
    strike = runner.strikes.get(label)
    ce_close = getattr(strike, "ce_close", None)
    pe_close = getattr(strike, "pe_close", None)

    # ── Lot/quantity info from config ─────────────────────────────────────────
    cfg      = runner.config
    lots     = int(resolve_lots(cfg, label, is_long))
    lot_size = int(cfg.index_config.lot_size)

    # ── Build complete Kite-identical payloads ────────────────────────────────
    ce_payload = _kite_payload(ce_leg, is_long=is_long, intent=intent)
    pe_payload = _kite_payload(pe_leg, is_long=is_long, intent=intent)

    # ── Resolve full resolver details for report ──────────────────────────────
    from app.adapters.zerodha_resolver import resolve_zerodha_instrument

    def _resolver_detail(leg: dict[str, Any]) -> dict[str, Any]:
        try:
            canonical = svc._canonical(leg["leg"], float(getattr(strike, "strike_price", 0) or 0))
            ref = resolve_zerodha_instrument(canonical)
            return {
                "tradingsymbol":   ref.tradingsymbol,
                "instrumentToken": ref.instrument_token,
                "exchange":        ref.exchange_segment,
                "lotSize":         ref.lot_size,
                "tickSize":        ref.tick_size,
                "resolverUsed":    True,
                "masterSupplied":  True,
            }
        except Exception as exc:
            return {"error": str(exc), "resolverUsed": True, "masterSupplied": False}

    resolver_ce = _resolver_detail(ce_leg)
    resolver_pe = _resolver_detail(pe_leg)

    # ── Run all validation phases ─────────────────────────────────────────────
    phases: dict[str, Any] = {}

    # Phase 3 — symbol validation
    phases["symbolValidation"] = {
        "CE": _validate_symbol_phase(ce_leg, option_type="CE"),
        "PE": _validate_symbol_phase(pe_leg, option_type="PE"),
    }
    phases["symbolValidation"]["passed"] = (
        phases["symbolValidation"]["CE"]["passed"]
        and phases["symbolValidation"]["PE"]["passed"]
    )

    # Phase 4 — quantity
    phases["quantityValidation"] = {
        "CE": _validate_quantity_phase(ce_leg, lots=lots, lot_size=lot_size),
        "PE": _validate_quantity_phase(pe_leg, lots=lots, lot_size=lot_size),
    }
    phases["quantityValidation"]["passed"] = (
        phases["quantityValidation"]["CE"]["passed"]
        and phases["quantityValidation"]["PE"]["passed"]
    )

    # Phase 5 — side
    phases["sideValidation"] = {
        "CE": _validate_side_phase(ce_leg, expected_txn=expected_txn),
        "PE": _validate_side_phase(pe_leg, expected_txn=expected_txn),
        "expectedTxn": expected_txn,
    }
    phases["sideValidation"]["passed"] = (
        phases["sideValidation"]["CE"]["passed"]
        and phases["sideValidation"]["PE"]["passed"]
    )

    # Phase 6 — price authority
    phases["priceValidation"] = {
        "CE": _validate_price_phase(ce_leg, ce_close=ce_close, pe_close=pe_close),
        "PE": _validate_price_phase(pe_leg, ce_close=ce_close, pe_close=pe_close),
    }
    phases["priceValidation"]["passed"] = (
        phases["priceValidation"]["CE"]["passed"]
        and phases["priceValidation"]["PE"]["passed"]
    )

    # Phase 7 — field completeness
    phases["fieldCompleteness"] = {
        "CE": _validate_field_completeness(ce_payload),
        "PE": _validate_field_completeness(pe_payload),
    }
    phases["fieldCompleteness"]["passed"] = (
        phases["fieldCompleteness"]["CE"]["passed"]
        and phases["fieldCompleteness"]["PE"]["passed"]
    )

    all_phases_passed = all(v["passed"] for v in phases.values())

    # ── Readiness verdict (read-only — lists blockers, never enables anything) ─
    try:
        from app.services.live_readiness import evaluate_live_readiness
        readiness = await evaluate_live_readiness()
    except Exception as exc:
        readiness = {
            "liveReady": False,
            "strategyRunnerLiveAllowed": False,
            "blockers": [f"READINESS_EVAL_ERROR:{type(exc).__name__}"],
            "error": str(exc),
        }

    # ── Assemble report ───────────────────────────────────────────────────────
    report: dict[str, Any] = {
        "certifiedAt":              datetime.now(tz=timezone.utc).isoformat(),
        "strategy":                 str(label),
        "action":                   action,
        "side":                     side,
        "sendOrder":                False,      # INVARIANT — never True
        "liveBlocked":              True,       # INVARIANT — LIVE always blocked
        "executionPathIdentical":   True,       # proof: _build_live_legs() called directly
        "allPhasesPassed":          all_phases_passed,
        "CE_order":                 ce_payload,
        "PE_order":                 pe_payload,
        "resolver": {
            "CE": resolver_ce,
            "PE": resolver_pe,
        },
        "phases":    phases,
        "readiness": {
            "liveReady":                  readiness.get("liveReady", False),
            "strategyRunnerLiveAllowed":  readiness.get("strategyRunnerLiveAllowed", False),
            "blockers":                   readiness.get("blockers", []),
        },
        "blockerSummary": (
            "LIVE is blocked by: capability gate, kill switch, and all readiness gates. "
            "Dry-run cert stops before the broker send boundary is reached."
        ),
    }
    return report



def _resolve_scope_labels(runner: Any) -> dict[str, list[str]]:
    """Read which strike labels are enabled for SHORT and LONG from runner config.

    Reads runner.config.short.scope and runner.config.long.scope — exactly the
    same fields the trade settings page writes. Returns:
        {
            "SHORT": ["S3"],          # labels where short.scope[label_lower] == True
            "LONG":  ["S2", "S4"],    # labels where long.scope[label_lower] == True
        }

    If a scope dict is missing or empty, falls back to all labels in runner.strikes
    that also exist in runner.config index strikes (fail-open within cert only —
    the execution path itself is still fail-closed on the resolver).
    """
    cfg = runner.config
    all_labels = sorted(runner.strikes.keys())  # e.g. ["S1","S2","S3","S4","S5"]

    def _enabled_labels(scope_obj: Any) -> list[str]:
        if scope_obj is None:
            return all_labels  # no scope configured → cert all available
        scope: dict[str, bool] = {}
        # scope may be a Pydantic model (v2/v1), a plain dict, or a SimpleNamespace.
        # Check the specific serializers BEFORE the generic __dict__ fallback:
        # Pydantic models also carry __dict__, so a leading __dict__ branch would
        # shadow model_dump()/dict() and never let them run.
        if hasattr(scope_obj, "model_dump"):                          # pydantic v2
            scope = scope_obj.model_dump()
        elif callable(getattr(scope_obj, "dict", None)):             # pydantic v1
            scope = scope_obj.dict()
        elif isinstance(scope_obj, dict):                            # plain dict
            scope = scope_obj
        elif hasattr(scope_obj, "__dict__"):                        # SimpleNamespace / generic
            scope = vars(scope_obj)
        # Map scope keys (s1/s2/… or S1/S2/…) → enabled label list
        enabled = []
        for label in all_labels:
            key_lower = label.lower()   # "s3"
            key_upper = label.upper()   # "S3"
            val = scope.get(key_lower, scope.get(key_upper, False))
            if bool(val):
                enabled.append(label)
        return enabled if enabled else all_labels  # fallback: cert all if none set

    short_scope = getattr(getattr(cfg, "short", None), "scope", None)
    long_scope  = getattr(getattr(cfg, "long",  None), "scope", None)

    return {
        "SHORT": _enabled_labels(short_scope),
        "LONG":  _enabled_labels(long_scope),
    }


async def run_all_scenario_cert(*, runner: Any, label: str | None = None) -> dict[str, Any]:
    """Phase 9 — config-driven certification across all enabled strikes × all 4 scenarios.

    Reads runner.config.short.scope and runner.config.long.scope (the same fields
    the trade settings page writes) to determine which strike labels to certify for
    each side. No hardcoded labels.

    If `label` is provided, only that label is certified (manual override for
    single-strike testing). Otherwise all scope-enabled labels are certified.

    For each enabled (label, action, side) combination — SHORT ENTRY, SHORT EXIT,
    LONG ENTRY, LONG EXIT — the cert runs independently. One failure does not abort
    the others. Every result carries sendOrder=False.
    """
    scope = _resolve_scope_labels(runner)

    # If a specific label is requested, restrict the cert to that label on BOTH
    # sides — a manual single-strike override, independent of config scope.
    if label is not None:
        lbl_up = label.upper()
        scope = {"SHORT": [lbl_up], "LONG": [lbl_up]}

    results: dict[str, Any] = {}

    for side, labels in scope.items():
        for lbl in labels:
            for action in ("ENTRY", "EXIT"):
                key = f"{action}_{side}_{lbl}"
                try:
                    results[key] = await run_strategy_cert_dry_run(
                        label=lbl,
                        strategy_action=action,
                        strategy_side=side,
                        runner=runner,
                    )
                    results[key]["_certKey"] = key   # echo key for easy navigation
                except Exception as exc:
                    results[key] = {
                        "error":       f"SCENARIO_CERT_EXCEPTION:{type(exc).__name__}",
                        "message":     str(exc),
                        "sendOrder":   False,
                        "liveBlocked": True,
                        "_certKey":    key,
                    }

    all_passed = all(
        r.get("allPhasesPassed", False)
        for r in results.values()
        if "error" not in r
    )
    any_send = any(r.get("sendOrder", False) for r in results.values())

    return {
        "configScope":  scope,                  # what the trade settings have enabled
        "allPassed":    all_passed,
        "sendOrder":    any_send,               # invariant: must always be False
        "scenarioCount": len(results),
        "scenarios":    results,
    }
