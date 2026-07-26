"""LLM response contract + bounded-edit validator (PR-8 / M2) — design §2.2,
§12.6, §12.7.

This is the safety-critical review layer (execution plan PR-8's own stated
review focus). The LLM's authority is EXHAUSTIVE, not illustrative (design
§2.2): it may (1) lower confidence by at most one calibration-bin width,
(2) escalate to NO_TRADE — a ONE-WAY veto, never the reverse and never a
flip between UP/DOWN/FLAT, (3) re-rank the rules engine's OWN given strike
candidates (same set, reordered — never a new strike). Any response that
attempts anything else is rejected in full; the rules output publishes
alone, flagged `degraded=True` (design §4.2 point 4: "the validator rejects
out-of-bounds edits -> treated as LLM failure") AND `llm_disagreement=1`
(execution plan PR-8 AC — the LLM DID try to disagree, just invalidly; both
flags are independent and both apply).

Evidence claims (design §12.6: "validated against the pack values before
persisting") are checked individually — a single wrong citation drops just
that claim (logged), not the whole response; the bounded edits themselves
(confidence/veto/rerank) are validated independently of evidence quality.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ValidationError, field_validator

# "One band" = one 5-bin calibration-bin width (design §12.7: "simple 5-bin
# before [n>=60]" reliability over [0,1] -> each bin is 0.2 wide). Not
# numerically pinned elsewhere in the design doc — this is a documented,
# deliberate interpretation, not an invented number.
CONFIDENCE_BAND_WIDTH = 0.2
EVIDENCE_RELATIVE_TOLERANCE = 0.01  # 1% — a citation within this is "correct"


class LlmEvidenceClaim(BaseModel):
    metric: str
    claimedValue: float | str | None = None
    note: str | None = None


class LlmReviewResponse(BaseModel):
    """The strict JSON contract the LLM must return (design §12.2's example
    shape). Pydantic enforces TYPES only — bounds (confidence delta sign/
    magnitude, veto direction, strike-set membership) are enforced
    separately by `validate_bounded_edit`, because they depend on the rules
    engine's OWN output, which Pydantic alone can't see.

    `direction` is deliberately modeled (not omitted) even though the LLM has
    no sanctioned way to set it: with no field at all, Pydantic would
    silently DROP an attempted `{"direction": "DOWN"}` from the model
    entirely, and validate_bounded_edit would never see the attempt — no
    rejection, no llm_disagreement flag, the exact failure mode the AC names
    ("direction flip is rejected and logged llm_disagreement=1") would
    silently pass through undetected. Declaring the field makes the attempt
    visible so it can be explicitly rejected."""
    direction: str | None = None
    confidence_adjustment: float = 0.0
    veto_to_no_trade: bool = False
    strike_rerank: list[float] | None = None
    reasoning: str = ""
    evidence: list[LlmEvidenceClaim] = []
    risk_narrative: str = ""

    @field_validator("confidence_adjustment")
    @classmethod
    def _finite(cls, v: float) -> float:
        import math
        if not math.isfinite(v):
            raise ValueError("confidence_adjustment must be finite")
        return v


@dataclass(frozen=True)
class BoundedEditResult:
    accepted: bool
    rejected_reasons: tuple[str, ...]
    applied_confidence_raw: float | None
    applied_direction: str | None
    applied_strikes_json: list[dict[str, Any]] | None
    cleaned_evidence: list[dict[str, Any]]
    llm_disagreement: bool   # True iff the LLM attempted ANY edit (accepted or not)

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted, "rejectedReasons": list(self.rejected_reasons),
            "appliedConfidenceRaw": self.applied_confidence_raw,
            "appliedDirection": self.applied_direction,
            "appliedStrikesJson": self.applied_strikes_json,
            "cleanedEvidence": self.cleaned_evidence,
            "llmDisagreement": self.llm_disagreement,
        }


def parse_llm_response(raw_text: str) -> LlmReviewResponse | None:
    """Strict JSON parse + Pydantic validation. Returns None on ANY failure
    (garbage JSON, wrong types, non-finite numbers) — never raises; the
    caller treats None exactly like a call failure (design: 'garbage-JSON
    case' in the AC's mocked failure-mode list)."""
    import json
    try:
        raw = json.loads(raw_text)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(raw, dict):
        return None
    try:
        return LlmReviewResponse.model_validate(raw)
    except ValidationError:
        return None


def _clean_evidence(
    evidence: list[LlmEvidenceClaim], pack_flat: dict[str, Any],
) -> list[dict[str, Any]]:
    """Drop any claim whose value doesn't match the pack within tolerance —
    a mismatch is dropped silently from what's SHOWN, not a rejection of the
    whole response (design §12.6)."""
    cleaned: list[dict[str, Any]] = []
    for claim in evidence:
        actual = pack_flat.get(claim.metric)
        if actual is None:
            continue  # unknown metric — can't verify, don't show it
        if isinstance(claim.claimedValue, (int, float)) and isinstance(actual, (int, float)):
            if actual == 0:
                matches = claim.claimedValue == 0
            else:
                matches = abs(claim.claimedValue - actual) / abs(actual) <= EVIDENCE_RELATIVE_TOLERANCE
        else:
            matches = claim.claimedValue == actual
        if matches:
            cleaned.append({"metric": claim.metric, "claimedValue": claim.claimedValue, "note": claim.note})
    return cleaned


def validate_bounded_edit(
    response: LlmReviewResponse,
    rules_direction: str,
    rules_confidence_raw: float | None,
    rules_strikes_json: list[dict[str, Any]],
    pack_flat: dict[str, Any] | None = None,
) -> BoundedEditResult:
    """The safety-critical check. `rules_*` are the Decision Rules Engine's
    OWN output (design §2.2) — the only thing the LLM may bound-edit.
    ANY single out-of-bounds attempt rejects the ENTIRE edit (not a partial
    accept) — the rules output publishes as-is, per design §4.2 point 4."""
    reasons: list[str] = []
    attempted_edit = (
        response.confidence_adjustment != 0.0
        or response.veto_to_no_trade
        or response.strike_rerank is not None
        or response.direction is not None
    )

    # 1. Confidence: must be <= 0 (never a raise) and >= -CONFIDENCE_BAND_WIDTH.
    if response.confidence_adjustment > 0:
        reasons.append("CONFIDENCE_RAISE_NOT_ALLOWED")
    elif response.confidence_adjustment < -CONFIDENCE_BAND_WIDTH:
        reasons.append("CONFIDENCE_DROP_EXCEEDS_ONE_BAND")

    # 2. Direction: the LLM has no sanctioned channel to set direction at
    #    all — the ONLY direction-adjacent action it may take is escalating
    #    to NO_TRADE via `veto_to_no_trade` (handled below). Any explicit
    #    `direction` value that disagrees with the rules engine's own call
    #    (including a flip between UP/DOWN/FLAT, or setting NO_TRADE via
    #    this field instead of the veto flag) is rejected outright.
    if response.direction is not None and response.direction != rules_direction:
        reasons.append("DIRECTION_OVERRIDE_NOT_ALLOWED")

    # 3. Veto: only a valid action if the rules call was NOT already NO_TRADE
    #    (escalating NO_TRADE->NO_TRADE is a no-op, not a violation, but is
    #    also not a genuine "attempt" — harmless either way).
    #    There is no way to express "de-escalate" in this schema (no reverse
    #    field), so any veto_to_no_trade=True is inherently one-directional
    #    by construction — nothing further to check here.

    # 4. Strike rerank: must be a set-equal permutation of the given strikes.
    if response.strike_rerank is not None:
        given_strikes = {row.get("strike") for row in rules_strikes_json}
        proposed_strikes = set(response.strike_rerank)
        if proposed_strikes != given_strikes:
            reasons.append("STRIKE_RERANK_INTRODUCES_OR_DROPS_A_STRIKE")

    cleaned_evidence = _clean_evidence(response.evidence, pack_flat or {})

    if reasons:
        return BoundedEditResult(
            accepted=False, rejected_reasons=tuple(reasons),
            applied_confidence_raw=None, applied_direction=None,
            applied_strikes_json=None, cleaned_evidence=cleaned_evidence,
            llm_disagreement=True,  # an out-of-bounds ATTEMPT still counts as disagreement
        )

    applied_confidence_raw = rules_confidence_raw
    if applied_confidence_raw is not None and response.confidence_adjustment < 0:
        applied_confidence_raw = max(0.0, applied_confidence_raw + response.confidence_adjustment)

    applied_direction = "NO_TRADE" if response.veto_to_no_trade else rules_direction

    applied_strikes_json = rules_strikes_json
    if response.strike_rerank is not None:
        by_strike = {row["strike"]: row for row in rules_strikes_json}
        applied_strikes_json = [by_strike[s] for s in response.strike_rerank]

    return BoundedEditResult(
        accepted=True, rejected_reasons=(), applied_confidence_raw=applied_confidence_raw,
        applied_direction=applied_direction, applied_strikes_json=applied_strikes_json,
        cleaned_evidence=cleaned_evidence, llm_disagreement=attempted_edit,
    )
