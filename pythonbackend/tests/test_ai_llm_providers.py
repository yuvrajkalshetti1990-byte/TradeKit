"""Pluggable LLM providers (PR-14) — provider selection, model resolution,
credential gating, and per-provider request/response shapes.

No test performs a real API call: every provider test intercepts the httpx
transport, which also pins each provider's actual wire contract (endpoint,
auth header, request body, response path) so a future refactor cannot
silently break one provider while the others keep passing.
"""
from __future__ import annotations

import json

import httpx
import pytest

from app.ai_intel.llm import providers


# ── provider normalization + support list ───────────────────────────────────

def test_supported_providers_are_the_four_requested():
    assert set(providers.SUPPORTED_PROVIDERS) == {"ANTHROPIC", "OPENAI", "GEMINI", "OLLAMA"}


def test_normalize_is_case_insensitive_and_defaults():
    assert providers.normalize_provider("openai") == "OPENAI"
    assert providers.normalize_provider("  gemini ") == "GEMINI"
    assert providers.normalize_provider(None) == providers.DEFAULT_PROVIDER


@pytest.mark.asyncio
async def test_unsupported_provider_raises_on_call():
    with pytest.raises(providers.UnsupportedProvider):
        await providers.call_provider("MISTRAL", "m", "sys", "user", 1.0)


# ── credential gating is PER SELECTED PROVIDER ──────────────────────────────

def test_each_provider_gates_on_its_own_credential(monkeypatch):
    monkeypatch.setattr("app.config.ANTHROPIC_API_KEY", "")
    monkeypatch.setattr("app.config.OPENAI_API_KEY", "")
    monkeypatch.setattr("app.config.GEMINI_API_KEY", "")
    assert providers.is_provider_configured("ANTHROPIC") is False
    assert providers.is_provider_configured("OPENAI") is False
    assert providers.is_provider_configured("GEMINI") is False

    monkeypatch.setattr("app.config.OPENAI_API_KEY", "sk-openai")
    assert providers.is_provider_configured("OPENAI") is True
    assert providers.is_provider_configured("ANTHROPIC") is False  # still not configured


def test_ollama_is_configured_without_any_key(monkeypatch):
    monkeypatch.setattr("app.config.OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    assert providers.is_provider_configured("OLLAMA") is True


def test_unknown_provider_is_never_configured():
    assert providers.is_provider_configured("MISTRAL") is False


# ── model resolution: override -> tier -> per-phase default ────────────────

def test_default_model_differs_per_phase():
    p1 = providers.resolve_model("ANTHROPIC", "phase1", {})
    p2 = providers.resolve_model("ANTHROPIC", "phase2", {})
    assert p1 and p2 and p1 != p2  # design §12.1: stronger model for phase 1


def test_economy_tier_forces_the_cheap_model_on_both_phases():
    settings = {"modelTier": "ECONOMY"}
    assert providers.resolve_model("ANTHROPIC", "phase1", settings) == \
           providers.resolve_model("ANTHROPIC", "phase2", settings)


def test_explicit_model_override_wins_over_everything():
    settings = {"modelTier": "ECONOMY", "llmModelPhase1": "my-custom-model"}
    assert providers.resolve_model("ANTHROPIC", "phase1", settings) == "my-custom-model"
    # ...and only for the phase it names
    assert providers.resolve_model("ANTHROPIC", "phase2", settings) != "my-custom-model"


def test_every_supported_provider_has_defaults_for_both_phases():
    for prov in providers.SUPPORTED_PROVIDERS:
        assert providers.resolve_model(prov, "phase1", {}), prov
        assert providers.resolve_model(prov, "phase2", {}), prov


def test_unknown_provider_resolves_to_empty_rather_than_raising():
    assert providers.resolve_model("MISTRAL", "phase1", {}) == ""


# ── per-provider wire contracts (transport intercepted, no network) ────────

def _mock_transport(monkeypatch, handler):
    """Route every httpx.AsyncClient created inside providers.py through a
    MockTransport, capturing the outgoing request."""
    original_init = httpx.AsyncClient.__init__

    def _patched_init(self, *args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        original_init(self, *args, **kwargs)
    monkeypatch.setattr(httpx.AsyncClient, "__init__", _patched_init)


@pytest.mark.asyncio
async def test_anthropic_request_and_response_shape(monkeypatch):
    monkeypatch.setattr("app.config.ANTHROPIC_API_KEY", "sk-ant")
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["headers"] = dict(request.headers)
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"content": [{"text": "ANTHROPIC_OK"}]})
    _mock_transport(monkeypatch, handler)

    out = await providers.call_provider("ANTHROPIC", "claude-x", "SYS", "USER", 5.0)

    assert out == "ANTHROPIC_OK"
    assert seen["url"] == "https://api.anthropic.com/v1/messages"
    assert seen["headers"]["x-api-key"] == "sk-ant"
    assert seen["headers"]["anthropic-version"] == "2023-06-01"
    assert seen["body"]["model"] == "claude-x"
    assert seen["body"]["system"] == "SYS"
    assert seen["body"]["temperature"] == 0  # design §12.2 reproducibility
    assert seen["body"]["messages"] == [{"role": "user", "content": "USER"}]


