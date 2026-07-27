"""AI provider credential store — server-side secrets, never returned to the UI.

Requirement: operators must be able to add/update/remove LLM provider
credentials from Settings -> AI without hand-editing `.env` on the server, and
the browser must never receive a stored secret back.

SECURITY MODEL — stated plainly, because overstating it would be worse than
the limitation itself:

  - Secrets live in `data/ai_credentials.json`, written with mode 0600
    (owner read/write only) via an atomic temp-file rename, and the path is
    gitignored. The protection boundary is FILESYSTEM PERMISSIONS plus the
    fact that no read path ever returns a value.
  - This is NOT encryption at rest. Encrypting would require a master key,
    which would itself have to be stored on the same disk next to the data it
    protects — that is key theatre, not security, absent a real KMS/HSM. If a
    KMS is introduced later, `_read_all`/`_write_all` are the only two
    functions that need to change.
  - Anyone with root on the box can read the file. So can they read `.env`,
    the SQLite DB and the broker tokens. This store is therefore no weaker
    than the credential handling the platform already relies on — it is the
    same boundary, with a safer API surface on top.

READ PATHS: `get_secret()` is the ONLY function that returns a raw value, and
it is called exclusively by the provider layer at call time. Every
API/UI-facing function returns `CredentialStatus` (configured yes/no + a
masked hint), never the secret.

PRECEDENCE: the store wins over the environment variable. An operator setting
a key in the UI must see it take effect, not be silently shadowed by a stale
`.env` value. The env var remains a valid way to configure a provider (it is
how a fresh box bootstraps, and how ops tooling can inject a key), so it is
the fallback, not the loser.

RUNTIME RELOAD: no process restart is needed. The provider layer reads through
`get_secret()` on every call, and this module caches on file mtime, so a saved
key is live on the next LLM call — which is also why nothing here has to touch
uvicorn, pm2, or the scheduler.
"""
from __future__ import annotations

import json
import logging
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_CREDENTIALS_FILE = "ai_credentials.json"
_FILE_MODE = 0o600

# Provider -> the environment variable that acts as its fallback. Ollama has no
# secret (self-hosted); its base URL is configuration, not a credential, and is
# handled as a normal non-secret field.
PROVIDER_ENV_VARS: dict[str, str] = {
    "ANTHROPIC": "ANTHROPIC_API_KEY",
    "OPENAI": "OPENAI_API_KEY",
    "GEMINI": "GEMINI_API_KEY",
}
# Non-secret, operator-editable settings that live alongside the secrets so the
# UI can manage every provider from one place. Stored and returned in clear.
NON_SECRET_FIELDS: dict[str, str] = {
    "OLLAMA_BASE_URL": "OLLAMA_BASE_URL",
}

_lock = threading.RLock()
_cache: dict[str, Any] | None = None
_cache_mtime: float | None = None


def _path() -> Path:
    from app.config import DATA_DIR
    base = Path(DATA_DIR) if DATA_DIR else Path(__file__).resolve().parents[2] / "data"
    return base / _CREDENTIALS_FILE


def _read_all() -> dict[str, Any]:
    """Load the raw store, memoised on file mtime so the hot path (every LLM
    call) is not a disk read, while a UI save is still picked up immediately."""
    global _cache, _cache_mtime
    p = _path()
    try:
        mtime = p.stat().st_mtime
    except OSError:
        _cache, _cache_mtime = {}, None
        return {}
    if _cache is not None and _cache_mtime == mtime:
        return _cache
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        data = raw if isinstance(raw, dict) else {}
    except Exception as exc:
        logger.warning("AI_CREDENTIALS_READ_FAILED | error=%s", exc)
        data = {}
    _cache, _cache_mtime = data, mtime
    return data


def _write_all(data: dict[str, Any]) -> None:
    """Atomic write with 0600 from creation — the temp file is chmod'ed BEFORE
    the secret is written into it, so the value is never briefly world-readable."""
    global _cache, _cache_mtime
    p = _path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, _FILE_MODE)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    os.replace(tmp, p)
    os.chmod(p, _FILE_MODE)  # re-assert in case the file pre-existed with looser bits
    _cache, _cache_mtime = None, None  # force re-read (mtime granularity is coarse)


def normalize_provider(provider: str | None) -> str:
    return (provider or "").strip().upper()


# ── Secret access (the ONLY raw-value read path) ────────────────────────────

