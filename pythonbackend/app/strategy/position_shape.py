"""Position-shape classification for LIVE broker reconciliation (C6 Phase 2).

A strategy position has one of three shapes, decided at entry by
``openingTradeMode`` and recorded on the trade row as ``trades.option_type``:

    STR  -> CE + PE   (straddle; the only shape certified for LIVE today)
    CE   -> CE only   (openingTradeMode = CE_ONLY)
    PE   -> PE only   (openingTradeMode = PE_ONLY)

Reconciliation previously had no concept of this: ``live_reconciliation`` compares
broker net-qty per symbol against fills-derived local truth, which answers "does the
broker agree with our fills?" but NOT "is the broker holding the shape this trade was
supposed to open?". This module supplies exactly that missing comparison, and nothing
else.

DESIGN CONSTRAINTS (all load-bearing):

* PURE. No I/O, no DB, no broker, no imports from runner/execution. Mirrors the style
  of ``leg_pricing.py`` so it is unit-testable entirely offline.
* DETECT ONLY. This module classifies. It never repairs, never adopts, never flattens
  and never decides gating — callers map a verdict onto the existing severity/status
  vocabulary in ``live_reconciliation.py``.
* SIGN IS NOT OURS. Direction disagreement (local long vs broker short on the same
  symbol) is already owned by ``POSITION_SIGN_MISMATCH``. Duplicating it here would
  create two authorities for one fact, so ``classify_shape`` compares leg SETS and
  ABSOLUTE quantities only.
* FAIL CLOSED. Anything indeterminate is ``UNKNOWN``, which callers treat as blocking.
  Never guess a shape, and never fall back to config to invent one (see below).

WHY NOT CONFIG: ``opening_trade_mode`` is LEG-scoped (config.short/config.long), not
per-position, and applies ONLY to the ignore-logic opening entry — every signal entry in
the same session is STR regardless of it. Config is also mutable mid-session (per-strike
lots, commit bb888e4), so re-deriving an OPEN position's expected size from config would
fabricate a mismatch the moment an operator edits a lot override. The trade row is the
immutable contract; config is the NEXT trade's input.
"""

from __future__ import annotations

from dataclasses import dataclass, field

# ── Verdicts ────────────────────────────────────────────────────────────────
# These are mismatch TYPES, not a parallel status enum. Callers roll them up into the
# four persisted live_reconciliation_state statuses (CLEAN / RECONCILIATION_REQUIRED /
# BLOCKING_MISMATCH / MANUAL_INTERVENTION_REQUIRED) — no new status vocabulary exists.
SHAPE_CLEAN = "CLEAN"
SHAPE_MISSING_LEG = "MISSING_EXPECTED_LEG"
SHAPE_UNEXPECTED_LEG = "UNEXPECTED_LEG"
SHAPE_WRONG_SHAPE = "WRONG_POSITION_SHAPE"
SHAPE_QTY_MISMATCH = "QUANTITY_MISMATCH"
SHAPE_UNKNOWN = "UNKNOWN"

# MANUAL_INTERVENTION_REQUIRED is deliberately NOT produced here. It is the existing
# account-level status written when credentials are missing or a broker fetch fails
# (live_lifecycle_runtime.mark_block / mark_manual_intervention_required) — a transport
# fact, not a shape fact. Exported so callers can name it without a second import.
SHAPE_MANUAL_REQUIRED = "MANUAL_INTERVENTION_REQUIRED"

#: Verdicts that must block a new LIVE submit. Everything except CLEAN — including
#: UNKNOWN, which is the fail-closed case.
BLOCKING_SHAPE_VERDICTS = frozenset({
    SHAPE_MISSING_LEG,
    SHAPE_UNEXPECTED_LEG,
    SHAPE_WRONG_SHAPE,
    SHAPE_QTY_MISMATCH,
    SHAPE_UNKNOWN,
})

_VALID_LEGS = ("CE", "PE")
_SHAPE_TO_LEGS: dict[str, tuple[str, ...]] = {
    "STR": ("CE", "PE"),
    "CE": ("CE",),
    "PE": ("PE",),
}


