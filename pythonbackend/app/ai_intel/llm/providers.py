"""Pluggable LLM providers (PR-14) — design §12.1: "Model strings are config,
never code."

The original build hardcoded Anthropic (SDK + model constants in Python).
This module makes the provider a settings value: ANTHROPIC | OPENAI | GEMINI
| OLLAMA, each selectable at runtime with no code change.

DELIBERATE: every provider speaks plain HTTP through `httpx` — already a
first-class dependency of this codebase (`app/models/market_model.py`) —
rather than a vendor SDK. This is not stylistic:

  - The Anthropic SDK was a NEW pinned requirement, and `deploy/deploy.sh`
    has no `pip install` step, so it was never installed on production. The
    engine would have silently published rules-only forever while looking
    healthy. Four SDKs would mean four such failure modes.
  - Adding OpenAI/Gemini/Ollama SDKs would add three more heavy transitive
    dependency trees to a trading backend for what is, in every case, one
    JSON POST.

Consequence: adding a provider costs one function here and one dispatch
entry — no dependency change, no deploy change.

Every function is failure-transparent: HTTP/transport errors propagate to
`client.review()`, which owns the retry/degrade/circuit-breaker policy
(design §12.8). Nothing here decides policy.
"""
from __future__ import annotations

import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)

SUPPORTED_PROVIDERS: tuple[str, ...] = ("ANTHROPIC", "OPENAI", "GEMINI", "OLLAMA")
DEFAULT_PROVIDER = "ANTHROPIC"

# design §12.2: temperature 0 for reproducibility; §12.4: ~8K-token prompt
# budget, so a 1K completion cap is generous for the strict-JSON contract.
TEMPERATURE = 0
MAX_TOKENS = 1024

# Per-provider default model per phase (design §12.1: Phase 1 gets the
# stronger reasoning model inside a hard time budget, Phase 2 updates an
# existing thesis so a cheaper model suffices; ECONOMY tier forces the cheap
# model everywhere). All of these are OVERRIDABLE from settings —
# `llmModelPhase1` / `llmModelPhase2` win over anything here.
DEFAULT_MODELS: dict[str, dict[str, str]] = {
    "ANTHROPIC": {
        "phase1": "claude-sonnet-4-5",
        "phase2": "claude-haiku-4-5",
        "economy": "claude-haiku-4-5",
    },
    "OPENAI": {
        "phase1": "gpt-4o",
        "phase2": "gpt-4o-mini",
        "economy": "gpt-4o-mini",
    },
    "GEMINI": {
        "phase1": "gemini-2.0-flash",
        "phase2": "gemini-2.0-flash-lite",
        "economy": "gemini-2.0-flash-lite",
    },
    "OLLAMA": {
        "phase1": "llama3.1",
        "phase2": "llama3.1",
        "economy": "llama3.1",
    },
}


class UnsupportedProvider(ValueError):
    """Raised for a provider name outside SUPPORTED_PROVIDERS."""


def normalize_provider(provider: str | None) -> str:
    return (provider or DEFAULT_PROVIDER).strip().upper()


def is_provider_configured(provider: str | None) -> bool:
    """True iff this provider has the credential/endpoint it needs.

    Ollama is self-hosted and needs no API key — only a reachable base URL,
    which always has a default. It is therefore always 'configured'; whether
    it is actually RUNNING surfaces as a call failure, handled by the same
    retry/degrade path as any other provider outage (we deliberately do not
    probe it here — a health check on every availability test would add a
    network round trip to a hot path).
    """
    # Imported as a MODULE (not `from app.config import X`) so a value patched
    # at runtime/in tests is observed — a module-level `from ... import` would
    # bind the value once at import time and silently ignore later changes.
    from app import config

    p = normalize_provider(provider)
    if p == "ANTHROPIC":
        return bool(getattr(config, "ANTHROPIC_API_KEY", ""))
    if p == "OPENAI":
        return bool(getattr(config, "OPENAI_API_KEY", ""))
    if p == "GEMINI":
        return bool(getattr(config, "GEMINI_API_KEY", ""))
    if p == "OLLAMA":
        return bool(getattr(config, "OLLAMA_BASE_URL", ""))
    return False


