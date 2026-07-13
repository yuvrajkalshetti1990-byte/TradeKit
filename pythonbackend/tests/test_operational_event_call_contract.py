"""
Contract guard for save_operational_event call sites (2026-07-13 P0 follow-up).

The signature (db/audit.py) is:
    save_operational_event(event_type, index_name=None, strike_label=None,
                           message=None, details=None)

Three call sites passed `severity=` / `metadata=` — parameters that do NOT
exist — so the two most important operational events (AUTH_FAILURE during
broker reconciliation, CLOUDFLARE_BLOCK on quotes) raised TypeError instead
of persisting. On 2026-07-13 the token was expired ALL DAY and the DB holds
ZERO AUTH_FAILURE events — this contract keeps that from coming back.
"""

import inspect
import re
from pathlib import Path

import pytest

from db.audit import save_operational_event

_BACKEND = Path(__file__).resolve().parents[1]


def test_signature_binds_valid_kwargs_and_rejects_legacy_ones():
    sig = inspect.signature(save_operational_event)
    # The supported contract:
    sig.bind(event_type="X", index_name="NIFTY", message="m",
             details={"severity": "CRITICAL"})
    # The legacy kwargs that silently killed events:
    with pytest.raises(TypeError):
        sig.bind(event_type="X", severity="CRITICAL", message="m")
    with pytest.raises(TypeError):
        sig.bind(event_type="X", message="m", metadata={})


@pytest.mark.parametrize("rel_path", [
    "app/strategy/strategy_runner.py",
    "app/models/fyers_model.py",
    "app/strategy/bar_processor.py",
    "app/strategy/recovery_service.py",
])
def test_no_call_site_uses_severity_or_metadata_kwargs(rel_path):
    src = (_BACKEND / rel_path).read_text()
    # Examine the 8 lines following every save_operational_event( call.
    for m in re.finditer(r"save_operational_event\(", src):
        window = src[m.end():m.end() + 400].splitlines()[:8]
        block = "\n".join(window)
        assert "severity=" not in block, f"{rel_path}: legacy severity= kwarg"
        assert "metadata=" not in block, f"{rel_path}: legacy metadata= kwarg"