@dataclass(frozen=True)
class ExpectedPosition:
    """What ONE open strategy trade should be holding at the broker.

    ``legs`` maps leg -> signed quantity (negative = short). A ``None`` quantity means
    "we could not establish what was actually opened" (no live_orders rows for the
    trade) and forces UNKNOWN — it is never replaced by a config recompute.
    """

    trade_id: str
    strike_label: str
    strategy_side: str          # "SHORT" | "LONG"
    option_type: str            # "STR" | "CE" | "PE"
    legs: dict[str, int | None] = field(default_factory=dict)
    symbols: dict[str, str] = field(default_factory=dict)   # leg -> broker tradingsymbol


@dataclass(frozen=True)
class ShapeVerdict:
    verdict: str
    expected: dict[str, int | None]
    observed: dict[str, int]
    detail: str
    trade_id: str = ""
    strategy_side: str = ""

    @property
    def is_blocking(self) -> bool:
        return self.verdict in BLOCKING_SHAPE_VERDICTS


def normalize_option_type(option_type: object) -> str:
    """Accept OptionType enum, its .value, or a raw string. Unrecognised -> ""."""
    raw = getattr(option_type, "value", option_type)
    if raw is None:
        return ""
    text = str(raw).strip().upper()
    # Tolerate the config-level spelling as well as the trade-row spelling, so a caller
    # holding either never has to translate. BOTH is the config word for a straddle.
    if text in ("BOTH", "STRADDLE"):
        return "STR"
    if text in ("CE_ONLY", "PE_ONLY"):
        return text[:2]
    return text if text in _SHAPE_TO_LEGS else ""


def legs_of_shape(option_type: object) -> tuple[str, ...]:
    """The leg SET for a shape: ``("CE","PE")`` | ``("CE",)`` | ``("PE",)``.

    ``()`` for an unrecognised shape — callers must treat that as UNKNOWN and fail
    closed, never as "assume a straddle". This is the single leg-selection authority:
    order building, exit resolution and reconciliation all route through it, so
    "which legs does this shape have" is answered in exactly one place.
    """
    shape = normalize_option_type(option_type)
    return _SHAPE_TO_LEGS[shape] if shape else ()


# Sources for an exit leg set, most authoritative first. Returned alongside the leg
# set so the caller can log WHY it is closing what it is closing.
EXIT_SRC_BROKER_ORDERS = "BROKER_ORDERS"
EXIT_SRC_TRADE_ROW = "TRADE_ROW"
EXIT_SRC_OVERRIDE = "BROKER_ORDERS_OVERRODE_TRADE_ROW"
EXIT_SRC_UNKNOWN = "UNKNOWN"


def resolve_exit_leg_set(
    *,
    opened_legs: object,
    trade_option_type: object,
) -> tuple[tuple[str, ...], str]:
    """Which legs an exit must close, and why. Returns ``(legs, source)``.

    Precedence — broker truth first, and NEVER invent a leg:

      1. ``opened_legs`` non-empty  -> exactly those legs        (BROKER_ORDERS)
      2. else shape resolvable      -> ``legs_of_shape(...)``    (TRADE_ROW)
      3. else                       -> ``()``                    (UNKNOWN — fail closed)

    When 1 and 2 are both available and DISAGREE, (1) wins and the source is
    ``BROKER_ORDERS_OVERRODE_TRADE_ROW`` so the caller can log the divergence loudly.

    WHY BROKER TRUTH WINS. ``opened_legs`` comes from this trade's own ENTRY rows in
    ``live_orders`` (``ExecutionService._opened_qty_by_leg``) — a record of what was
    actually sent and filled. ``trade_option_type`` is read from the in-memory
    ``state.active_trades`` list, which is rebuilt only on CRASH_RECOVERY. The exit
    path already trusted the former for QUANTITY ("close exactly what was opened") and
    then threw away its leg-set half, guessing the leg set from the latter and
    defaulting to a straddle when it was missing. That guess is how a CE_ONLY exit
    could submit a PE order that was never opened — a brand-new, engine-invisible
    position, and a NAKED SHORT when exiting a long. Deriving the leg set from the same
    proven source makes an exit's shape as trustworthy as its size.

    ``()`` does NOT trap a position: it is returned only when neither source can prove
    a position exists, i.e. there is nothing demonstrably open to close. Every case
    where something IS open resolves through branch 1 or 2, so the long-standing "an
    exit must always be possible" principle is preserved. The old fallback's error was
    choosing INVENTION over PROOF, not choosing to proceed.
    """
    opened = tuple(sorted(
        leg for leg in (opened_legs or ()) if leg in _VALID_LEGS
    ))
    from_trade = legs_of_shape(trade_option_type)

    if opened:
        if from_trade and tuple(sorted(from_trade)) != opened:
            return opened, EXIT_SRC_OVERRIDE
        return opened, EXIT_SRC_BROKER_ORDERS
    if from_trade:
        return tuple(sorted(from_trade)), EXIT_SRC_TRADE_ROW
    return (), EXIT_SRC_UNKNOWN


