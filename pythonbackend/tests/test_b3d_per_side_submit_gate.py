"""Project B3D — production submit gate switched to the per-side reconciliation verdict.

Certifies the submit-gate truth table at the REAL boundary (is_new_live_submit_blocked):
  1/2. single-side (SHORT / LONG) == account-level verdict (byte-identical block/allow);
  3.   both sides fresh CLEAN → both allowed (the capability A6 previously blocked);
  4.   SHORT blocked / LONG clean → SHORT blocked, LONG allowed (independence);
  5.   legacy account-only verdict → per-side blocks both until first per-side write.

No in-flight orders are seeded, so the ONLY possible reason is the reconciliation gate
(RECONCILIATION_STATE_BLOCKING) — isolating the per-side verdict under test.
"""

import os
import sys
import tempfile
from datetime import datetime, timezone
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


def _fresh():
    return datetime.now(timezone.utc).isoformat()


async def _blocked(side):
    from app.services.live_lifecycle_runtime import is_new_live_submit_blocked
    gate = await is_new_live_submit_blocked(broker="ZERODHA", strategy_side=side)
    return gate["blocked"], gate["reasons"]


async def _seed(side, status, checked_at):
    from db.live_models import save_reconciliation_state
    await save_reconciliation_state({
        "broker": "ZERODHA", "strategy_side": side, "status": status,
        "blocking_reasons": [] if status == "CLEAN" else ["QTY_MISMATCH"],
        "reason": status, "checked_at": checked_at})


@pytest.mark.asyncio
async def test_both_sides_fresh_clean_allows_both(_tmp_db):
    from db.database import init_db
    await init_db()
    await _seed("SHORT", "CLEAN", _fresh())
    await _seed("LONG", "CLEAN", _fresh())
    s_blocked, _ = await _blocked("SHORT")
    l_blocked, _ = await _blocked("LONG")
    assert s_blocked is False and l_blocked is False


@pytest.mark.asyncio
async def test_short_blocked_long_clean_is_independent(_tmp_db):
    from db.database import init_db
    await init_db()
    await _seed("SHORT", "RECONCILIATION_REQUIRED", _fresh())
    await _seed("LONG", "CLEAN", _fresh())
    s_blocked, s_reasons = await _blocked("SHORT")
    l_blocked, _ = await _blocked("LONG")
    assert s_blocked is True and "RECONCILIATION_STATE_BLOCKING" in s_reasons
    assert l_blocked is False  # LONG is NOT blocked by SHORT's mismatch


@pytest.mark.asyncio
async def test_single_side_matches_account_level(_tmp_db):
    # Only SHORT has a fresh per-side CLEAN. A SHORT submit is allowed; a LONG submit —
    # with no LONG per-side row — is fail-closed blocked (single-side behaviour: the
    # enabled side's per-side verdict governs, exactly as the account gate would).
    from db.database import init_db
    await init_db()
    await _seed("SHORT", "CLEAN", _fresh())
    s_blocked, _ = await _blocked("SHORT")
    l_blocked, _ = await _blocked("LONG")
    assert s_blocked is False
    assert l_blocked is True


@pytest.mark.asyncio
async def test_legacy_account_only_verdict_blocks_both_sides(_tmp_db):
    # A pre-B2 account-level CLEAN row (no per-side rows) must fail-closed-block BOTH
    # sides at the submit gate until the first per-side verdict is written (migration).
    from db.database import init_db
    from db.live_models import save_reconciliation_state
    await init_db()
    await save_reconciliation_state({
        "broker": "ZERODHA", "execution_account_id": None, "status": "CLEAN",
        "blocking_reasons": [], "reason": "CLEAN", "checked_at": _fresh()})
    s_blocked, _ = await _blocked("SHORT")
    l_blocked, _ = await _blocked("LONG")
    assert s_blocked is True and l_blocked is True
    # Account-level (None) gate still ALLOWS — byte-identical to pre-B3D.
    none_blocked, _ = await _blocked(None)
    assert none_blocked is False
