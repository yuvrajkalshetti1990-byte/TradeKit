"""Bounded-authority LLM review client (PR-8 / M2, provider-pluggable in
PR-14) — design §2.2, §12.

Provider-agnostic: the active provider (ANTHROPIC | OPENAI | GEMINI | OLLAMA)
is a settings value, and every provider is reached through
app/ai_intel/llm/providers.py over plain HTTP. If the SELECTED provider has
no credential configured, `is_llm_available()` returns False and `review()`
returns a degraded, rules-only outcome immediately — no exception, no crash.
The same happens when the master kill switch is off or the circuit breaker
(PR-3, design §12.8) is open — all three gates degrade identically.

Failure handling (design §12.8): 20 s timeout -> one trimmed retry (a
smaller "core pack", not the full context — design §12.4) -> on continued
failure, publish the rules output as-is with template text, `degraded=True`.
Every call outcome (success/timeout/error) is recorded via
app.ai_intel.safety.record_llm_result — 3 consecutive INFRASTRUCTURE
failures (timeout/exception/unparseable JSON) opens the circuit. An
out-of-bounds edit is a different failure mode (see schemas.py) and does
NOT count against the circuit breaker — the network worked; the model's
opinion was simply rejected.

The actual network call is isolated in `_call_llm_api` specifically so tests
can monkeypatch that ONE function and never perform a real API call, for any
provider (PR-8's AC).
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.ai_intel.llm.schemas import (
    BoundedEditResult,
    parse_llm_response,
    validate_bounded_edit,
)

logger = logging.getLogger(__name__)

CALL_TIMEOUT_SECONDS = 20.0
RETRY_TIMEOUT_SECONDS = 12.0   # trimmed retry — shorter, per design §12.4

_PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"

# Core-pack trim for the retry path (design §12.4: "trims to a 'core pack'
# (direction-critical features only) to cut latency ~40%"). Kept minimal and
# explicit rather than a generic truncation — dropping fields is a decision,
# not an accident.
_CORE_PACK_KEYS = ("indexName", "tradingDate", "chain", "regime", "window")


def is_llm_available() -> bool:
    """The selected provider is configured AND the master kill switch is on
    AND the circuit breaker is closed. Any one absent -> rules-only mode.

    (The old fourth gate, "the Anthropic SDK imported", is gone: providers
    now speak plain HTTP via httpx, a first-class dependency — so there is no
    optional SDK left to be missing. The credential gate below is the real
    equivalent and covers every provider.)"""
    from app.services.ai_settings import load_settings
    from app.ai_intel import safety
    from app.ai_intel.llm import providers

    if not providers.is_provider_configured(load_settings().get("llmProvider")):
        return False
    if not safety.is_master_enabled():
        return False
    if safety.is_circuit_open():
        return False
    return True


def _load_prompt(prompt_version: str) -> str:
    """`prompt_version` like 'p1@v1' -> file `p1_v1.md`."""
    name, version = prompt_version.split("@")
    path = _PROMPTS_DIR / f"{name}_{version}.md"
    return path.read_text(encoding="utf-8")


def _trim_pack_summary(pack_summary: dict[str, Any]) -> dict[str, Any]:
    return {k: pack_summary[k] for k in _CORE_PACK_KEYS if k in pack_summary}


def _flatten_pack(pack_summary: dict[str, Any]) -> dict[str, Any]:
    """A flat metric-name -> value map for evidence cross-checking (design
    §12.6). Only the leaf numeric/string values a citation would plausibly
    reference — not a generic deep-flatten of the whole nested pack."""
    flat: dict[str, Any] = {}
    chain = pack_summary.get("chain") or {}
    flat["atmStrike"] = chain.get("atmStrike")
    flat["spotPrice"] = chain.get("spotPrice")
    flat["maxPainStrike"] = chain.get("maxPainStrike")
    pcr = chain.get("pcr") or {}
    flat["pcrOi"] = pcr.get("pcrOi")
    flat["pcrVolume"] = pcr.get("pcrVolume")
    atm_iv = chain.get("atmIv") or {}
    flat["atmIv"] = atm_iv.get("atmIv")
    iv_rank = chain.get("ivRank") or {}
    flat["ivRank"] = iv_rank.get("value")
    return flat


async def _call_llm_api(
    system_prompt: str, user_message: str, model: str, timeout: float,
    provider: str | None = None,
) -> str:
    """The single network boundary for EVERY provider — isolated so tests can
    monkeypatch this ONE function and never perform a real API call.
    Dispatches to app/ai_intel/llm/providers.py, which owns each provider's
    request/response shape."""
    from app.ai_intel.llm import providers
    return await providers.call_provider(
        provider or _active_provider(), model, system_prompt, user_message, timeout,
    )


def _active_provider() -> str:
    from app.services.ai_settings import load_settings
    from app.ai_intel.llm import providers
    return providers.normalize_provider(load_settings().get("llmProvider"))


@dataclass(frozen=True)
class LLMReviewOutcome:
    degraded: bool
    llm_disagreement: bool
    direction: str
    confidence_calibrated_input: float | None  # confidence_raw AFTER any accepted edit
    strikes_json: list[dict[str, Any]]
    reasoning: str
    evidence_json: list[dict[str, Any]]
    risk_narrative: str
    raw_request_ref: str | None
    raw_response_json: str | None
    latency_ms: int
    model: str
    prompt_version: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "degraded": 1 if self.degraded else 0,
            "llm_disagreement": 1 if self.llm_disagreement else 0,
            "direction": self.direction,
            "confidence_after_llm": self.confidence_calibrated_input,
            "strikes_json": self.strikes_json,
            "reasoning": self.reasoning,
            "evidence_json": self.evidence_json,
            "risk_narrative": self.risk_narrative,
            "raw_request_ref": self.raw_request_ref,
            "raw_response_json": self.raw_response_json,
            "latency_ms": self.latency_ms,
            "model": self.model,
            "prompt_version": self.prompt_version,
        }


def _degraded_outcome(
    rules_output: dict[str, Any], model: str, prompt_version: str,
    raw_response: str | None = None, latency_ms: int = 0,
    llm_disagreement: bool = False,
    pack_summary: dict[str, Any] | None = None,
) -> LLMReviewOutcome:
    """"LLM optional" design: the rules engine already produced a complete,
    publishable recommendation before this function is ever called (design
    §2.2) — this only has to explain it in the LLM's absence. `narrative.py`
    builds that explanation (and its evidence chips) directly from
    rules_output/pack_summary — no model call, so nothing here can
    hallucinate a number that wasn't already computed upstream.
    """
    from app.ai_intel.llm.narrative import build_rules_only_evidence, build_rules_only_reasoning

    return LLMReviewOutcome(
        degraded=True, llm_disagreement=llm_disagreement,
        direction=rules_output.get("direction", "NO_TRADE"),
        confidence_calibrated_input=rules_output.get("confidence_raw"),
        strikes_json=rules_output.get("strikes_json", []),
        reasoning=build_rules_only_reasoning(rules_output, pack_summary),
        evidence_json=build_rules_only_evidence(rules_output, pack_summary),
        risk_narrative="",
        raw_request_ref=None, raw_response_json=raw_response,
        latency_ms=latency_ms, model=model, prompt_version=prompt_version,
    )


async def review(
    rules_output: dict[str, Any],
    pack_summary: dict[str, Any],
    phase: str = "phase1",
    prompt_version: str = "p1@v1",
    model: str | None = None,
) -> LLMReviewOutcome:
    """The one entry point. Never raises — every failure mode resolves to a
    degraded, rules-only LLMReviewOutcome (PR-8 AC).

    `phase` ("phase1" | "phase2") selects the model from settings via the
    provider layer; an explicit `model` still wins for a one-off override.
    The stamped `model` on the outcome is "PROVIDER/model" so a track record
    can be segmented by provider as well as model (design §6.3)."""
    from app.ai_intel import safety
    from app.ai_intel.llm import providers
    from app.services.ai_settings import load_settings

    settings = load_settings()
    provider = providers.normalize_provider(settings.get("llmProvider"))
    model = model or providers.resolve_model(provider, phase, settings)
    stamped_model = f"{provider}/{model}" if model else provider

    if not is_llm_available():
        return _degraded_outcome(rules_output, stamped_model, prompt_version, pack_summary=pack_summary)

    system_prompt = _load_prompt(prompt_version)
    pack_flat = _flatten_pack(pack_summary)

    t0 = time.monotonic()
    user_message = json.dumps(
        {"rulesOutput": rules_output, "packSummary": pack_summary}, default=str,
    )
    raw_text: str | None = None
    try:
        import asyncio
        raw_text = await asyncio.wait_for(
            _call_llm_api(system_prompt, user_message, model, CALL_TIMEOUT_SECONDS, provider),
            timeout=CALL_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        logger.warning("AI_LLM_CALL_FAILED_ATTEMPT_1 | error=%s", exc)
        try:
            trimmed_message = json.dumps(
                {"rulesOutput": rules_output, "packSummary": _trim_pack_summary(pack_summary)},
                default=str,
            )
            raw_text = await asyncio.wait_for(
                _call_llm_api(system_prompt, trimmed_message, model, RETRY_TIMEOUT_SECONDS, provider),
                timeout=RETRY_TIMEOUT_SECONDS,
            )
        except Exception as exc2:
            logger.warning("AI_LLM_CALL_FAILED_ATTEMPT_2_TRIMMED | error=%s", exc2)
            safety.record_llm_result(False, reason=f"CALL_FAILED: {exc2}")
            latency_ms = int((time.monotonic() - t0) * 1000)
            return _degraded_outcome(
                rules_output, stamped_model, prompt_version,
                latency_ms=latency_ms, pack_summary=pack_summary,
            )

    latency_ms = int((time.monotonic() - t0) * 1000)
    parsed = parse_llm_response(raw_text)
    if parsed is None:
        logger.warning("AI_LLM_RESPONSE_UNPARSEABLE | raw=%s", raw_text[:200] if raw_text else None)
        safety.record_llm_result(False, reason="UNPARSEABLE_JSON")
        return _degraded_outcome(
            rules_output, stamped_model, prompt_version, raw_response=raw_text,
            latency_ms=latency_ms, pack_summary=pack_summary,
        )

    safety.record_llm_result(True)  # the CALL succeeded and returned valid JSON

    edit: BoundedEditResult = validate_bounded_edit(
        parsed, rules_output.get("direction", "NO_TRADE"),
        rules_output.get("confidence_raw"), rules_output.get("strikes_json", []),
        pack_flat,
    )

    if not edit.accepted:
        logger.warning("AI_LLM_EDIT_REJECTED | reasons=%s", edit.rejected_reasons)
        return _degraded_outcome(
            rules_output, stamped_model, prompt_version, raw_response=raw_text,
            latency_ms=latency_ms, llm_disagreement=True, pack_summary=pack_summary,
        )

    return LLMReviewOutcome(
        degraded=False, llm_disagreement=edit.llm_disagreement,
        direction=edit.applied_direction, confidence_calibrated_input=edit.applied_confidence_raw,
        strikes_json=edit.applied_strikes_json, reasoning=parsed.reasoning,
        evidence_json=edit.cleaned_evidence, risk_narrative=parsed.risk_narrative,
        raw_request_ref=None, raw_response_json=raw_text, latency_ms=latency_ms,
        model=stamped_model, prompt_version=prompt_version,
    )
