"""PR-8 (M2) tests — bounded-authority LLM review layer (design §2.2, §12).

Proves (execution plan PR-8 AC): every mocked failure mode (SDK absent, key
absent, kill switch off, circuit open, timeout x2, garbage JSON, an
out-of-bounds edit incl. a direction flip) ends in a publishable rules-only
outcome flagged degraded; an out-of-bounds edit is rejected with
llm_disagreement=1 WITHOUT publishing the edit; NO test performs a real API
call — every test either exercises pure validation functions or
monkeypatches `client._call_llm_api` directly.
"""
from __future__ import annotations

import json

import pytest
import pytest_asyncio

from app.ai_intel.llm import client, schemas


# ── is_llm_available: the four gates ────────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolate_settings_and_circuit(tmp_path, monkeypatch):
    from app.services import ai_settings as ais
    from app.ai_intel import safety
    monkeypatch.setattr(ais, "_path", lambda: tmp_path / "ai_settings.json")
    monkeypatch.setattr(safety, "_circuit_store_path", lambda: tmp_path / "ai_circuit_breaker.json")
    ais.save_settings({"masterEnabled": True})
    yield


def test_unavailable_when_selected_provider_has_no_credential(monkeypatch):
    """Replaces the old 'SDK absent' gate. Providers now speak plain HTTP, so
    the real equivalent is 'the SELECTED provider is not configured'."""
    from app.services import ai_settings as ais
    ais.save_settings({"masterEnabled": True, "llmProvider": "ANTHROPIC"})
    monkeypatch.setattr("app.config.ANTHROPIC_API_KEY", "")
    assert client.is_llm_available() is False


def test_unavailable_when_a_DIFFERENT_provider_is_configured(monkeypatch):
    """Holding an OpenAI key must NOT make an Anthropic-selected engine look
    available — the gate is per-selected-provider, not 'any key present'."""
    from app.services import ai_settings as ais
    ais.save_settings({"masterEnabled": True, "llmProvider": "ANTHROPIC"})
    monkeypatch.setattr("app.config.ANTHROPIC_API_KEY", "")
    monkeypatch.setattr("app.config.OPENAI_API_KEY", "sk-openai")
    assert client.is_llm_available() is False


def test_available_when_selected_provider_is_the_configured_one(monkeypatch):
    from app.services import ai_settings as ais
    ais.save_settings({"masterEnabled": True, "llmProvider": "OPENAI"})
    monkeypatch.setattr("app.config.ANTHROPIC_API_KEY", "")
    monkeypatch.setattr("app.config.OPENAI_API_KEY", "sk-openai")
    assert client.is_llm_available() is True


