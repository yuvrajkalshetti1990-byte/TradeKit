import os
from pathlib import Path

from dotenv import load_dotenv


BACKEND_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = BACKEND_ROOT / "data"

load_dotenv(BACKEND_ROOT / ".env")

PORT = int(os.getenv("PORT", "8000"))
# LIVE-11E — operator identity for LIVE authorization audit (updatedBy). Configured
# via env; None when unset (fail-closed: the operator console blocks authorization
# rather than inventing a default identity).
LIVE_OPERATOR_IDENTITY = os.getenv("LIVE_OPERATOR_IDENTITY", "").strip() or None
# (HDFC Sky configuration removed 2026-06-11 — broker fully retired.)
FRONTEND_URL = os.getenv("FRONTEND_URL", "http://localhost:3000")
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)
CORS_ORIGINS = [
    "http://localhost:3000",
    "http://127.0.0.1:3000",
    "https://cbamoon.com",
    "https://www.cbamoon.com",
    "http://72.60.202.180",
    "http://72.60.202.180:3000",
    "https://72.60.202.180",
]

# Fyers Configuration
FYERS_CLIENT_ID = os.getenv("FYERS_CLIENT_ID", "")
FYERS_SECRET_KEY = os.getenv("FYERS_SECRET_KEY", "")
FYERS_REDIRECT_URI = os.getenv("FYERS_REDIRECT_URI", "http://127.0.0.1:8000/auth/fyers/callback")
# Trading PIN for the refresh-token flow (validate-refresh-token requires it).
# Optional: when unset, token auto-refresh is disabled and the daily manual
# login remains the only way to renew the 06:00-IST-expiring access token.
FYERS_PIN = os.getenv("FYERS_PIN", "")

# Zerodha Configuration
#
# ZERODHA_API_KEY / ZERODHA_API_SECRET are deliberately NOT exposed here.
#
# The Broker Registry (data/broker_registry.json) is the single runtime authority
# for Zerodha credentials: the login URL, token exchange, order placement,
# reconciliation and the LIVE-17 capability probe all read the per-account
# apiKey/apiSecret from that record. Re-exporting the env vars as module globals
# created a second store that could silently disagree with it — a login started
# under one Kite app and exchanged under another yields a checksum failure, or a
# stored token that 403s on /orders, /trades and /portfolio/positions.
#
# The two env vars still exist in .env, but they are CLI-ONLY and are read via
# os.getenv directly by:
#     scripts/refresh_zerodha_instruments.py   (ENV first, registry fallback)
#     scripts/live6b_manual_submit.py          (ENV only — deliberate isolation:
#                                               it places REAL orders and must not
#                                               inherit production registry creds)
# Do NOT re-add them here. Runtime code must go through the registry.
#
# ZERODHA_REDIRECT_URI stays: it is deployment topology (the callback URL Kite
# posts back to), not a credential, and the callback is shared by the registry flow.
ZERODHA_REDIRECT_URI = os.getenv("ZERODHA_REDIRECT_URI", "http://127.0.0.1:8000/auth/zerodha/callback")

# AI Market Intelligence Engine — advisory-only LLM review layer.
# The active provider is a SETTINGS value (ai_settings.llmProvider), not a
# build-time choice; these are the credentials each provider needs when
# selected. An absent credential for the selected provider degrades the
# engine to rules-only mode (never a crash) — see app/ai_intel/llm/client.py.
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
# Ollama is self-hosted and needs no key — only a reachable endpoint.
OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434")


def update_env_file(updates: dict[str, str]):
    """Update .env file with new values and reload them."""
    env_path = BACKEND_ROOT / ".env"
    lines = []
    if env_path.exists():
        with open(env_path, "r") as f:
            lines = f.readlines()
            
    for key, value in updates.items():
        found = False
        for i, line in enumerate(lines):
            if line.startswith(f"{key}="):
                lines[i] = f"{key}={value}\n"
                found = True
                break
        if not found:
            lines.append(f"{key}={value}\n")
            
    with open(env_path, "w") as f:
        f.writelines(lines)
        
    # Reload variables into global scope
    # Zerodha keys are intentionally absent — they are not module globals (see the
    # Zerodha Configuration note above). update_env_file() can still WRITE any key
    # to .env; it simply no longer reloads Zerodha values into runtime state,
    # because no runtime reader exists.
    global FYERS_CLIENT_ID, FYERS_SECRET_KEY
    if "FYERS_CLIENT_ID" in updates: FYERS_CLIENT_ID = updates["FYERS_CLIENT_ID"]
    if "FYERS_SECRET_KEY" in updates: FYERS_SECRET_KEY = updates["FYERS_SECRET_KEY"]
