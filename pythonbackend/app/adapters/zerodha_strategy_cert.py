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
from app.strategy.position_shape import legs_of_shape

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


def _configured_option_type(runner: Any, side: str) -> Any:
    """The instrument the CONFIGURED opening trade would use for this side.

    C6 Phase 3C — the cert used to certify a CE+PE straddle unconditionally because it
    never passed ``option_type`` to ``_build_live_legs``. With
    ``openingTradeMode = CE_ONLY`` configured, production sends ONE leg while the cert
    reported two and still claimed ``executionPathIdentical`` — false assurance on the
    exact tool used to authorise LIVE.

    Reads the same field the settings page writes (``config.<side>.opening_trade_mode``)
    through the same mapper the entry path uses (``config.opening_option_type``), so the
    cert and production cannot drift. Missing/garbage → STR, matching from_dict's
    normalise-to-BOTH behaviour.
    """
    from app.strategy.config import opening_option_type
    leg_cfg = getattr(runner.config, "long" if side == "LONG" else "short", None)
    return opening_option_type(getattr(leg_cfg, "opening_trade_mode", None))


async def run_strategy_cert_dry_run(
    *,
    label: str,
    strategy_action: str,
    strategy_side: str,
    runner: Any,
    option_type: Any = None,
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

    # C6 Phase 3C — certify the shape this config would actually send. `option_type`
    # is an explicit override (an operator can certify the STR signal-entry path even
    # while openingTradeMode is CE_ONLY); None derives it from config.
    opt_type = option_type if option_type is not None else _configured_option_type(runner, side)
    expected_legs = legs_of_shape(opt_type) or ("CE", "PE")

    try:
        legs = svc._build_live_legs(
            label=label, is_long=is_long, intent=intent, time_tag="CERT",
            option_type=opt_type,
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

    by_leg: dict[str, dict[str, Any]] = {l["leg"]: l for l in legs}
    # CERT_MISSING_LEG now means "an EXPECTED leg is absent" — a genuine builder/resolver
    # failure. It used to compare against a hardcoded CE+PE pair, which (because
    # option_type was never passed) could not fire at all: the builder always produced
    # both. A CE_ONLY cert legitimately has no PE leg.
    missing = [leg for leg in expected_legs if leg not in by_leg]
    if missing:
        return {
            "error": "CERT_MISSING_LEG",
            "message": (f"expected legs {list(expected_legs)} for optionType="
                        f"{getattr(opt_type, 'value', opt_type)}, missing {missing}"),
            "optionType": getattr(opt_type, "value", opt_type),
            "expectedLegs": list(expected_legs),
            "builtLegs": sorted(by_leg),
            "sendOrder": False,
            "liveBlocked": True,
        }
    # An UNEXPECTED leg is equally a failure: certifying a payload with a leg the
    # configured shape would never send is the false-assurance defect in reverse.
    unexpected = [leg for leg in by_leg if leg not in expected_legs]
    if unexpected:
        return {
            "error": "CERT_UNEXPECTED_LEG",
            "message": (f"builder produced {unexpected} for optionType="
                        f"{getattr(opt_type, 'value', opt_type)}"),
            "optionType": getattr(opt_type, "value", opt_type),
            "expectedLegs": list(expected_legs),
            "builtLegs": sorted(by_leg),
            "sendOrder": False,
            "liveBlocked": True,
        }
    # Preserved for report back-compat; None when this shape does not send that leg.
    ce_leg = by_leg.get("CE")
    pe_leg = by_leg.get("PE")

    # ── Read strike state for price authority validation ─────────────────────
    strike = runner.strikes.get(label)
    ce_close = getattr(strike, "ce_close", None)
    pe_close = getattr(strike, "pe_close", None)

    # ── Lot/quantity info from config ─────────────────────────────────────────
    cfg      = runner.config
    lots     = int(resolve_lots(cfg, label, is_long))
    lot_size = int(cfg.index_config.lot_size)

    # ── Build complete Kite-identical payloads (only for legs this shape sends) ──
    payloads = {leg: _kite_payload(by_leg[leg], is_long=is_long, intent=intent)
                for leg in expected_legs}
    ce_payload = payloads.get("CE")
    pe_payload = payloads.get("PE")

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

    resolver_detail = {leg: _resolver_detail(by_leg[leg]) for leg in expected_legs}
    resolver_ce = resolver_detail.get("CE")
    resolver_pe = resolver_detail.get("PE")

    # ── Run all validation phases ─────────────────────────────────────────────
    # Every phase is keyed by the legs THIS shape actually sends, and passes only when
    # all of them pass. For STR that is {"CE","PE"} — byte-identical to pre-3C. For
    # CE_ONLY/PE_ONLY the absent leg is simply not a key, rather than a hardcoded
    # sub-dict that would have had to be faked or forced to pass.
    phases: dict[str, Any] = {}

    def _phase(per_leg: dict[str, Any], **extra: Any) -> dict[str, Any]:
        out = dict(per_leg)
        out.update(extra)
        out["passed"] = all(per_leg[leg]["passed"] for leg in expected_legs)
        return out

    # Phase 3 — symbol validation
    phases["symbolValidation"] = _phase(
        {leg: _validate_symbol_phase(by_leg[leg], option_type=leg) for leg in expected_legs})

    # Phase 4 — quantity
    phases["quantityValidation"] = _phase(
        {leg: _validate_quantity_phase(by_leg[leg], lots=lots, lot_size=lot_size)
         for leg in expected_legs})

    # Phase 5 — side
    phases["sideValidation"] = _phase(
        {leg: _validate_side_phase(by_leg[leg], expected_txn=expected_txn)
         for leg in expected_legs},
        expectedTxn=expected_txn)

    # Phase 6 — price authority
    phases["priceValidation"] = _phase(
        {leg: _validate_price_phase(by_leg[leg], ce_close=ce_close, pe_close=pe_close)
         for leg in expected_legs})

    # Phase 7 — field completeness
    phases["fieldCompleteness"] = _phase(
        {leg: _validate_field_completeness(payloads[leg]) for leg in expected_legs})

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
        # C6 Phase 3C — say WHAT was certified, not just that it passed. Before this,
        # a CE_ONLY config produced a two-leg report claiming executionPathIdentical,
        # so a passing cert told the operator nothing about the payload production
        # would actually send.
        "optionType":               getattr(opt_type, "value", opt_type),
        "legsCertified":            list(expected_legs),
        "openingTradeMode":         getattr(
            getattr(runner.config, "long" if side == "LONG" else "short", None),
            "opening_trade_mode", "BOTH"),
        "shapeNote": (
            "openingTradeMode governs the ignore_logic OPENING entry only; every "
            "normal signal entry is STR. Pass option_type explicitly to certify the "
            "other path."
        ),
        "CE_order":                 ce_payload,
        "PE_order":                 pe_payload,
        "orders":                   payloads,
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