def get_secret(provider: str) -> str:
    """Raw credential for a provider: store first, env fallback, else "".

    Called by the provider layer at call time. Never call this from a route.
    """
    key = normalize_provider(provider)
    stored = _read_all().get(key)
    if isinstance(stored, str) and stored.strip():
        return stored
    env_var = PROVIDER_ENV_VARS.get(key)
    if env_var:
        from app import config
        return getattr(config, env_var, "") or ""
    return ""


def get_ollama_base_url() -> str:
    """Non-secret; store first, then env/default. Kept separate from
    get_secret so Ollama never looks like it has a credential."""
    stored = _read_all().get("OLLAMA_BASE_URL")
    if isinstance(stored, str) and stored.strip():
        return stored.strip()
    from app import config
    return getattr(config, "OLLAMA_BASE_URL", "") or ""


# ── Status (what the API/UI is allowed to see) ──────────────────────────────

@dataclass(frozen=True)
class CredentialStatus:
    provider: str
    configured: bool
    source: str        # "STORE" | "ENV" | "NONE"
    masked: str | None  # e.g. "sk-a…7f2c" — a recognition hint, never reversible

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider, "configured": self.configured,
            "source": self.source, "masked": self.masked,
        }


def mask(secret: str) -> str:
    """Show only enough to recognise WHICH key is set. Short secrets are fully
    masked rather than partially revealed — a 6-char secret showing 4 chars
    would leak most of it."""
    s = (secret or "").strip()
    if not s:
        return ""
    if len(s) <= 12:
        return "•" * len(s)
    return f"{s[:4]}{'•' * 6}{s[-4:]}"


def get_status(provider: str) -> CredentialStatus:
    key = normalize_provider(provider)
    if key == "OLLAMA":
        url = get_ollama_base_url()
        return CredentialStatus(key, bool(url), "STORE" if _read_all().get("OLLAMA_BASE_URL") else ("ENV" if url else "NONE"), url or None)

    stored = _read_all().get(key)
    if isinstance(stored, str) and stored.strip():
        return CredentialStatus(key, True, "STORE", mask(stored))
    env_var = PROVIDER_ENV_VARS.get(key)
    if env_var:
        from app import config
        env_val = getattr(config, env_var, "") or ""
        if env_val:
            return CredentialStatus(key, True, "ENV", mask(env_val))
    return CredentialStatus(key, False, "NONE", None)


def get_all_statuses() -> list[dict[str, Any]]:
    from app.ai_intel.llm.providers import SUPPORTED_PROVIDERS
    return [get_status(p).to_dict() for p in SUPPORTED_PROVIDERS]


# ── Mutation ────────────────────────────────────────────────────────────────

class InvalidCredential(ValueError):
    """Raised for an unknown provider or an empty/malformed value."""


def set_secret(provider: str, value: str) -> CredentialStatus:
    key = normalize_provider(provider)
    if key == "OLLAMA":
        return set_ollama_base_url(value)
    if key not in PROVIDER_ENV_VARS:
        raise InvalidCredential(f"unknown provider: {provider!r}")
    v = (value or "").strip()
    if not v:
        raise InvalidCredential("credential must not be empty — use remove to clear it")
    with _lock:
        data = dict(_read_all())
        data[key] = v
        _write_all(data)
    logger.info("AI_CREDENTIAL_SET | provider=%s", key)  # value NEVER logged
    return get_status(key)


def set_ollama_base_url(value: str) -> CredentialStatus:
    v = (value or "").strip()
    if not v:
        raise InvalidCredential("base URL must not be empty — use remove to clear it")
    if not (v.startswith("http://") or v.startswith("https://")):
        raise InvalidCredential("base URL must start with http:// or https://")
    with _lock:
        data = dict(_read_all())
        data["OLLAMA_BASE_URL"] = v
        _write_all(data)
    logger.info("AI_CREDENTIAL_SET | provider=OLLAMA | baseUrl=%s", v)
    return get_status("OLLAMA")


def remove_secret(provider: str) -> CredentialStatus:
    """Delete the STORED value. Note this cannot unset an environment
    variable — if the provider is also configured via `.env`, removal reveals
    the env value again and the returned status will say source=ENV. That is
    reported honestly rather than pretending the credential is gone."""
    key = normalize_provider(provider)
    store_key = "OLLAMA_BASE_URL" if key == "OLLAMA" else key
    if key != "OLLAMA" and key not in PROVIDER_ENV_VARS:
        raise InvalidCredential(f"unknown provider: {provider!r}")
    with _lock:
        data = dict(_read_all())
        existed = data.pop(store_key, None) is not None
        if existed:
            _write_all(data)
    logger.info("AI_CREDENTIAL_REMOVED | provider=%s | had_stored_value=%s", key, existed)
    return get_status(key)
