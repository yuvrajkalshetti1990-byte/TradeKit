"""
last_session_date correctness after post-market bootstrap.

Rule under test (strategy_runner._persist_bootstrap_strike_state):
    last_session_date (= MAX(date) FROM strike_state, surfaced by the offline
    /table-snapshot branch) must advance to today ONLY when today's candles
    were genuinely loaded into the strike buffers AND indicator state is
    populated. It must never advance on failed backfill, tick-only state, or
    by fiat.
"""
from __future__ import annotations

import sys
import types
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import app.strategy.strategy_runner as sr  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")


# ---------------------------------------------------------------------------
# Async fixture: isolate DB to temp file per test (same pattern as
# test_strategy_row_risk_controls.py)
# ---------------------------------------------------------------------------
@pytest_asyncio.fixture(autouse=True)
async def _isolate_db(tmp_path, monkeypatch):
    import db.database as _db_mod
    tmp_db = tmp_path / "test_last_session_date.db"
    monkeypatch.setattr(_db_mod, "DB_PATH", tmp_db)
    await _db_mod.init_db()
    yield tmp_db


# ---------------------------------------------------------------------------
# Stub helpers
# ---------------------------------------------------------------------------
def _bars(end_dt: datetime, n: int = 3, tf_min: int = 3) -> list[dict]:
    """n straddle bars ending at end_dt on the 3-min grid."""
    return [
        {"date": (end_dt - timedelta(minutes=tf_min * (n - 1 - i))).isoformat(),
         "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5, "volume": 10}
        for i in range(n)
    ]


def _strike(price: float, with_indicators: bool = True) -> types.SimpleNamespace:
    ind = types.SimpleNamespace(has_values=lambda: True) if with_indicators else None
    return types.SimpleNamespace(
        strike_price=price,
        indicators=ind,
        to_dict=lambda: {"label": "S3", "strikePrice": price, "close": 100.5,
                         "indicators": {"rsi": 55.0, "adx": 22.0}},
    )


def _runner(strikes: dict, buffers: dict) -> types.SimpleNamespace:
    return types.SimpleNamespace(strikes=strikes, _strike_buffers=buffers)


LBL = "S3"  # label identity is irrelevant to the helper; any hashable key works


# ---------------------------------------------------------------------------
# 1. Post-market successful bootstrap: today's candles + indicators → persisted,
#    and the offline snapshot source reports today as last_session_date.
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_successful_bootstrap_advances_session_date():
    from db.models import save_strike_state, load_last_session_snapshot

    now = datetime.now(IST)
    today_str = now.strftime("%Y-%m-%d")
    yesterday_str = (now - timedelta(days=1)).strftime("%Y-%m-%d")

    # Pre-existing prior-session row (the stale state).
    await save_strike_state(23400.0, {"label": "S3", "indicators": {"rsi": 50.0}}, yesterday_str)
    last_date, _ = await load_last_session_snapshot()
    assert last_date == yesterday_str

    runner = _runner({LBL: _strike(23400.0)}, {LBL: _bars(now)})
    saved = await sr.StrategyRunner._persist_bootstrap_strike_state(runner)

    assert saved == 1
    last_date, rows = await load_last_session_snapshot()
    assert last_date == today_str
    assert rows and rows[0]["strike_price"] == 23400.0
    assert rows[0]["data"]["indicators"]["rsi"] == 55.0


# ---------------------------------------------------------------------------
# 2. Failed backfill (no today candles): session date must NOT advance.
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_failed_backfill_does_not_advance_session_date():
    from db.models import save_strike_state, load_last_session_snapshot

    now = datetime.now(IST)
    yesterday = now - timedelta(days=1)
    yesterday_str = yesterday.strftime("%Y-%m-%d")
    await save_strike_state(23400.0, {"label": "S3"}, yesterday_str)

    # Buffer ends on the PRIOR session — backfill did not load today.
    runner = _runner({LBL: _strike(23400.0)}, {LBL: _bars(yesterday)})
    saved = await sr.StrategyRunner._persist_bootstrap_strike_state(runner)

    assert saved == 0
    last_date, _ = await load_last_session_snapshot()
    assert last_date == yesterday_str  # preserved, not faked


@pytest.mark.asyncio
async def test_indicators_missing_does_not_advance_session_date():
    from db.models import load_last_session_snapshot

    now = datetime.now(IST)
    # Today's candles loaded but indicator bootstrap failed (indicators=None).
    runner = _runner({LBL: _strike(23400.0, with_indicators=False)}, {LBL: _bars(now)})
    saved = await sr.StrategyRunner._persist_bootstrap_strike_state(runner)

    assert saved == 0
    last_date, _ = await load_last_session_snapshot()
    assert last_date is None  # nothing was ever persisted — honest null


# ---------------------------------------------------------------------------
# 3. Tick-only state (LTP exists, no candle buffer): must NOT advance.
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_tick_only_state_does_not_advance_session_date():
    from db.models import load_last_session_snapshot

    runner = _runner({LBL: _strike(23400.0)}, {LBL: []})  # empty candle buffer
    saved = await sr.StrategyRunner._persist_bootstrap_strike_state(runner)

    assert saved == 0
    last_date, _ = await load_last_session_snapshot()
    assert last_date is None


@pytest.mark.asyncio
async def test_unparseable_bar_timestamp_is_skipped():
    runner = _runner({LBL: _strike(23400.0)}, {LBL: [{"date": "garbage"}]})
    saved = await sr.StrategyRunner._persist_bootstrap_strike_state(runner)
    assert saved == 0


# ---------------------------------------------------------------------------
# 4. Normal live candle flow still persists session state: _process_bar's
#    per-bar save_strike_state ownership is unchanged (source-level guard —
#    running a full live bar requires broker I/O).
# ---------------------------------------------------------------------------
def test_process_bar_still_owns_per_bar_persistence():
    import inspect
    # Phase 7: _process_bar logic lives in BarProcessor (runner delegates).
    from app.strategy.bar_processor import BarProcessor
    src = inspect.getsource(BarProcessor._process_bar)
    assert "save_strike_state(" in src, (
        "_process_bar no longer persists strike_state per bar — "
        "live-session last_session_date ownership broken"
    )


# ---------------------------------------------------------------------------
# Backfill wiring: _backfill_strikes must call the bootstrap persister.
# ---------------------------------------------------------------------------
def test_backfill_calls_bootstrap_persist():
    import inspect
    # Phase 7: _backfill_strikes logic lives in BarProcessor (runner delegates).
    from app.strategy.bar_processor import BarProcessor
    src = inspect.getsource(BarProcessor._backfill_strikes)
    assert "_persist_bootstrap_strike_state(" in src