@pytest.mark.asyncio
async def test_openai_request_and_response_shape(monkeypatch):
    monkeypatch.setattr("app.config.OPENAI_API_KEY", "sk-oa")
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": "OPENAI_OK"}}]})
    _mock_transport(monkeypatch, handler)

    out = await providers.call_provider("OPENAI", "gpt-x", "SYS", "USER", 5.0)

    assert out == "OPENAI_OK"
    assert seen["url"] == "https://api.openai.com/v1/chat/completions"
    assert seen["auth"] == "Bearer sk-oa"
    assert seen["body"]["messages"][0] == {"role": "system", "content": "SYS"}
    assert seen["body"]["messages"][1] == {"role": "user", "content": "USER"}


@pytest.mark.asyncio
async def test_gemini_request_and_response_shape(monkeypatch):
    monkeypatch.setattr("app.config.GEMINI_API_KEY", "gm-key")
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={
            "candidates": [{"content": {"parts": [{"text": "GEMINI_OK"}]}}]
        })
    _mock_transport(monkeypatch, handler)

    out = await providers.call_provider("GEMINI", "gemini-x", "SYS", "USER", 5.0)

    assert out == "GEMINI_OK"
    assert "models/gemini-x:generateContent" in seen["url"]
    assert "key=gm-key" in seen["url"]
    assert seen["body"]["systemInstruction"]["parts"][0]["text"] == "SYS"
    assert seen["body"]["contents"][0]["parts"][0]["text"] == "USER"


@pytest.mark.asyncio
async def test_ollama_request_and_response_shape(monkeypatch):
    monkeypatch.setattr("app.config.OLLAMA_BASE_URL", "http://localhost:11434/")
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"message": {"content": "OLLAMA_OK"}})
    _mock_transport(monkeypatch, handler)

    out = await providers.call_provider("OLLAMA", "llama-x", "SYS", "USER", 5.0)

    assert out == "OLLAMA_OK"
    assert seen["url"] == "http://localhost:11434/api/chat"  # trailing slash normalized
    assert seen["body"]["stream"] is False  # single JSON object, not NDJSON
    assert seen["body"]["messages"][0]["role"] == "system"


@pytest.mark.asyncio
async def test_http_error_propagates_for_the_client_to_handle(monkeypatch):
    """Providers must not swallow failures — client.review() owns the
    retry/degrade/circuit-breaker policy."""
    monkeypatch.setattr("app.config.ANTHROPIC_API_KEY", "sk-ant")
    _mock_transport(monkeypatch, lambda r: httpx.Response(500, json={"error": "boom"}))

    with pytest.raises(httpx.HTTPStatusError):
        await providers.call_provider("ANTHROPIC", "claude-x", "S", "U", 5.0)


# ── client integration: the selected provider is actually used ─────────────

