"""
Candle source reconciliation - Phase 5.3.

Diagnostic-only comparison of FYERS historical REST candles against the
live-recorded production DB sources. This module never writes strategy_data.db,
never opens live websocket subscriptions, never places orders, and never imports
StrategyRunner.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import date as _date
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from app.adapters.fyers_adapter import FyersHistoricalDataAdapter
from app.replay import assert_replay_safe
from app.strategy.config import StrategyConfig
from app.strategy.constants import get_index_config
from app.strategy.data_engine import _reject_off_grid, align_and_build_straddle, build_fyers_symbol
from app.strategy.types import IndexType
from db.database import DB_PATH

_IST = ZoneInfo("Asia/Kolkata")
_SESSION_MINUTES = 375
_BACKTESTS_DIR = Path(__file__).resolve().parents[2] / "data" / "backtests"
_COUNT_TABLES = (
    "trades",
    "manual_trades",
    "daily_pnl",
    "strike_state",
    "candles",
    "market_data",
    "strategy_state",
)
_SECONDARY_TABLES = ("signals", "trades", "trade_audit_events", "market_data")


@dataclass(frozen=True)
class ReconcileArgs:
    index: str
    date: str
    warmup_days: int = 0
    strike_label: str | None = None
    timestamp: str | None = None
    output_dir: str | None = None


def _write_json(path: Path, obj: Any) -> None:
    with open(path, "w") as f:
        json.dump(obj, f, indent=2, default=str)


def _db_uri(db_path: Path) -> str:
    return f"file:{db_path.resolve()}?mode=ro"


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(_db_uri(db_path), uri=True)
    conn.row_factory = sqlite3.Row
    # Defense in depth; mode=ro is the actual write block.
    conn.execute("PRAGMA query_only = ON")
    return conn


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name = ?",
        (table,),
    ).fetchone()
    return row is not None


def _row_counts(conn: sqlite3.Connection) -> dict[str, int | None]:
    counts: dict[str, int | None] = {}
    for table in _COUNT_TABLES:
        if not _table_exists(conn, table):
            counts[table] = None
            continue
        counts[table] = int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    return counts


def _warmup_start(target: _date, warmup_days: int) -> _date:
    if warmup_days <= 0:
        return target
    from app.models.nse_holidays import is_nse_holiday

    d = target
    count = 0
    guard = 0
    while count < warmup_days and guard < 60:
        d -= timedelta(days=1)
        guard += 1
        dt = datetime(d.year, d.month, d.day, tzinfo=_IST)
        if d.weekday() < 5 and not is_nse_holiday(dt):
            count += 1
    return d


def _normalize_ts(raw: Any, target_date: str | None = None) -> str | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    if len(s) == 5 and s[2] == ":" and target_date:
        s = f"{target_date}T{s}:00"
    if s.endswith("Z"):
        s = f"{s[:-1]}+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                dt = datetime.strptime(s, fmt)
                break
            except ValueError:
                dt = None  # type: ignore[assignment]
        if dt is None:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_IST)
    dt = dt.astimezone(_IST).replace(second=0, microsecond=0)
    return dt.isoformat()


def _target_time(date: str, timestamp: str | None) -> str:
    return _normalize_ts(timestamp or "09:42", date) or f"{date}T09:42:00+05:30"


def _date_of_ts(ts: str | None) -> str:
    return str(ts or "")[:10]


def _as_candle(row: sqlite3.Row, normalized_ts: str) -> dict[str, Any]:
    return {
        "date": normalized_ts,
        "open": float(row["open"]),
        "high": float(row["high"]),
        "low": float(row["low"]),
        "close": float(row["close"]),
        "volume": int(row["volume"] or 0),
        "_raw_timestamp": row["timestamp"],
    }


def _index_by_normalized(candles: list[dict[str, Any]], target_date: str) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for candle in candles:
        raw_ts = candle.get("date")
        normalized = _normalize_ts(raw_ts, target_date)
        if not normalized or _date_of_ts(normalized) != target_date:
            continue
        c = dict(candle)
        c["date"] = normalized
        c["_raw_timestamp"] = raw_ts
        result[normalized] = c
    return result


def _read_candles_for_symbol(
    conn: sqlite3.Connection,
    symbol: str,
    target_date: str,
) -> dict[str, dict[str, Any]]:
    rows = conn.execute(
        "SELECT symbol, timestamp, open, high, low, close, volume, is_straddle "
        "FROM candles WHERE symbol = ? AND timestamp LIKE ? ORDER BY timestamp",
        (symbol, f"{target_date}%"),
    ).fetchall()
    result: dict[str, dict[str, Any]] = {}
    for row in rows:
        normalized = _normalize_ts(row["timestamp"], target_date)
        if not normalized:
            continue
        result[normalized] = _as_candle(row, normalized)
    return result


def _read_audit_ohlc(
    conn: sqlite3.Connection,
    index: str,
    target_date: str,
) -> dict[float, dict[str, dict[str, Any]]]:
    if not _table_exists(conn, "audit_logs"):
        return {}
    rows = conn.execute(
        "SELECT timestamp, strike_price, ohlc, regime, trade_type, signal "
        "FROM audit_logs WHERE index_name = ? AND (date = ? OR timestamp LIKE ?) "
        "ORDER BY timestamp",
        (index, target_date, f"{target_date}%"),
    ).fetchall()
    result: dict[float, dict[str, dict[str, Any]]] = {}
    for row in rows:
        normalized = _normalize_ts(row["timestamp"], target_date)
        if not normalized:
            continue
        try:
            strike_price = float(row["strike_price"])
            ohlc = json.loads(row["ohlc"] or "{}")
            candle = {
                "date": normalized,
                "open": float(ohlc.get("open", ohlc.get("o"))),
                "high": float(ohlc.get("high", ohlc.get("h"))),
                "low": float(ohlc.get("low", ohlc.get("l"))),
                "close": float(ohlc.get("close", ohlc.get("c"))),
                "volume": int(ohlc.get("volume", ohlc.get("v", 0)) or 0),
                "_raw_timestamp": row["timestamp"],
                "regime": row["regime"],
                "trade_type": row["trade_type"],
                "signal": row["signal"],
            }
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        result.setdefault(strike_price, {})[normalized] = candle
    return result


def _secondary_reference_counts(conn: sqlite3.Connection, target_date: str) -> dict[str, Any]:
    refs: dict[str, Any] = {}
    for table in _SECONDARY_TABLES:
        if not _table_exists(conn, table):
            refs[table] = {"available": False, "rows": None, "usableForOhlc": False}
            continue
        if table == "market_data":
            rows = conn.execute("SELECT key, value, updated_at FROM market_data ORDER BY key").fetchall()
            usable = False
            items = []
            for row in rows:
                value = row["value"]
                parsed = None
                try:
                    parsed = json.loads(value)
                except Exception:
                    parsed = None
                if isinstance(parsed, dict) and any(k in parsed for k in ("open", "high", "low", "close", "c")):
                    usable = True
                items.append({"key": row["key"], "updated_at": row["updated_at"]})
            refs[table] = {
                "available": True,
                "rows": len(rows),
                "usableForOhlc": usable,
                "items": items,
            }
            continue
        ts_col = "created_at" if table == "trade_audit_events" else "timestamp"
        if table == "trades":
            ts_col = "entry_time"
        try:
            count = conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {ts_col} LIKE ?",
                (f"{target_date}%",),
            ).fetchone()[0]
        except sqlite3.OperationalError:
            count = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        refs[table] = {"available": True, "rows": int(count), "usableForOhlc": False}
    return refs


def _classify_delta(delta: float | None) -> str:
    if delta is None:
        return "NOT_COMPARABLE"
    ad = abs(delta)
    if ad == 0:
        return "EXACT"
    if ad <= 0.05:
        return "TINY"
    if ad <= 0.5:
        return "MINOR"
    return "MATERIAL"


def _worst_class(classes: list[str]) -> str:
    order = {
        "EXACT": 0,
        "TINY": 1,
        "MINOR": 2,
        "MATERIAL": 3,
        "NOT_COMPARABLE": 4,
        "MISSING_IN_REST": 5,
        "MISSING_IN_LIVE": 5,
    }
    if not classes:
        return "NOT_COMPARABLE"
    return max(classes, key=lambda c: order.get(c, 99))


def _compare_field(live: dict[str, Any], rest: dict[str, Any], field: str) -> dict[str, Any]:
    lv = live.get(field)
    rv = rest.get(field)
    if lv is None or rv is None:
        return {"live": lv, "rest": rv, "delta": None, "classification": "NOT_COMPARABLE"}
    delta = float(lv) - float(rv)
    return {
        "live": lv,
        "rest": rv,
        "delta": delta,
        "classification": _classify_delta(delta),
    }


def _comparison_row(
    *,
    index: str,
    target_date: str,
    label: str,
    strike_price: float,
    leg: str,
    symbol: str,
    live_source: str,
    rest_source: str,
    live: dict[str, Any] | None,
    rest: dict[str, Any] | None,
    timestamp: str,
) -> dict[str, Any]:
    raw_db_ts = live.get("_raw_timestamp") if live else None
    raw_rest_ts = rest.get("_raw_timestamp") if rest else None
    normalized_db_ts = live.get("date") if live else None
    normalized_rest_ts = rest.get("date") if rest else None

    if live is None:
        fields = {}
        delta_class = "MISSING_IN_LIVE"
        matched_by = "missing_in_live"
    elif rest is None:
        fields = {}
        delta_class = "MISSING_IN_REST"
        matched_by = "missing_in_rest"
    else:
        fields = {f: _compare_field(live, rest, f) for f in ("open", "high", "low", "close", "volume")}
        delta_class = _worst_class([v["classification"] for v in fields.values()])
        matched_by = "exact_normalized_ist_timestamp"

    return {
        "index": index,
        "date": target_date,
        "strikeLabel": label,
        "strikePrice": strike_price,
        "leg": leg,
        "symbol": symbol,
        "liveSourceUsed": live_source,
        "restSourceUsed": rest_source,
        "rawDbTimestamp": raw_db_ts,
        "normalizedDbTimestamp": normalized_db_ts,
        "rawRestTimestamp": raw_rest_ts,
        "normalizedRestTimestamp": normalized_rest_ts,
        "matchedBy": matched_by,
        "matchKey": timestamp,
        "deltaClassification": delta_class,
        "fields": fields,
    }


def _row_close_delta_abs(row: dict[str, Any]) -> float:
    field = row.get("fields", {}).get("close", {})
    delta = field.get("delta")
    return abs(float(delta)) if delta is not None else -1.0


def _summarize_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    compared = [r for r in rows if r["matchedBy"] == "exact_normalized_ist_timestamp"]
    exact = [r for r in compared if r["deltaClassification"] == "EXACT"]
    material = [r for r in compared if r["deltaClassification"] == "MATERIAL"]
    missing_rest = [r for r in rows if r["deltaClassification"] == "MISSING_IN_REST"]
    missing_live = [r for r in rows if r["deltaClassification"] == "MISSING_IN_LIVE"]
    worst = max(compared, key=_row_close_delta_abs) if compared else None
    max_delta_by_field: dict[str, float] = {}
    for row in compared:
        for fname, detail in row.get("fields", {}).items():
            delta = detail.get("delta")
            if delta is None:
                continue
            max_delta_by_field[fname] = max(max_delta_by_field.get(fname, 0.0), abs(float(delta)))
    return {
        "barsCompared": len(compared),
        "exactMatches": len(exact),
        "materialMismatches": len(material),
        "missingInRest": len(missing_rest),
        "missingInLive": len(missing_live),
        "maxDeltaByField": max_delta_by_field,
        "firstMismatch": next((r for r in compared if r["deltaClassification"] != "EXACT"), None),
        "worstMismatch": worst,
    }


def _source_recommendation(status: str, summary: dict[str, Any]) -> dict[str, Any]:
    if status == "SOURCE_UNAVAILABLE":
        return {
            "recommendedPolicy": "HOLD_SOURCE_UNAVAILABLE",
            "why": "No reliable live-recorded candle source was available for reconciliation.",
            "impactOnParity": "parity_validated remains false",
            "impactOnSixMonthBacktest": "REST backtest may run only as exploratory if separately approved",
            "labelingRequired": ["SOURCE_UNAVAILABLE", "trade_simulation_trusted=false", "headline_pnl=null"],
            "unresolvedRisks": ["cannot prove replay candles match live-recorded candles"],
        }
    if summary.get("barsCompared", 0) == 0 or summary.get("missingInRest", 0) > 0:
        return {
            "recommendedPolicy": "HOLD_REST_UNAVAILABLE",
            "why": "Historical REST candles were missing for one or more live-recorded bars.",
            "impactOnParity": "parity_validated remains false",
            "impactOnSixMonthBacktest": "REST backtest cannot be trusted until historical candle fetch succeeds",
            "labelingRequired": ["REST_UNAVAILABLE", "trade_simulation_trusted=false", "headline_pnl=null"],
            "unresolvedRisks": ["REST request failure", "wrong symbol or expiry", "provider historical-data availability"],
        }
    if summary.get("materialMismatches", 0) > 0:
        return {
            "recommendedPolicy": "DUAL_SOURCE_MODE",
            "why": "REST candles differ materially from live-recorded candles.",
            "impactOnParity": "use live-recorded DB candles for parity/golden days",
            "impactOnSixMonthBacktest": "REST can be used only for exploratory historical backtest with source=REST",
            "labelingRequired": ["REST", "LIVE_RECORDED", "MIXED_FORBIDDEN", "sourceMismatchRisk=HIGH"],
            "unresolvedRisks": ["historical REST revision", "live tick-close vs REST bar-close semantics"],
        }
    return {
        "recommendedPolicy": "REST_CANONICAL_WITH_LIVE_RECORDED_CHECK",
        "why": "No material REST vs live-recorded candle mismatch was found in this run.",
        "impactOnParity": "candle source risk reduced for this date only",
        "impactOnSixMonthBacktest": "REST still must be labeled as REST for broader dates",
        "labelingRequired": ["REST", "replayMatchesLiveRecorded=true for this reconciliationRunId"],
        "unresolvedRisks": ["single-date result does not prove all historical dates"],
    }


def _likely_cause(rows: list[dict[str, Any]]) -> dict[str, Any]:
    comparable = [r for r in rows if r["matchedBy"] == "exact_normalized_ist_timestamp"]
    if not rows:
        return {"cause": "UNKNOWN", "confidence": "LOW", "evidence": "No 09:42 rows were available."}
    if any(r["deltaClassification"] in ("MISSING_IN_LIVE", "MISSING_IN_REST") for r in rows):
        return {"cause": "UNKNOWN", "confidence": "LOW", "evidence": "One or more 09:42 rows are missing."}
    if any(r["normalizedDbTimestamp"] != r["normalizedRestTimestamp"] for r in comparable):
        return {
            "cause": "TIMESTAMP_ALIGNMENT_ERROR",
            "confidence": "MEDIUM",
            "evidence": "Normalized DB and REST timestamps differ.",
        }
    material = [r for r in comparable if r["deltaClassification"] == "MATERIAL"]
    if material:
        close_deltas = [_row_close_delta_abs(r) for r in material if _row_close_delta_abs(r) >= 0]
        return {
            "cause": "HISTORICAL_REST_REVISION",
            "confidence": "MEDIUM",
            "evidence": (
                "Exact IST timestamps matched, but OHLC deltas are material. "
                f"Max close delta at 09:42: {max(close_deltas) if close_deltas else None}."
            ),
        }
    return {
        "cause": "NO_MATERIAL_0942_MISMATCH",
        "confidence": "MEDIUM",
        "evidence": "Exact IST timestamps matched and no material 09:42 delta was found.",
    }


async def run_candle_reconciliation(args: ReconcileArgs) -> dict[str, Any]:
    """Run Phase 5.3 candle reconciliation and write candle_reconciliation.json."""
    assert_replay_safe()
    idx = IndexType(args.index)
    cfg = StrategyConfig.load_from_disk(idx)
    idx_cfg = get_index_config(idx)
    tf = cfg.timeframe_minutes or idx_cfg.timeframe_minutes
    expected_bars = _SESSION_MINUTES // tf
    target_d = datetime.strptime(args.date, "%Y-%m-%d").date()
    warmup_start_d = _warmup_start(target_d, args.warmup_days)
    fetch_from = warmup_start_d.strftime("%Y-%m-%d")

    now = datetime.now(_IST)
    run_id = f"reconcile_{idx.value}_{args.date}_{now.strftime('%Y%m%d_%H%M%S')}"
    out_dir = Path(args.output_dir) if args.output_dir else _BACKTESTS_DIR / run_id
    out_dir.mkdir(parents=True, exist_ok=True)

    try:
        from app.models import fyers_model

        fyers_model.load_token()
    except Exception:
        pass

    db_path = Path(DB_PATH).resolve()
    db_uri = _db_uri(db_path)
    warnings: list[str] = []
    comparison_rows: list[dict[str, Any]] = []
    per_strike: list[dict[str, Any]] = []
    audit_refs: dict[float, dict[str, dict[str, Any]]] = {}
    secondary_refs: dict[str, Any] = {}

    conn = _connect_ro(db_path)
    try:
        counts_before = _row_counts(conn)
        audit_refs = _read_audit_ohlc(conn, idx.value, args.date)
        secondary_refs = _secondary_reference_counts(conn, args.date)

        requested = []
        for sc in cfg.strikes:
            if args.strike_label and sc.label != args.strike_label:
                continue
            if not sc.enabled:
                continue
            price = float(sc.price)
            if price <= 0:
                per_strike.append({
                    "label": sc.label,
                    "strikePrice": price,
                    "status": "SKIPPED",
                    "reason": "STRIKE_PRICE_NOT_CONFIGURED",
                })
                warnings.append(f"{sc.label}: strike price not configured; auto-spot unsupported in reconciliation")
                continue
            ce_sym = build_fyers_symbol(idx.value, price, "CE", cfg.expiry_yy, cfg.expiry_mm, cfg.expiry_dd)
            pe_sym = build_fyers_symbol(idx.value, price, "PE", cfg.expiry_yy, cfg.expiry_mm, cfg.expiry_dd)
            requested.append((sc.label, price, ce_sym, pe_sym))

        live_candles_available = False
        live_candle_maps: dict[str, dict[str, dict[str, Any]]] = {}
        stored_straddle_maps: dict[float, dict[str, dict[str, Any]]] = {}
        for _label, price, ce_sym, pe_sym in requested:
            ce_live = _read_candles_for_symbol(conn, ce_sym, args.date)
            pe_live = _read_candles_for_symbol(conn, pe_sym, args.date)
            live_candle_maps[ce_sym] = ce_live
            live_candle_maps[pe_sym] = pe_live
            stored_straddle_maps[price] = _read_candles_for_symbol(conn, f"STRADDLE:{idx.value}:{int(price)}", args.date)
            if ce_live and pe_live:
                live_candles_available = True

        use_live_source = "candles" if live_candles_available else ""
        if not use_live_source and audit_refs:
            use_live_source = "audit_logs"
        if not use_live_source:
            status = "SOURCE_UNAVAILABLE"
            summary = _summarize_rows([])
            counts_after = _row_counts(conn)
            result = {
                "runId": run_id,
                "overallStatus": "UNKNOWN",
                "reason": "SOURCE_UNAVAILABLE",
                "index": idx.value,
                "date": args.date,
                "timeframeMinutes": tf,
                "expectedBars": expected_bars,
                "productionDb": {
                    "path": str(db_path),
                    "openMode": "mode=ro",
                    "writesAllowed": False,
                    "rowCountsBefore": counts_before,
                    "rowCountsAfter": counts_after,
                    "rowCountsUnchanged": counts_before == counts_after,
                },
                "sources": {
                    "rest": "FyersHistoricalDataAdapter.fetch_raw_candles",
                    "live": "SOURCE_UNAVAILABLE",
                    "priority": ["candles", "audit_logs", "signals/trades/trade_audit_events", "market_data"],
                },
                "summary": summary,
                "perStrike": per_strike,
                "perTimestamp": [],
                "mismatch0942": {
                    "timestamp": _target_time(args.date, args.timestamp),
                    "status": "UNKNOWN",
                    "reason": "SOURCE_UNAVAILABLE",
                    "rows": [],
                    "likelyCause": "UNKNOWN",
                    "confidence": "LOW",
                    "evidence": "No reliable live-recorded source was available.",
                },
                "secondaryReferences": secondary_refs,
                "sourceOfTruthRecommendation": _source_recommendation(status, summary),
                "trade_simulation_trusted": False,
                "headline_pnl": None,
                "warnings": warnings + ["No reliable live-recorded candle source found; no values inferred."],
            }
            _write_json(out_dir / "candle_reconciliation.json", result)
            return {"run_id": run_id, "run_dir": str(out_dir), "report": result}

        adapter = FyersHistoricalDataAdapter()
        rest_source = "FyersHistoricalDataAdapter.fetch_raw_candles + _reject_off_grid"
        target_0942 = _target_time(args.date, args.timestamp)

        for label, price, ce_sym, pe_sym in requested:
            try:
                ce_rest_raw = await adapter.fetch_raw_candles(ce_sym, str(tf), fetch_from, args.date)
                pe_rest_raw = await adapter.fetch_raw_candles(pe_sym, str(tf), fetch_from, args.date)
            except Exception as exc:  # noqa: BLE001
                ce_rest_raw, pe_rest_raw = [], []
                warnings.append(f"{label}: REST_FETCH_ERROR {exc}")

            ce_rest = _index_by_normalized(_reject_off_grid(ce_rest_raw, ce_sym, tf) if ce_rest_raw else [], args.date)
            pe_rest = _index_by_normalized(_reject_off_grid(pe_rest_raw, pe_sym, tf) if pe_rest_raw else [], args.date)
            rest_straddle_list, rest_failed = align_and_build_straddle(
                list(ce_rest.values()),
                list(pe_rest.values()),
                label=label,
            )
            rest_straddle = _index_by_normalized(rest_straddle_list, args.date)

            live_source = use_live_source
            if use_live_source == "candles":
                ce_live = live_candle_maps.get(ce_sym, {})
                pe_live = live_candle_maps.get(pe_sym, {})
                live_straddle_list, live_failed = align_and_build_straddle(
                    list(ce_live.values()),
                    list(pe_live.values()),
                    label=label,
                )
                live_straddle = _index_by_normalized(live_straddle_list, args.date)
                timestamps = sorted(set(ce_live) | set(pe_live) | set(ce_rest) | set(pe_rest) | set(live_straddle) | set(rest_straddle))
                for ts in timestamps:
                    comparison_rows.append(_comparison_row(
                        index=idx.value, target_date=args.date, label=label, strike_price=price,
                        leg="CE", symbol=ce_sym, live_source=live_source, rest_source=rest_source,
                        live=ce_live.get(ts), rest=ce_rest.get(ts), timestamp=ts,
                    ))
                    comparison_rows.append(_comparison_row(
                        index=idx.value, target_date=args.date, label=label, strike_price=price,
                        leg="PE", symbol=pe_sym, live_source=live_source, rest_source=rest_source,
                        live=pe_live.get(ts), rest=pe_rest.get(ts), timestamp=ts,
                    ))
                    comparison_rows.append(_comparison_row(
                        index=idx.value, target_date=args.date, label=label, strike_price=price,
                        leg="STRADDLE", symbol=f"RECONSTRUCTED:{idx.value}:{int(price)}",
                        live_source="candles:CE+PE_RECONSTRUCTED", rest_source=f"{rest_source}:CE+PE_RECONSTRUCTED",
                        live=live_straddle.get(ts), rest=rest_straddle.get(ts), timestamp=ts,
                    ))
                strike_rows = [r for r in comparison_rows if r["strikeLabel"] == label]
                ps = _summarize_rows(strike_rows)
                per_strike.append({
                    "label": label,
                    "strikePrice": price,
                    "ceSymbol": ce_sym,
                    "peSymbol": pe_sym,
                    "liveSourceUsed": live_source,
                    "restSourceUsed": rest_source,
                    "liveCeBars": len(ce_live),
                    "livePeBars": len(pe_live),
                    "restCeBars": len(ce_rest),
                    "restPeBars": len(pe_rest),
                    "liveStraddleBars": len(live_straddle),
                    "restStraddleBars": len(rest_straddle),
                    "storedStraddleBars": len(stored_straddle_maps.get(price, {})),
                    "liveAlignmentFailures": live_failed,
                    "restAlignmentFailures": rest_failed,
                    "summary": ps,
                })
            else:
                audit_by_ts = audit_refs.get(price, {})
                timestamps = sorted(set(audit_by_ts) | set(rest_straddle))
                for ts in timestamps:
                    comparison_rows.append(_comparison_row(
                        index=idx.value, target_date=args.date, label=label, strike_price=price,
                        leg="STRADDLE", symbol=f"AUDIT_STRADDLE:{idx.value}:{int(price)}",
                        live_source="audit_logs", rest_source=f"{rest_source}:CE+PE_RECONSTRUCTED",
                        live=audit_by_ts.get(ts), rest=rest_straddle.get(ts), timestamp=ts,
                    ))
                strike_rows = [r for r in comparison_rows if r["strikeLabel"] == label]
                per_strike.append({
                    "label": label,
                    "strikePrice": price,
                    "ceSymbol": ce_sym,
                    "peSymbol": pe_sym,
                    "liveSourceUsed": "audit_logs",
                    "restSourceUsed": rest_source,
                    "auditStraddleBars": len(audit_by_ts),
                    "restStraddleBars": len(rest_straddle),
                    "restAlignmentFailures": rest_failed,
                    "summary": _summarize_rows(strike_rows),
                })

        summary = _summarize_rows(comparison_rows)
        rows_0942 = [r for r in comparison_rows if r["matchKey"] == target_0942]
        cause = _likely_cause(rows_0942)
        counts_after = _row_counts(conn)
    finally:
        conn.close()

    status = "PASS" if summary["materialMismatches"] == 0 and summary["missingInLive"] == 0 and summary["missingInRest"] == 0 else "FAIL"
    if summary["barsCompared"] == 0:
        status = "UNKNOWN"

    report = {
        "runId": run_id,
        "overallStatus": status,
        "index": idx.value,
        "date": args.date,
        "timeframeMinutes": tf,
        "expectedBars": expected_bars,
        "warmupDays": args.warmup_days,
        "warmupStart": fetch_from if args.warmup_days > 0 else None,
        "productionDb": {
            "path": str(db_path),
            "openMode": "mode=ro",
            "writesAllowed": False,
            "rowCountsBefore": counts_before,
            "rowCountsAfter": counts_after,
            "rowCountsUnchanged": counts_before == counts_after,
        },
        "sources": {
            "rest": rest_source,
            "live": use_live_source,
            "priority": ["candles", "audit_logs", "signals/trades/trade_audit_events", "market_data"],
            "candlesSourceUsedFirst": use_live_source == "candles",
            "auditLogsUsedAsFallback": use_live_source == "audit_logs",
            "noSilentSourceMixing": True,
        },
        "summary": summary,
        "perStrike": per_strike,
        "perTimestamp": comparison_rows,
        "mismatch0942": {
            "timestamp": target_0942,
            "status": "UNKNOWN" if cause["cause"] == "UNKNOWN" else ("ANALYZED" if rows_0942 else "UNKNOWN"),
            "rows": rows_0942,
            "likelyCause": cause["cause"],
            "confidence": cause["confidence"],
            "evidence": cause["evidence"],
        },
        "secondaryReferences": secondary_refs,
        "sourceOfTruthRecommendation": _source_recommendation(status, summary),
        "trade_simulation_trusted": False,
        "headline_pnl": None,
        "warnings": warnings,
    }
    _write_json(out_dir / "candle_reconciliation.json", report)
    return {"run_id": run_id, "run_dir": str(out_dir), "report": report}
