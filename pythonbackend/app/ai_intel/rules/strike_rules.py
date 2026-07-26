"""Strike candidate ranking (PR-7 / M2): top-3 via ladder roles vs expected
move — design §2.2, §4.2.

Reuses the EXISTING S1-S5 ladder math verbatim (`app.routes.auto_strike_routes`
`_ladder_offsets` — guarantees AI strike roles match the Strike Selection
Master's own convention, design §2.2 reuse table). This module NEVER
introduces a strike outside that 5-strike ladder — it only re-ranks which of
the 5 are the best-fit candidates for the predicted direction + expected
move, matching the output contract's "ranked strikes with role labels
matching the existing S1-S5 / ITM2..OTM2 ladder convention, each with
rationale" (design §4.2).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.routes.auto_strike_routes import _LABELS, _ROLES, _ladder_offsets


@dataclass(frozen=True)
class StrikeCandidate:
    label: str      # "S1".."S5"
    role: str       # "ITM2".."OTM2"
    strike: float
    offset: float   # points from ATM
    rationale: str

    def to_dict(self) -> dict[str, Any]:
        return {"label": self.label, "role": self.role, "strike": self.strike,
                "offset": self.offset, "rationale": self.rationale}


def build_full_ladder(atm_strike: float) -> list[dict[str, Any]]:
    """The complete, unranked S1-S5 ladder — same strikes the Strike
    Selection Master itself would compute for this ATM."""
    offsets = _ladder_offsets(int(atm_strike))
    return [
        {"label": label, "role": role, "strike": atm_strike + offset, "offset": offset}
        for label, role, offset in zip(_LABELS, _ROLES, offsets)
    ]


def _rationale(rank: int, direction: str) -> str:
    if direction not in ("UP", "DOWN"):
        return "ATM-anchored — no directional call to bias the ladder toward"
    if rank == 0:
        return f"closest ladder strike to the {direction.lower()}-expected-move target"
    return f"#{rank + 1} closest ladder strike to the {direction.lower()}-expected-move target"


def rank_strike_candidates(
    atm_strike: float,
    direction: str,
    expected_move_pts: float | None = None,
    top_n: int = 3,
) -> list[StrikeCandidate]:
    """Rank the EXISTING ladder by fit to the predicted direction + expected
    move. FLAT/NO_TRADE (or a missing expected move) favors strikes closest
    to ATM — the neutral, max-theta position. UP targets ATM + expected
    move; DOWN targets ATM - expected move; ranking is by |offset -
    target_offset| ascending, so the ladder strike nearest the expected
    destination price comes first."""
    ladder = build_full_ladder(atm_strike)

    if direction in ("UP", "DOWN") and expected_move_pts:
        target_offset = expected_move_pts if direction == "UP" else -expected_move_pts
    else:
        target_offset = 0.0

    ranked = sorted(ladder, key=lambda s: abs(s["offset"] - target_offset))
    top = ranked[:top_n]
    return [
        StrikeCandidate(
            label=s["label"], role=s["role"], strike=s["strike"], offset=s["offset"],
            rationale=_rationale(rank, direction),
        )
        for rank, s in enumerate(top)
    ]