def expected_legs(option_type: object, signed_qty_per_leg: int | None) -> dict[str, int | None]:
    """Legs a position of this shape must hold, each at ``signed_qty_per_leg``.

    Returns ``{}`` for an unrecognised shape — the caller turns that into UNKNOWN.
    A ``None`` quantity is propagated, not defaulted.
    """
    shape = normalize_option_type(option_type)
    if not shape:
        return {}
    return {leg: signed_qty_per_leg for leg in _SHAPE_TO_LEGS[shape]}


def classify_shape(
    expected: dict[str, int | None],
    observed: dict[str, int],
    *,
    trade_id: str = "",
    strategy_side: str = "",
    observed_known: bool = True,
) -> ShapeVerdict:
    """Compare an expected leg map against the broker's observed leg map.

    ``observed`` holds only NON-ZERO broker legs — a flat leg must be absent, not 0, so
    that "broker closed this leg" reads as MISSING rather than a quantity difference.
    ``observed_known=False`` means the position book was never fetched; that is UNKNOWN,
    never "broker flat" (the exact conflation that made the retired Fyers chain unsafe).

    Precedence is deterministic, most severe first, and is asserted by the test matrix:
      1. indeterminate input                        -> UNKNOWN
      2. legs both missing AND unexpected           -> WRONG_POSITION_SHAPE
      3. an expected leg is absent                  -> MISSING_EXPECTED_LEG
      4. an unexpected leg is present               -> UNEXPECTED_LEG
      5. same legs, |qty| differs                   -> QUANTITY_MISMATCH
      6. otherwise                                  -> CLEAN
    """
    exp = dict(expected or {})
    obs = {k: v for k, v in (observed or {}).items() if v}

    def _v(verdict: str, detail: str) -> ShapeVerdict:
        return ShapeVerdict(verdict=verdict, expected=exp, observed=obs, detail=detail,
                            trade_id=trade_id, strategy_side=strategy_side)

    # 1 — indeterminate. Fail closed.
    if not observed_known:
        return _v(SHAPE_UNKNOWN, "broker position book not fetched")
    if not exp:
        return _v(SHAPE_UNKNOWN, "expected shape could not be established from the trade row")
    if any(leg not in _VALID_LEGS for leg in exp):
        return _v(SHAPE_UNKNOWN, f"unrecognised expected leg in {sorted(exp)}")
    unknown_qty = sorted(leg for leg, q in exp.items() if q is None)
    if unknown_qty:
        return _v(SHAPE_UNKNOWN,
                  f"expected quantity unknown for {unknown_qty} "
                  "(no live_orders rows for this trade; refusing to recompute from config)")

    missing = sorted(leg for leg in exp if leg not in obs)
    unexpected = sorted(leg for leg in obs if leg not in exp)

    # 2 — both directions wrong: the broker holds a different shape entirely.
    if missing and unexpected:
        return _v(SHAPE_WRONG_SHAPE,
                  f"expected {sorted(exp)} but broker holds {sorted(obs)} "
                  f"(missing {missing}, unexpected {unexpected})")
    # 3
    if missing:
        return _v(SHAPE_MISSING_LEG,
                  f"expected leg(s) {missing} absent at broker; held {sorted(obs) or 'nothing'}")
    # 4
    if unexpected:
        return _v(SHAPE_UNEXPECTED_LEG,
                  f"broker holds unexpected leg(s) {unexpected} for a "
                  f"{'/'.join(sorted(exp))} position")

    # 5 — same leg set; compare magnitude only (sign is POSITION_SIGN_MISMATCH's job).
    diffs = [f"{leg}: expected {abs(int(exp[leg] or 0))} vs broker {abs(int(obs[leg]))}"
             for leg in sorted(exp) if abs(int(exp[leg] or 0)) != abs(int(obs[leg]))]
    if diffs:
        return _v(SHAPE_QTY_MISMATCH, "; ".join(diffs))

    # 6
    return _v(SHAPE_CLEAN, f"shape and quantity agree on {sorted(exp)}")


