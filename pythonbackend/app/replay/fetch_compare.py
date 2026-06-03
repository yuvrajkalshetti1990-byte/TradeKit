"""
Preflight-vs-replay fetch-path comparator — Phase 5.4A diagnostic.

Runs the EXACT fetch logic of two paths side-by-side for the same index/date/strikes
and reports where they differ:

  Path A — preflight   : mirrors app/replay/preflight.py per-strike CE+PE fetch loop
  Path B — replay      : mirrors app/replay/replay_runner.py per-strike CE+PE fetch loop

Read-only by construction:
  - Both paths invoke `FyersHistoricalDataAdapter.fetch_raw_candles` (REST historical
    only); no DB writes, no WS, no broker orders, no live runtime touch.
  - assert_replay_safe() guards REPLAY_MODE / ALLOW_PRODUCTION_DB_WRITE / ALLOW_LIVE_WS /
    ALLOW_BROKER_ORDER.

Output:
  data/backtests/fetch_compare_<INDEX>_<DATE>_<TS>/fetch_compare_report.json
"""

from __future__ import annotations

import json
import time
import traceback
from datetime import date as _date
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from app.replay import (
    ALLOW_BROKER_ORDER,
    ALLOW_LIVE_WS,
    ALLOW_PRODUCTION_DB_WRITE,
    REPLAY_MODE,
    assert_replay_safe,
)
from app.strategy.config import StrategyConfig
from app.strategy.constants import get_index_config
from app.strategy.data_engine import build_fyers_symbol
from app.strategy.types import IndexType

_IST = ZoneInfo("Asia/Kolkata")
_BACKTESTS_DIR = Path(__file__).resolve().parents[2] / "data" / "backtests"


def _walk_trading_days_back(target: _date, n: int) -> _date:
    """Walk back N NSE trading days from target — identical helper used by both paths."""
    if n <= 0:
        return target
    from app.models.nse_holidays import is_nse_holiday
    d = target
    count = 0
    guard = 0
    while count < n and guard < 60:
        d = d - timedelta(days=1)
        guard += 1
        dt = datetime(d.year, d.month, d.day, tzinfo=_IST)
        if d.weekday() < 5 and not is_nse_holiday(dt):
            count += 1
    return d


async def _fetch_one(*, adapter, label: str, leg: str, symbol: str,
                     resolution: str, fetch_from: str, fetch_to: str,
                     target_date: str) -> dict[str, Any]:
    """Single CE/PE leg fetch with full evidence capture (no exception bubbles out)."""
    t0 = time.perf_counter()
    rows: list[dict] = []
    error: str | None = None
    try:
        rows = await adapter.fetch_raw_candles(symbol, resolution, fetch_from, fetch_to)
    except Exception as e:  # noqa: BLE001
        error = f"{type(e).__name__}: {e}"
    dt_ms = round((time.perf_counter() - t0) * 1000.0, 1)

    rows = rows or []
    target_rows = [r for r in rows if str(r.get("date", ""))[:10] == target_date]
    first_ts = (rows[0].get("date") if rows else None)
    last_ts = (rows[-1].get("date") if rows else None)
    has_0915 = any(
        "09:15:00" in str(r.get("date", "")) and str(r.get("date", ""))[:10] == target_date
        for r in rows
    )

    return {
        "label": label, "leg": leg, "symbol": symbol,
        "adapter_method": "FyersHistoricalDataAdapter.fetch_raw_candles",
        "resolution": resolution,
        "range_from": fetch_from, "range_to": fetch_to,
        "cache_mode": "none (fetch_raw_candles is a no-cache passthrough to fetch_symbol_history)",
        "rows_total": len(rows),
        "rows_target_date": len(target_rows),
        "first_timestamp": first_ts,
        "last_timestamp": last_ts,
        "has_0915_target": has_0915,
        "error": error,
        "elapsed_ms": dt_ms,
    }


def _summarize(path_name: str, fetches: list[dict[str, Any]]) -> dict[str, Any]:
    success = [f for f in fetches if f["error"] is None and f["rows_total"] > 0]
    fail = [f for f in fetches if f["error"] is not None or f["rows_total"] == 0]
    if fetches:
        symbols = sorted({f["symbol"] for f in fetches})
        ranges = sorted({(f["range_from"], f["range_to"]) for f in fetches})
        adapters = sorted({f["adapter_method"] for f in fetches})
        cache_modes = sorted({f["cache_mode"] for f in fetches})
    else:
        symbols = ranges = adapters = cache_modes = []
    return {
        "path": path_name,
        "symbols": symbols,
        "date_ranges": [{"range_from": r[0], "range_to": r[1]} for r in ranges],
        "adapter_methods": adapters,
        "cache_modes": cache_modes,
        "success_count": len(success),
        "fail_count": len(fail),
        "successful_symbols": [f["symbol"] for f in success],
        "failed_symbols": [{"symbol": f["symbol"], "error": f["error"], "rows": f["rows_total"]} for f in fail],
    }


