"""LIVE-11E — read-only system/operator metadata for the operator console.

GET /api/v1/system/info — returns:
  - operatorIdentity : the configured operator id used as `updatedBy` for LIVE
                       authorization. Sourced from config/env. NULL when not
                       configured (fail-closed — the UI must NOT invent one).
  - version          : backend version string (config/env; "unknown" if unset)
  - gitCommit        : short SHA (read once at import; null if unavailable)
  - startedAt        : process start time (ISO, captured at import)
  - backendTime      : current server time (ISO)

READ-ONLY. No mutation, no broker call, no trading action. This endpoint adds NO
new execution/authorization logic — it only surfaces existing config + build facts.
"""
from __future__ import annotations

import os
import subprocess
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter

router = APIRouter(prefix="/api/v1/system", tags=["system-info"])

# Captured once at import (process start).
_STARTED_AT = datetime.now(timezone.utc).isoformat()


def _git_commit() -> str | None:
    """Short SHA from env (preferred for deploys) or git (dev). None if unknown."""
    env_sha = os.getenv("BACKEND_GIT_COMMIT", "").strip()
    if env_sha:
        return env_sha
    try:
        from app.config import BACKEND_ROOT
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(BACKEND_ROOT), capture_output=True, text=True, timeout=2,
        )
        sha = out.stdout.strip()
        return sha or None
    except Exception:
        return None


_GIT_COMMIT = _git_commit()


def _operator_identity() -> str | None:
    """Configured operator identity (fail-closed). Priority: app config → env.
    Returns None when not configured — the UI must then block authorization rather
    than substitute a default like 'Admin'/'Unknown'."""
    try:
        from app.config import LIVE_OPERATOR_IDENTITY  # type: ignore
        if LIVE_OPERATOR_IDENTITY:
            return LIVE_OPERATOR_IDENTITY
    except Exception:
        pass
    val = os.getenv("LIVE_OPERATOR_IDENTITY", "").strip()
    return val or None


@router.get("/info")
async def system_info() -> dict[str, Any]:
    return {"status": "success", "data": {
        "operatorIdentity": _operator_identity(),
        "version": os.getenv("BACKEND_VERSION", "").strip() or "unknown",
        "gitCommit": _GIT_COMMIT,
        "startedAt": _STARTED_AT,
        "backendTime": datetime.now(timezone.utc).isoformat(),
    }}