@pytest.mark.asyncio
async def test_client_review_routes_to_the_configured_provider(tmp_path, monkeypatch):
    from app.services import ai_settings as ais
    from app.ai_intel import safety
    from app.ai_intel.llm import client
    monkeypatch.setattr(ais, "_path", lambda: tmp_path / "ai_settings.json")
    monkeypatch.setattr(safety, "_circuit_store_path", lambda: tmp_path / "circuit.json")
    ais.save_settings({"masterEnabled": True, "llmProvider": "OPENAI"})
    monkeypatch.setattr("app.config.OPENAI_API_KEY", "sk-oa")

    used = {}

    async def _fake_call(provider, model, system_prompt, user_message, timeout):
        used["provider"] = provider
        used["model"] = model
        return json.dumps({"reasoning": "ok"})
    monkeypatch.setattr(providers, "call_provider", _fake_call)

    rules = {"direction": "UP", "confidence_raw": 0.7, "strikes_json": [], "strategy_rec": "x"}
    outcome = await client.review(rules, {"chain": {}}, phase="phase1")

    assert used["provider"] == "OPENAI"
    assert used["model"] == providers.DEFAULT_MODELS["OPENAI"]["phase1"]
    # The stamped model records provider AND model so a track record can be
    # segmented by both (design §6.3).
    assert outcome.model == f"OPENAI/{providers.DEFAULT_MODELS['OPENAI']['phase1']}"
    assert outcome.degraded is False


@pytest.mark.asyncio
async def test_client_review_degrades_when_selected_provider_unconfigured(tmp_path, monkeypatch):
    from app.services import ai_settings as ais
    from app.ai_intel import safety
    from app.ai_intel.llm import client
    monkeypatch.setattr(ais, "_path", lambda: tmp_path / "ai_settings.json")
    monkeypatch.setattr(safety, "_circuit_store_path", lambda: tmp_path / "circuit.json")
    ais.save_settings({"masterEnabled": True, "llmProvider": "GEMINI"})
    monkeypatch.setattr("app.config.GEMINI_API_KEY", "")

    rules = {"direction": "UP", "confidence_raw": 0.7, "strikes_json": [], "strategy_rec": "x"}
    outcome = await client.review(rules, {"chain": {}}, phase="phase1")

    assert outcome.degraded is True
    assert outcome.direction == "UP"  # rules output still publishes
    assert "Rules-only recommendation" in outcome.reasoning


# ── settings validation ────────────────────────────────────────────────────

def test_settings_accepts_every_supported_provider(tmp_path, monkeypatch):
    from app.services import ai_settings as ais
    monkeypatch.setattr(ais, "_path", lambda: tmp_path / "ai_settings.json")
    for prov in providers.SUPPORTED_PROVIDERS:
        saved = ais.save_settings({"llmProvider": prov.lower()})  # case-insensitive
        assert saved["llmProvider"] == prov


def test_settings_rejects_an_unknown_provider(tmp_path, monkeypatch):
    from app.services import ai_settings as ais
    monkeypatch.setattr(ais, "_path", lambda: tmp_path / "ai_settings.json")
    with pytest.raises(ValueError):
        ais.save_settings({"llmProvider": "SKYNET"})


def test_settings_model_override_roundtrips_and_clears(tmp_path, monkeypatch):
    from app.services import ai_settings as ais
    monkeypatch.setattr(ais, "_path", lambda: tmp_path / "ai_settings.json")
    assert ais.save_settings({"llmModelPhase1": "gpt-4o"})["llmModelPhase1"] == "gpt-4o"
    assert ais.save_settings({"llmModelPhase1": ""})["llmModelPhase1"] is None  # "" == use default


def test_settings_rejects_non_string_model_override(tmp_path, monkeypatch):
    from app.services import ai_settings as ais
    monkeypatch.setattr(ais, "_path", lambda: tmp_path / "ai_settings.json")
    with pytest.raises(ValueError):
        ais.save_settings({"llmModelPhase2": 42})


def test_provider_default_is_anthropic_so_existing_deploys_are_unchanged():
    from app.services.ai_settings import DEFAULTS
    assert DEFAULTS["llmProvider"] == "ANTHROPIC"
    assert DEFAULTS["llmModelPhase1"] is None
    assert DEFAULTS["llmModelPhase2"] is None