def resolve_model(provider: str | None, phase: str, settings: dict[str, Any] | None = None) -> str:
    """Settings override -> ECONOMY-tier model -> per-phase provider default.

    `phase` is "phase1" | "phase2". Never raises for an unknown provider —
    returns "" so the caller degrades through its normal rules-only path
    rather than exploding inside a scheduled job.
    """
    settings = settings or {}
    override_key = {"phase1": "llmModelPhase1", "phase2": "llmModelPhase2"}.get(phase)
    override = settings.get(override_key) if override_key else None
    if override:
        return str(override)

    defaults = DEFAULT_MODELS.get(normalize_provider(provider), {})
    if str(settings.get("modelTier", "BALANCED")).upper() == "ECONOMY":
        return defaults.get("economy") or defaults.get(phase, "")
    return defaults.get(phase, "")


# ── Per-provider calls: one JSON POST each ─────────────────────────────────

async def _call_anthropic(model: str, system_prompt: str, user_message: str, timeout: float) -> str:
    from app import config
    async with httpx.AsyncClient(timeout=timeout) as http:
        resp = await http.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": config.ANTHROPIC_API_KEY,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json={
                "model": model, "max_tokens": MAX_TOKENS, "temperature": TEMPERATURE,
                "system": system_prompt,
                "messages": [{"role": "user", "content": user_message}],
            },
        )
    resp.raise_for_status()
    return resp.json()["content"][0]["text"]


async def _call_openai(model: str, system_prompt: str, user_message: str, timeout: float) -> str:
    from app import config
    async with httpx.AsyncClient(timeout=timeout) as http:
        resp = await http.post(
            "https://api.openai.com/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {config.OPENAI_API_KEY}",
                "content-type": "application/json",
            },
            json={
                "model": model, "max_tokens": MAX_TOKENS, "temperature": TEMPERATURE,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_message},
                ],
            },
        )
    resp.raise_for_status()
    return resp.json()["choices"][0]["message"]["content"]


async def _call_gemini(model: str, system_prompt: str, user_message: str, timeout: float) -> str:
    from app import config
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    async with httpx.AsyncClient(timeout=timeout) as http:
        resp = await http.post(
            url,
            params={"key": config.GEMINI_API_KEY},
            headers={"content-type": "application/json"},
            json={
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": [{"role": "user", "parts": [{"text": user_message}]}],
                "generationConfig": {
                    "temperature": TEMPERATURE, "maxOutputTokens": MAX_TOKENS,
                },
            },
        )
    resp.raise_for_status()
    return resp.json()["candidates"][0]["content"]["parts"][0]["text"]


async def _call_ollama(model: str, system_prompt: str, user_message: str, timeout: float) -> str:
    """Self-hosted, no API key. Streaming is disabled so the response is a
    single JSON object rather than an NDJSON stream."""
    from app import config
    base = str(config.OLLAMA_BASE_URL).rstrip("/")
    async with httpx.AsyncClient(timeout=timeout) as http:
        resp = await http.post(
            f"{base}/api/chat",
            json={
                "model": model, "stream": False,
                "options": {"temperature": TEMPERATURE, "num_predict": MAX_TOKENS},
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_message},
                ],
            },
        )
    resp.raise_for_status()
    return resp.json()["message"]["content"]


_DISPATCH = {
    "ANTHROPIC": _call_anthropic,
    "OPENAI": _call_openai,
    "GEMINI": _call_gemini,
    "OLLAMA": _call_ollama,
}


async def call_provider(
    provider: str, model: str, system_prompt: str, user_message: str, timeout: float,
) -> str:
    """Single network boundary for every provider. Returns the raw completion
    text; parsing/validation is schemas.py's job, policy is client.py's."""
    p = normalize_provider(provider)
    fn = _DISPATCH.get(p)
    if fn is None:
        raise UnsupportedProvider(f"UNSUPPORTED_LLM_PROVIDER:{provider}")
    return await fn(model, system_prompt, user_message, timeout)