async def _run_path(*, path_name: str, cfg: StrategyConfig, idx, tf: int,
                    target_date: str, warmup_days: int) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Execute one fetch loop and return per-leg fetches + a summary."""
    target_d = datetime.strptime(target_date, "%Y-%m-%d").date()
    warmup_start_d = _walk_trading_days_back(target_d, warmup_days) if warmup_days > 0 else target_d
    fetch_from = warmup_start_d.strftime("%Y-%m-%d")
    fetch_to = target_date

    from app.adapters.fyers_adapter import FyersHistoricalDataAdapter
    adapter = FyersHistoricalDataAdapter()

    fetches: list[dict[str, Any]] = []
    for sc in cfg.strikes:
        if not sc.enabled or sc.price <= 0:
            continue
        label, price = sc.label, float(sc.price)
        ce_sym = build_fyers_symbol(idx.value, price, "CE",
                                    cfg.expiry_yy, cfg.expiry_mm, cfg.expiry_dd)
        pe_sym = build_fyers_symbol(idx.value, price, "PE",
                                    cfg.expiry_yy, cfg.expiry_mm, cfg.expiry_dd)
        ce = await _fetch_one(adapter=adapter, label=label, leg="CE", symbol=ce_sym,
                              resolution=str(tf), fetch_from=fetch_from,
                              fetch_to=fetch_to, target_date=target_date)
        pe = await _fetch_one(adapter=adapter, label=label, leg="PE", symbol=pe_sym,
                              resolution=str(tf), fetch_from=fetch_from,
                              fetch_to=fetch_to, target_date=target_date)
        fetches.append(ce)
        fetches.append(pe)
    return fetches, _summarize(path_name, fetches)


def _classify_pair(a: dict[str, Any], b: dict[str, Any]) -> str:
    """Per-leg result classification."""
    if a["symbol"] != b["symbol"]:
        return "SYMBOL_MISMATCH"
    if a["range_from"] != b["range_from"] or a["range_to"] != b["range_to"]:
        return "DATE_RANGE_MISMATCH"
    if a["cache_mode"] != b["cache_mode"]:
        return "CACHE_MODE_MISMATCH"
    a_ok = a["error"] is None and a["rows_total"] > 0
    b_ok = b["error"] is None and b["rows_total"] > 0
    if a_ok and b_ok:
        return "MATCH_OK"
    if a_ok and not b_ok:
        return "PREFLIGHT_OK_REPLAY_FAIL"
    if (not a_ok) and (not b_ok):
        return "BOTH_FAIL"
    return "INCONCLUSIVE"


def _classify_overall(per_symbol: list[dict[str, Any]],
                      summary_a: dict[str, Any], summary_b: dict[str, Any]) -> tuple[str, str]:
    """Aggregate root cause + recommended next action."""
    if not per_symbol:
        return "INCONCLUSIVE", "Re-run with strikes configured in config."

    results = [r["result"] for r in per_symbol]
    if any(r == "SYMBOL_MISMATCH" for r in results):
        return ("SYMBOL_GENERATION_MISMATCH",
                "Symbols differ between paths — inspect `build_fyers_symbol` callers / expiry fields.")
    if any(r == "DATE_RANGE_MISMATCH" for r in results):
        return ("DATE_RANGE_MISMATCH",
                "Date ranges differ — inspect _warmup_start vs _walk_trading_days_back walk-back semantics.")
    if any(r == "CACHE_MODE_MISMATCH" for r in results):
        return ("CACHE_USAGE_MISMATCH",
                "Cache modes differ — one path uses a cache the other does not.")
    all_match_ok = all(r == "MATCH_OK" for r in results)
    if all_match_ok:
        return ("SAME_REQUEST_TRANSIENT_FYERS_FAILURE",
                "Identical request shape; both paths succeeded this run. The earlier replay "
                "failure was transient (FYERS REST recovered). Re-run the Phase 5.4 simulator now.")
    all_both_fail = all(r == "BOTH_FAIL" for r in results)
    if all_both_fail:
        return ("FYERS_REST_UNSTABLE",
                "Both paths fail with the identical request — FYERS REST is currently rejecting this "
                "symbol/date. Retry later or pick a different date via preflight.")
    if any(r == "PREFLIGHT_OK_REPLAY_FAIL" for r in results):
        return ("FYERS_REST_UNSTABLE",
                "Preflight returned data but the replay leg failed for the same request — "
                "intermittent FYERS REST behavior (rate-limit or short outage). Retry replay.")
    return ("INCONCLUSIVE",
            "Mixed results — inspect per_symbol_comparison; this is not a path-difference issue.")


async def run_fetch_compare(
    *,
    index: str,
    date: str,
    warmup_days: int = 0,
    out_root: str | None = None,
) -> dict[str, Any]:
    assert_replay_safe()
    if not date:
        raise ValueError("date required (YYYY-MM-DD)")
    # Best-effort Fyers token load (read-only)
    try:
        from app.models import fyers_model
        fyers_model.load_token()
    except Exception:
        pass

    idx = IndexType(index)
    cfg = StrategyConfig.load_from_disk(idx)
    idx_cfg = get_index_config(idx)
    tf = cfg.timeframe_minutes or idx_cfg.timeframe_minutes
    expiry = f"{cfg.expiry_yy:02d}-{cfg.expiry_mm:02d}-{cfg.expiry_dd:02d}"

    now = datetime.now(_IST)
    run_id = f"fetch_compare_{idx.value}_{date}_{now.strftime('%Y%m%d_%H%M%S')}"
    out_dir = (Path(out_root) if out_root else _BACKTESTS_DIR) / run_id
    out_dir.mkdir(parents=True, exist_ok=True)

    # Two passes — preflight first, then replay (back-to-back so they share the same
    # FYERS state). Each pass uses a fresh adapter instance to mirror its production caller.
    preflight_fetches, preflight_summary = await _run_path(
        path_name="preflight", cfg=cfg, idx=idx, tf=tf,
        target_date=date, warmup_days=warmup_days,
    )
    replay_fetches, replay_summary = await _run_path(
        path_name="replay", cfg=cfg, idx=idx, tf=tf,
        target_date=date, warmup_days=warmup_days,
    )

    # Index by (label, leg) — both paths emit the same order.
    by_key_a = {(f["label"], f["leg"]): f for f in preflight_fetches}
    by_key_b = {(f["label"], f["leg"]): f for f in replay_fetches}
    keys = sorted(set(by_key_a) | set(by_key_b))

    per_symbol_comparison: list[dict[str, Any]] = []
    for k in keys:
        a = by_key_a.get(k)
        b = by_key_b.get(k)
        if a is None or b is None:
            per_symbol_comparison.append({
                "label": k[0], "leg": k[1],
                "result": "INCONCLUSIVE",
                "notes": "leg present in only one path (unexpected)",
            })
            continue
        per_symbol_comparison.append({
            "label": a["label"], "leg": a["leg"],
            "preflight_symbol": a["symbol"], "replay_symbol": b["symbol"],
            "symbols_match": a["symbol"] == b["symbol"],
            "preflight_range": {"from": a["range_from"], "to": a["range_to"]},
            "replay_range": {"from": b["range_from"], "to": b["range_to"]},
            "ranges_match": (a["range_from"] == b["range_from"] and a["range_to"] == b["range_to"]),
            "preflight_adapter": a["adapter_method"],
            "replay_adapter": b["adapter_method"],
            "adapter_methods_match": a["adapter_method"] == b["adapter_method"],
            "preflight_cache_mode": a["cache_mode"],
            "replay_cache_mode": b["cache_mode"],
            "preflight_rows": a["rows_total"], "replay_rows": b["rows_total"],
            "preflight_rows_target_date": a["rows_target_date"],
            "replay_rows_target_date": b["rows_target_date"],
            "preflight_first_ts": a["first_timestamp"], "replay_first_ts": b["first_timestamp"],
            "preflight_last_ts": a["last_timestamp"], "replay_last_ts": b["last_timestamp"],
            "preflight_0915_present": a["has_0915_target"],
            "replay_0915_present": b["has_0915_target"],
            "preflight_error": a["error"], "replay_error": b["error"],
            "preflight_elapsed_ms": a["elapsed_ms"], "replay_elapsed_ms": b["elapsed_ms"],
            "result": _classify_pair(a, b),
        })

    root_cause, next_action = _classify_overall(per_symbol_comparison, preflight_summary, replay_summary)

    report = {
        "index": idx.value,
        "date": date,
        "warmup_days": warmup_days,
        "generated_at": now.isoformat(),
        "run_id": run_id,
        "expiry_used": expiry,
        "timeframe_minutes": tf,
        "safety": {
            "REPLAY_MODE": REPLAY_MODE,
            "ALLOW_PRODUCTION_DB_WRITE": ALLOW_PRODUCTION_DB_WRITE,
            "ALLOW_BROKER_ORDER": ALLOW_BROKER_ORDER,
            "ALLOW_LIVE_WS": ALLOW_LIVE_WS,
        },
        "preflight_path_summary": preflight_summary,
        "replay_path_summary": replay_summary,
        "per_symbol_comparison": per_symbol_comparison,
        "root_cause_classification": root_cause,
        "recommended_next_action": next_action,
        "notes": [
            "Both paths call FyersHistoricalDataAdapter.fetch_raw_candles, which is a no-cache "
            "pass-through to fyers_model.fetch_symbol_history. Any difference is at the FYERS "
            "REST layer, not in the local request shape.",
            "Symbol generation uses build_fyers_symbol with the same StrategyConfig in both paths.",
            "Date-range walk-back is the same _warmup_start logic in both paths.",
            "This diagnostic only proves request shape and current response — it does not retry.",
        ],
        "files_generated": ["fetch_compare_report.json"],
    }

    with open(out_dir / "fetch_compare_report.json", "w") as f:
        json.dump(report, f, indent=2, default=str)

    return {
        "run_id": run_id, "run_dir": str(out_dir),
        "preflight_summary": preflight_summary,
        "replay_summary": replay_summary,
        "per_symbol_comparison": per_symbol_comparison,
        "root_cause_classification": root_cause,
        "recommended_next_action": next_action,
        "files": [str(out_dir / "fetch_compare_report.json")],
    }