def test_ollama_needs_no_api_key(monkeypatch):
    """Self-hosted provider: a base URL alone is sufficient configuration."""
    from app.services import ai_settings as ais
    ais.save_settings({"masterEnabled": True, "llmProvider": "OLLAMA"})
    monkeypatch.setattr("app.config.ANTHROPIC_API_KEY", "")
    monkeypatch.setattr("app.config.OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    assert client.is_llm_available() is True


def test_unavailable_when_master_disabled(monkeypatch):
    from app.services import ai_settings as ais
    monkeypatch.setattr("app.config.ANTHROPIC_API_KEY", "sk-test")
    ais.save_settings({"masterEnabled": False})
    assert client.is_llm_available() is False


def test_unavailable_when_circuit_open(monkeypatch):
    from app.ai_intel import safety
    monkeypatch.setattr("app.config.ANTHROPIC_API_KEY", "sk-test")
    for _ in range(3):
        safety.record_llm_result(False, reason="test")
    assert safety.is_circuit_open() is True
    assert client.is_llm_available() is False


def test_available_when_all_gates_pass(monkeypatch):
    monkeypatch.setattr("app.config.ANTHROPIC_API_KEY", "sk-test")
    assert client.is_llm_available() is True


# ── parse_llm_response ───────────────────────────────────────────────────────

def test_parse_valid_response():
    raw = json.dumps({"confidence_adjustment": -0.1, "reasoning": "test"})
    parsed = schemas.parse_llm_response(raw)
    assert parsed is not None
    assert parsed.confidence_adjustment == -0.1


def test_parse_garbage_json_returns_none():
    assert schemas.parse_llm_response("not json at all {{{") is None


def test_parse_non_dict_json_returns_none():
    assert schemas.parse_llm_response("[1, 2, 3]") is None
    assert schemas.parse_llm_response('"just a string"') is None


def test_parse_non_finite_confidence_returns_none():
    assert schemas.parse_llm_response(json.dumps({"confidence_adjustment": float("nan")})) is None


def test_parse_empty_object_uses_defaults():
    parsed = schemas.parse_llm_response("{}")
    assert parsed is not None
    assert parsed.confidence_adjustment == 0.0
    assert parsed.veto_to_no_trade is False
    assert parsed.direction is None


# ── validate_bounded_edit: confidence bounds ─────────────────────────────────

def _resp(**over) -> schemas.LlmReviewResponse:
    return schemas.LlmReviewResponse(**over)


def test_confidence_within_one_band_accepted():
    edit = schemas.validate_bounded_edit(
        _resp(confidence_adjustment=-0.15), "UP", 0.7, [{"strike": 24500}],
    )
    assert edit.accepted is True
    assert edit.applied_confidence_raw == pytest.approx(0.55)
    assert edit.llm_disagreement is True


def test_confidence_exact_one_band_boundary_accepted():
    edit = schemas.validate_bounded_edit(
        _resp(confidence_adjustment=-schemas.CONFIDENCE_BAND_WIDTH), "UP", 0.7, [],
    )
    assert edit.accepted is True


def test_confidence_exceeds_one_band_rejected():
    edit = schemas.validate_bounded_edit(
        _resp(confidence_adjustment=-0.3), "UP", 0.7, [],
    )
    assert edit.accepted is False
    assert "CONFIDENCE_DROP_EXCEEDS_ONE_BAND" in edit.rejected_reasons
    assert edit.llm_disagreement is True  # attempted, even though rejected


def test_confidence_raise_rejected():
    edit = schemas.validate_bounded_edit(
        _resp(confidence_adjustment=0.1), "UP", 0.7, [],
    )
    assert edit.accepted is False
    assert "CONFIDENCE_RAISE_NOT_ALLOWED" in edit.rejected_reasons


def test_confidence_floor_clamped_at_zero():
    edit = schemas.validate_bounded_edit(
        _resp(confidence_adjustment=-0.2), "UP", 0.1, [],
    )
    assert edit.accepted is True
    assert edit.applied_confidence_raw == 0.0  # would be -0.1 unclamped


def test_no_edit_at_all_is_accepted_with_no_disagreement():
    edit = schemas.validate_bounded_edit(_resp(), "UP", 0.7, [{"strike": 24500}])
    assert edit.accepted is True
    assert edit.llm_disagreement is False
    assert edit.applied_confidence_raw == 0.7
    assert edit.applied_direction == "UP"


# ── validate_bounded_edit: the veto (one-way only) ──────────────────────────

def test_veto_to_no_trade_accepted():
    edit = schemas.validate_bounded_edit(
        _resp(veto_to_no_trade=True), "UP", 0.7, [{"strike": 24500}],
    )
    assert edit.accepted is True
    assert edit.applied_direction == "NO_TRADE"
    assert edit.llm_disagreement is True


def test_veto_on_already_no_trade_is_a_harmless_noop():
    edit = schemas.validate_bounded_edit(
        _resp(veto_to_no_trade=True), "NO_TRADE", None, [],
    )
    assert edit.accepted is True
    assert edit.applied_direction == "NO_TRADE"


# ── validate_bounded_edit: direction override / flip (the AC's named example) ─

def test_direction_flip_rejected_and_flagged_disagreement():
    """The exact AC example: 'out-of-bounds edit (e.g., direction flip) is
    rejected and logged llm_disagreement=1 without publishing the edit.'"""
    edit = schemas.validate_bounded_edit(
        _resp(direction="DOWN"), "UP", 0.7, [{"strike": 24500}],
    )
    assert edit.accepted is False
    assert "DIRECTION_OVERRIDE_NOT_ALLOWED" in edit.rejected_reasons
    assert edit.llm_disagreement is True
    assert edit.applied_direction is None  # the edit is NOT published
    assert edit.applied_confidence_raw is None


def test_direction_matching_rules_call_is_a_noop_not_a_violation():
    edit = schemas.validate_bounded_edit(
        _resp(direction="UP"), "UP", 0.7, [{"strike": 24500}],
    )
    assert edit.accepted is True
    assert edit.applied_direction == "UP"


def test_direction_set_to_no_trade_via_wrong_field_is_still_rejected():
    """NO_TRADE must come through `veto_to_no_trade`, not `direction` —
    using the wrong channel is itself an out-of-bounds attempt."""
    edit = schemas.validate_bounded_edit(
        _resp(direction="NO_TRADE"), "UP", 0.7, [],
    )
    assert edit.accepted is False
    assert "DIRECTION_OVERRIDE_NOT_ALLOWED" in edit.rejected_reasons


# ── validate_bounded_edit: strike rerank (set-equal only) ───────────────────

_STRIKES = [{"strike": 24400.0}, {"strike": 24450.0}, {"strike": 24500.0}]


def test_strike_rerank_same_set_reordered_accepted():
    edit = schemas.validate_bounded_edit(
        _resp(strike_rerank=[24500.0, 24400.0, 24450.0]), "UP", 0.7, _STRIKES,
    )
    assert edit.accepted is True
    assert [s["strike"] for s in edit.applied_strikes_json] == [24500.0, 24400.0, 24450.0]


def test_strike_rerank_introduces_new_strike_rejected():
    edit = schemas.validate_bounded_edit(
        _resp(strike_rerank=[24400.0, 24450.0, 99999.0]), "UP", 0.7, _STRIKES,
    )
    assert edit.accepted is False
    assert "STRIKE_RERANK_INTRODUCES_OR_DROPS_A_STRIKE" in edit.rejected_reasons


def test_strike_rerank_drops_a_strike_rejected():
    edit = schemas.validate_bounded_edit(
        _resp(strike_rerank=[24400.0, 24450.0]), "UP", 0.7, _STRIKES,
    )
    assert edit.accepted is False
    assert "STRIKE_RERANK_INTRODUCES_OR_DROPS_A_STRIKE" in edit.rejected_reasons


def test_no_strike_rerank_keeps_original_order():
    edit = schemas.validate_bounded_edit(_resp(), "UP", 0.7, _STRIKES)
    assert edit.applied_strikes_json == _STRIKES


# ── evidence cleaning: cross-checked against pack values ────────────────────

def test_evidence_matching_claim_kept():
    edit = schemas.validate_bounded_edit(
        _resp(evidence=[{"metric": "pcrOi", "claimedValue": 1.31}]),
        "UP", 0.7, [], pack_flat={"pcrOi": 1.31},
    )
    assert edit.cleaned_evidence == [{"metric": "pcrOi", "claimedValue": 1.31, "note": None}]


def test_evidence_within_tolerance_kept():
    edit = schemas.validate_bounded_edit(
        _resp(evidence=[{"metric": "pcrOi", "claimedValue": 1.315}]),
        "UP", 0.7, [], pack_flat={"pcrOi": 1.31},  # ~0.4% off, within 1% tolerance
    )
    assert len(edit.cleaned_evidence) == 1


def test_evidence_mismatch_dropped_not_whole_response_rejected():
    edit = schemas.validate_bounded_edit(
        _resp(evidence=[{"metric": "pcrOi", "claimedValue": 5.0}]),  # wildly wrong
        "UP", 0.7, [], pack_flat={"pcrOi": 1.31},
    )
    assert edit.accepted is True   # the response itself is still fine
    assert edit.cleaned_evidence == []  # just the bad claim is dropped


def test_evidence_unknown_metric_dropped():
    edit = schemas.validate_bounded_edit(
        _resp(evidence=[{"metric": "madeUpMetric", "claimedValue": 1.0}]),
        "UP", 0.7, [], pack_flat={"pcrOi": 1.31},
    )
    assert edit.cleaned_evidence == []


def test_evidence_zero_actual_exact_match_required():
    edit = schemas.validate_bounded_edit(
        _resp(evidence=[{"metric": "gap", "claimedValue": 0.0}]),
        "UP", 0.7, [], pack_flat={"gap": 0.0},
    )
    assert len(edit.cleaned_evidence) == 1


# ── client.review(): end-to-end, ALL calls mocked ───────────────────────────

@pytest_asyncio.fixture
async def llm_available(tmp_path, monkeypatch):
    monkeypatch.setattr("app.config.ANTHROPIC_API_KEY", "sk-test")
    monkeypatch.setattr("app.config.ANTHROPIC_API_KEY", "sk-test")
    return True


def _rules_output(**over):
    base = {
        "direction": "UP", "confidence_raw": 0.7,
        "strategy_rec": "directional CE",
        "strikes_json": [{"label": "S4", "strike": 24600.0}, {"label": "S3", "strike": 24500.0}],
    }
    base.update(over)
    return base


PACK = {"chain": {"atmStrike": 24500.0, "spotPrice": 24523.0, "maxPainStrike": 24700.0,
                  "pcr": {"pcrOi": 1.31}, "atmIv": {"atmIv": 12.9}, "ivRank": {"value": 50.0}},
        "indexName": "NIFTY", "tradingDate": "2026-07-27", "regime": {}, "window": {}}


@pytest.mark.asyncio
async def test_review_sdk_unavailable_never_attempts_a_call(monkeypatch):
    monkeypatch.setattr("app.config.ANTHROPIC_API_KEY", "")
    called = False

    async def _spy(*a, **kw):
        nonlocal called
        called = True
        return "{}"
    monkeypatch.setattr(client, "_call_llm_api", _spy)

    outcome = await client.review(_rules_output(), PACK)
    assert outcome.degraded is True
    assert called is False
    assert outcome.direction == "UP"  # rules output published as-is
    assert outcome.strikes_json == _rules_output()["strikes_json"]


@pytest.mark.asyncio
async def test_review_both_attempts_timeout_ends_degraded(llm_available, monkeypatch):
    async def _always_timeout(*a, **kw):
        raise TimeoutError("simulated timeout")
    monkeypatch.setattr(client, "_call_llm_api", _always_timeout)

    from app.ai_intel import safety
    outcome = await client.review(_rules_output(), PACK)
    assert outcome.degraded is True
    assert outcome.llm_disagreement is False
    assert "Rules-only recommendation" in outcome.reasoning
    state = safety.get_circuit_state()
    assert state["consecutiveFailures"] == 1  # ONE call outcome recorded per review(), not two


@pytest.mark.asyncio
async def test_review_garbage_json_ends_degraded(llm_available, monkeypatch):
    async def _garbage(*a, **kw):
        return "this is not { valid json"
    monkeypatch.setattr(client, "_call_llm_api", _garbage)

    outcome = await client.review(_rules_output(), PACK)
    assert outcome.degraded is True
    assert outcome.raw_response_json == "this is not { valid json"


@pytest.mark.asyncio
async def test_review_out_of_bounds_edit_degraded_and_disagreement_flagged(llm_available, monkeypatch):
    async def _bad_edit(*a, **kw):
        return json.dumps({"direction": "DOWN", "reasoning": "I disagree"})
    monkeypatch.setattr(client, "_call_llm_api", _bad_edit)

    outcome = await client.review(_rules_output(), PACK)
    assert outcome.degraded is True
    assert outcome.llm_disagreement is True
    assert outcome.direction == "UP"  # rules output published UNCHANGED, not "DOWN"


@pytest.mark.asyncio
async def test_review_valid_response_applies_bounded_edit(llm_available, monkeypatch):
    async def _valid(*a, **kw):
        return json.dumps({
            "confidence_adjustment": -0.1,
            "reasoning": "PCR is elevated, supports the call.",
            "evidence": [{"metric": "pcrOi", "claimedValue": 1.31}],
            "risk_narrative": "Expiry day — expect elevated gamma risk.",
        })
    monkeypatch.setattr(client, "_call_llm_api", _valid)

    outcome = await client.review(_rules_output(), PACK)
    assert outcome.degraded is False
    assert outcome.direction == "UP"
    assert outcome.confidence_calibrated_input == pytest.approx(0.6)
    assert outcome.reasoning == "PCR is elevated, supports the call."
    assert outcome.evidence_json == [{"metric": "pcrOi", "claimedValue": 1.31, "note": None}]
    assert outcome.risk_narrative.startswith("Expiry day")


@pytest.mark.asyncio
async def test_review_first_attempt_fails_second_succeeds(llm_available, monkeypatch):
    attempts = {"n": 0}

    async def _flaky(system_prompt, user_message, model, timeout, provider=None):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise TimeoutError("first attempt times out")
        return json.dumps({"reasoning": "recovered on retry"})
    monkeypatch.setattr(client, "_call_llm_api", _flaky)

    outcome = await client.review(_rules_output(), PACK)
    assert attempts["n"] == 2
    assert outcome.degraded is False
    assert outcome.reasoning == "recovered on retry"


@pytest.mark.asyncio
async def test_review_retry_uses_trimmed_pack(llm_available, monkeypatch):
    captured_messages = []

    async def _capture(system_prompt, user_message, model, timeout, provider=None):
        captured_messages.append(user_message)
        if len(captured_messages) == 1:
            raise TimeoutError("force retry")
        return json.dumps({"reasoning": "ok"})
    monkeypatch.setattr(client, "_call_llm_api", _capture)

    await client.review(_rules_output(), PACK)
    assert len(captured_messages) == 2
    first_pack = json.loads(captured_messages[0])["packSummary"]
    second_pack = json.loads(captured_messages[1])["packSummary"]
    assert "chain" in first_pack and "chain" in second_pack
    # trimmed retry drops non-core-pack keys if present; PACK fixture has none
    # extra here, so assert the trim function itself directly instead:
    trimmed = client._trim_pack_summary({**PACK, "selfPerformance": {"n": 5}})
    assert "selfPerformance" not in trimmed
    assert "chain" in trimmed


@pytest.mark.asyncio
async def test_review_circuit_opens_after_three_consecutive_failures(llm_available, monkeypatch):
    async def _always_fail(*a, **kw):
        raise RuntimeError("boom")
    monkeypatch.setattr(client, "_call_llm_api", _always_fail)

    from app.ai_intel import safety
    for _ in range(3):
        await client.review(_rules_output(), PACK)
    assert safety.is_circuit_open() is True

    # A 4th call must not even attempt the network — is_llm_available() gates it.
    called = False

    async def _spy(*a, **kw):
        nonlocal called
        called = True
        return "{}"
    monkeypatch.setattr(client, "_call_llm_api", _spy)
    outcome = await client.review(_rules_output(), PACK)
    assert called is False
    assert outcome.degraded is True


@pytest.mark.asyncio
async def test_review_out_of_bounds_edit_does_not_open_circuit(llm_available, monkeypatch):
    """A rejected EDIT is a content-validation failure, not an infrastructure
    failure — it must not count toward the circuit breaker (the SDK/network
    worked fine; only the model's opinion was rejected)."""
    async def _bad_edit(*a, **kw):
        return json.dumps({"direction": "DOWN"})
    monkeypatch.setattr(client, "_call_llm_api", _bad_edit)

    from app.ai_intel import safety
    for _ in range(5):
        await client.review(_rules_output(), PACK)
    assert safety.get_circuit_state()["consecutiveFailures"] == 0
    assert safety.is_circuit_open() is False


def test_no_llm_vendor_sdk_is_imported_anywhere_in_the_llm_layer():
    """A structural guarantee, not just a convention: the LLM layer must not
    depend on ANY vendor SDK.

    This replaces the old 'the anthropic SDK is absent from this venv' check.
    That check tested the test environment; this one tests the CODE — which is
    what actually failed in production, where a pinned SDK that `deploy.sh`
    never pip-installed would have silently degraded the engine to rules-only
    forever. Providers now speak plain HTTP via httpx, so there is no optional
    SDK left to be missing on any host.
    """
    import ast
    from pathlib import Path

    vendor_sdks = {"anthropic", "openai", "google", "google_generativeai", "ollama"}
    llm_dir = Path(client.__file__).resolve().parent
    offenders: list[str] = []
    for path in sorted(llm_dir.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            else:
                continue
            for name in names:
                if name.split(".", 1)[0] in vendor_sdks:
                    offenders.append(f"{path.name}: {name}")
    assert offenders == [], f"LLM layer must stay SDK-free, found: {offenders}"
