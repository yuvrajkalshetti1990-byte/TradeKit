"""AI provider credential store — secrets never reach the browser.

Pins the security contract, not just the happy path: no read path returns a
raw value, the file is 0600, store beats env, removal is honest about env
fallback, and the selected provider drives readiness.
"""
from __future__ import annotations

import json
import stat

import pytest

from app.services import ai_credentials as creds


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(creds, "_path", lambda: tmp_path / "ai_credentials.json")
    creds._cache, creds._cache_mtime = None, None
    # Neutral env so tests assert on the STORE unless they opt into env.
    monkeypatch.setattr("app.config.ANTHROPIC_API_KEY", "")
    monkeypatch.setattr("app.config.OPENAI_API_KEY", "")
    monkeypatch.setattr("app.config.GEMINI_API_KEY", "")
    monkeypatch.setattr("app.config.OLLAMA_BASE_URL", "")
    yield
    creds._cache, creds._cache_mtime = None, None


# ── masking ─────────────────────────────────────────────────────────────────

def test_mask_never_reveals_a_short_secret_at_all():
    assert creds.mask("sk-short") == "•" * len("sk-short")


def test_mask_shows_only_recognition_hint_for_long_secret():
    masked = creds.mask("sk-ant-api03-ABCDEFGHIJKLMNOP-9f2c")
    assert masked.startswith("sk-a") and masked.endswith("9f2c")
    assert "ABCDEFGHIJKLMNOP" not in masked
    assert len(masked) < len("sk-ant-api03-ABCDEFGHIJKLMNOP-9f2c")


def test_mask_empty_is_empty():
    assert creds.mask("") == ""


# ── set / get / status ──────────────────────────────────────────────────────

def test_set_then_secret_is_retrievable_by_the_provider_layer_only():
    creds.set_secret("ANTHROPIC", "sk-ant-secret-value-1234")
    assert creds.get_secret("ANTHROPIC") == "sk-ant-secret-value-1234"


def test_status_never_contains_the_raw_secret():
    secret = "sk-ant-secret-value-1234"
    creds.set_secret("ANTHROPIC", secret)
    payload = json.dumps(creds.get_status("ANTHROPIC").to_dict())
    assert secret not in payload
    assert "configured" in payload


def test_get_all_statuses_never_contains_any_raw_secret():
    creds.set_secret("ANTHROPIC", "sk-ant-AAAAAAAAAAAAAAAA")
    creds.set_secret("OPENAI", "sk-oai-BBBBBBBBBBBBBBBB")
    creds.set_secret("GEMINI", "gm-CCCCCCCCCCCCCCCC")
    payload = json.dumps(creds.get_all_statuses())
    for secret in ("sk-ant-AAAAAAAAAAAAAAAA", "sk-oai-BBBBBBBBBBBBBBBB", "gm-CCCCCCCCCCCCCCCC"):
        assert secret not in payload


def test_unconfigured_provider_reports_not_configured():
    st = creds.get_status("OPENAI")
    assert st.configured is False
    assert st.source == "NONE"
    assert st.masked is None


# ── store vs env precedence ─────────────────────────────────────────────────

def test_env_is_used_when_store_is_empty(monkeypatch):
    monkeypatch.setattr("app.config.GEMINI_API_KEY", "gm-from-env-XXXXXXXXXX")
    st = creds.get_status("GEMINI")
    assert st.configured is True
    assert st.source == "ENV"
    assert creds.get_secret("GEMINI") == "gm-from-env-XXXXXXXXXX"


def test_store_overrides_env_so_a_ui_save_actually_takes_effect(monkeypatch):
    monkeypatch.setattr("app.config.GEMINI_API_KEY", "gm-from-env-XXXXXXXXXX")
    creds.set_secret("GEMINI", "gm-from-ui-YYYYYYYYYY")
    assert creds.get_secret("GEMINI") == "gm-from-ui-YYYYYYYYYY"
    assert creds.get_status("GEMINI").source == "STORE"


def test_removal_is_honest_when_env_still_configures_the_provider(monkeypatch):
    monkeypatch.setattr("app.config.GEMINI_API_KEY", "gm-from-env-XXXXXXXXXX")
    creds.set_secret("GEMINI", "gm-from-ui-YYYYYYYYYY")
    st = creds.remove_secret("GEMINI")
    # The stored value is gone, but .env still configures it — say so rather
    # than claiming the credential was cleared.
    assert st.configured is True
    assert st.source == "ENV"


def test_removal_clears_when_there_is_no_env_fallback():
    creds.set_secret("ANTHROPIC", "sk-ant-AAAAAAAAAAAAAAAA")
    st = creds.remove_secret("ANTHROPIC")
    assert st.configured is False
    assert st.source == "NONE"


# ── on-disk security ────────────────────────────────────────────────────────

def test_credential_file_is_owner_only_0600(tmp_path):
    creds.set_secret("ANTHROPIC", "sk-ant-AAAAAAAAAAAAAAAA")
    mode = stat.S_IMODE(creds._path().stat().st_mode)
    assert mode == 0o600, f"expected 0600, got {oct(mode)}"


def test_no_temp_file_is_left_behind(tmp_path):
    creds.set_secret("ANTHROPIC", "sk-ant-AAAAAAAAAAAAAAAA")
    assert not (tmp_path / "ai_credentials.json.tmp").exists()


# ── validation ──────────────────────────────────────────────────────────────

def test_empty_value_rejected_rather_than_silently_storing_blank():
    with pytest.raises(creds.InvalidCredential):
        creds.set_secret("ANTHROPIC", "   ")


def test_unknown_provider_rejected():
    with pytest.raises(creds.InvalidCredential):
        creds.set_secret("SKYNET", "x")


def test_ollama_requires_a_url_scheme():
    with pytest.raises(creds.InvalidCredential):
        creds.set_secret("OLLAMA", "localhost:11434")


def test_ollama_base_url_roundtrips_and_is_not_treated_as_a_secret():
    st = creds.set_secret("OLLAMA", "http://127.0.0.1:11434")
    assert st.configured is True
    # A base URL is configuration, not a credential — shown in clear so the
    # operator can confirm WHICH host is targeted.
    assert st.masked == "http://127.0.0.1:11434"
    assert creds.get_ollama_base_url() == "http://127.0.0.1:11434"


# ── integration with the provider readiness gate ───────────────────────────

def test_provider_layer_sees_store_credential_without_restart():
    from app.ai_intel.llm import providers
    assert providers.is_provider_configured("OPENAI") is False
    creds.set_secret("OPENAI", "sk-oai-BBBBBBBBBBBBBBBB")
    # No reload, no restart — the very next check reflects the saved key.
    assert providers.is_provider_configured("OPENAI") is True


def test_configuring_one_provider_does_not_make_another_ready():
    from app.ai_intel.llm import providers
    creds.set_secret("OPENAI", "sk-oai-BBBBBBBBBBBBBBBB")
    assert providers.is_provider_configured("OPENAI") is True
    assert providers.is_provider_configured("ANTHROPIC") is False
    assert providers.is_provider_configured("GEMINI") is False
