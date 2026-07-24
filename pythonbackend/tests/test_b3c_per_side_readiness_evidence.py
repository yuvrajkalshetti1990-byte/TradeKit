"""Project B3C — per-side reconciliation readiness EVIDENCE (additive; not a decision).

_reconciliation_per_side surfaces each side's persisted verdict via the fail-closed
per-side gate, alongside (not replacing) the account-level readiness step. It does NOT
change any block decision — that switch is B3D. Fail-closed: no per-side row → blocked.
"""

import os
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.fixture()
def _tmp_db(monkeypatch):
    import db.database as dbmod
    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmp.close()
    monkeypatch.setattr(dbmod, "DB_PATH", tmp.name, raising=False)
    yield tmp.name
    try:
        os.unlink(tmp.name)
    except OSError:
        pass


@pytest.mark.asyncio
async def test_reconciliation_per_side_evidence_is_failclosed(_tmp_db):
    from db.database import init_db
    from db.live_models import save_reconciliation_state
    from app.services.live_preparation import _reconciliation_per_side
    from datetime import datetime, timezone

    await init_db()
    # Only SHORT has a fresh per-side CLEAN row; LONG has none → fail-closed blocked.
    await save_reconciliation_state({
        "broker": "ZERODHA", "strategy_side": "SHORT", "status": "CLEAN",
        "blocking_reasons": [], "reason": "CLEAN",
        "checked_at": datetime.now(timezone.utc).isoformat()})
    ev = await _reconciliation_per_side()
    assert ev["SHORT"]["blocked"] is False
    assert ev["LONG"]["blocked"] is True