def classify_position(
    position: ExpectedPosition,
    observed: dict[str, int],
    *,
    observed_known: bool = True,
) -> ShapeVerdict:
    """``classify_shape`` bound to an ExpectedPosition — the normal entry point."""
    return classify_shape(
        position.legs, observed,
        trade_id=position.trade_id, strategy_side=position.strategy_side,
        observed_known=observed_known,
    )


def demo() -> None:
    """Runnable self-check: the precedence ladder and the fail-closed cases."""
    # STR clean
    assert classify_shape({"CE": -390, "PE": -390},
                          {"CE": -390, "PE": -390}).verdict == SHAPE_CLEAN
    # CE_ONLY clean — the case the retired Fyers chain read as "broker flat"
    assert classify_shape(expected_legs("CE", -390), {"CE": -390}).verdict == SHAPE_CLEAN
    # missing / unexpected / wrong-shape
    assert classify_shape({"CE": -390, "PE": -390},
                          {"CE": -390}).verdict == SHAPE_MISSING_LEG
    assert classify_shape({"CE": -390},
                          {"CE": -390, "PE": -390}).verdict == SHAPE_UNEXPECTED_LEG
    assert classify_shape({"CE": -390}, {"PE": -390}).verdict == SHAPE_WRONG_SHAPE
    # quantity, sign-insensitive
    assert classify_shape({"CE": -390}, {"CE": -325}).verdict == SHAPE_QTY_MISMATCH
    assert classify_shape({"CE": -390}, {"CE": 390}).verdict == SHAPE_CLEAN, \
        "sign is POSITION_SIGN_MISMATCH's job, not ours"
    # fail-closed
    assert classify_shape({"CE": None}, {"CE": -390}).verdict == SHAPE_UNKNOWN
    assert classify_shape(expected_legs("XX", -390), {}).verdict == SHAPE_UNKNOWN
    assert classify_shape({"CE": -390}, {"CE": -390},
                          observed_known=False).verdict == SHAPE_UNKNOWN
    # a zero-qty broker leg is ABSENT, not a quantity difference
    assert classify_shape({"CE": -390, "PE": -390},
                          {"CE": -390, "PE": 0}).verdict == SHAPE_MISSING_LEG
    # precedence: missing + unexpected + qty all true -> WRONG_POSITION_SHAPE wins
    assert classify_shape({"CE": -390}, {"PE": -325}).verdict == SHAPE_WRONG_SHAPE
    # config spellings normalise
    assert normalize_option_type("BOTH") == "STR"
    assert normalize_option_type("CE_ONLY") == "CE"
    assert list(expected_legs("PE_ONLY", -65)) == ["PE"]

    # leg sets
    assert legs_of_shape("STR") == ("CE", "PE")
    assert legs_of_shape("CE_ONLY") == ("CE",)
    assert legs_of_shape("junk") == ()

    # exit leg-set resolution — broker truth wins, and a leg is never invented
    assert resolve_exit_leg_set(opened_legs={"CE": 390}, trade_option_type="CE") \
        == (("CE",), EXIT_SRC_BROKER_ORDERS)
    assert resolve_exit_leg_set(opened_legs={"CE": 390}, trade_option_type=None) \
        == (("CE",), EXIT_SRC_BROKER_ORDERS), "the phantom-leg regression"
    assert resolve_exit_leg_set(opened_legs={}, trade_option_type="PE") \
        == (("PE",), EXIT_SRC_TRADE_ROW)
    assert resolve_exit_leg_set(opened_legs={}, trade_option_type=None) \
        == ((), EXIT_SRC_UNKNOWN)
    assert resolve_exit_leg_set(opened_legs={"CE": 390}, trade_option_type="STR") \
        == (("CE",), EXIT_SRC_OVERRIDE)
    print("position_shape demo: OK")


if __name__ == "__main__":
    demo()
