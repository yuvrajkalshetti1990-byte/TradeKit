"""
Replay runner — Phase 5.2 (isolated, read-only).

Orchestrates a target-day replay with multi-day warmup:
  load config -> compute warmup window -> fetch CE/PE over [warmup_start, target]
  (FyersHistoricalDataAdapter) -> reject off-grid -> build straddle -> split
  warmup/target -> data quality -> indicator replay (warmed) -> indicator parity
  (strict vs reference_pine on target bars) -> orchestration parity -> signal parity
  (replay vs production audit_logs, read-only) -> write JSON.

Hard isolation (unchanged from 5.1):
  - No db.models write functions / trade_state.record_*.
  - No fetch_strike_candles (it writes the production candles table).
  - No StrategyRunner. No orders. No websocket.
  - audit_logs is read via sqlite mode=ro (physically cannot write).

Phase 5.2 never emits trusted trades: trade_simulation_trusted=False, headline_pnl=null.
"""

from __future__ import annotations

import json
import sys
from dataclasses import asdict
from datetime import date as _date
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from app.replay import (
    ALLOW_BROKER_ORDER,
    ALLOW_LIVE_WS,
    ALLOW_PRODUCTION_DB_WRITE,
    REPLAY_MODE,
    assert_replay_safe,
)
from app.replay.data_quality import aggregate_data_quality, build_strike_quality
from app.replay.indicator_replay import replay_strike_indicators
from app.replay.models import (
    IndicatorReplay,
    ReplayInput,
    ReplayReport,
    RunMetadata,
    StrikeIndicatorReplay,
)
from app.replay.orchestration import build_orchestration_parity, compute_strike_signals
from app.replay.parity_gate import run_parity_gate
from app.replay.signal_parity import run_signal_parity
from app.replay.trade_simulator import (
    SIMULATOR_LIMITATIONS,
    build_trade_summary,
    simulate_strike_trades,
)
from app.strategy.config import StrategyConfig
from app.strategy.constants import get_index_config
from app.strategy.data_engine import (
    _reject_off_grid,
    align_and_build_straddle,
    build_fyers_symbol,
)
from app.strategy.types import IndexType

_IST = ZoneInfo("Asia/Kolkata")
_BACKTESTS_DIR = Path(__file__).resolve().parents[2] / "data" / "backtests"
_FIXTURES_DIR = _BACKTESTS_DIR / "fixtures"
_SESSION_MINUTES = 375


def _write_json(path: Path, obj) -> None:
    with open(path, "w") as f:
        json.dump(obj, f, indent=2, default=str)


def _warmup_start(target: _date, warmup_days: int) -> _date:
    """Walk back `warmup_days` NSE trading days from target (skip weekends/holidays)."""
    if warmup_days <= 0:
        return target
    from app.models.nse_holidays import is_nse_holiday
    d = target
    count = 0
    guard = 0
    while count < warmup_days and guard < 60:
        d = d - timedelta(days=1)
        guard += 1
        dt = datetime(d.year, d.month, d.day, tzinfo=_IST)
        if d.weekday() < 5 and not is_nse_holiday(dt):
            count += 1
    return d


def _date_of(candle: dict) -> str:
    return str(candle.get("date", ""))[:10]


async def run_replay(
    index: str = "NIFTY",
    date: str = "",
    warmup_days: int = 0,
    golden: str | None = None,
    out_root: str | None = None,
    cli_args: dict | None = None,
    simulate_trades: bool = False,
    fill_model: str = "SIGNAL_CLOSE",
    strikes_override: list[dict] | None = None,
    expiry_override: tuple[int, int, int] | None = None,
) -> dict:
    """Run a target-day isolated replay with warmup; write Phase 5.2 output JSON.

    Daily-moneyness replay (Replay-1/2): the weekly batch passes
    ``strikes_override`` (list of {label, price, enabled}) and ``expiry_override``
    ((yy, mm, dd)) so each replay date uses ITS OWN resolved S1-S5 ladder and
    expiry instead of the static config strikes. Overrides are applied to the
    in-memory StrategyConfig copy only — never saved to disk (no hot-reload, no
    config mutation on disk). When both are None this behaves exactly as before.
    """
    assert_replay_safe()
    if not date:
        raise ValueError("date is required (YYYY-MM-DD)")

    try:
        from app.models import fyers_model
        fyers_model.load_token()
    except Exception:
        pass

    idx = IndexType(index)
    cfg = StrategyConfig.load_from_disk(idx)

    # ── Daily-moneyness overrides (in-memory only; never persisted) ─────────────
    if expiry_override is not None:
        cfg.expiry_yy, cfg.expiry_mm, cfg.expiry_dd = expiry_override
    if strikes_override is not None:
        by_label = {str(s["label"]): s for s in strikes_override}
        for sc in cfg.strikes:
            ov = by_label.get(sc.label)
            if ov is not None:
                sc.price = float(ov["price"])
                sc.enabled = bool(ov.get("enabled", True))

    idx_cfg = get_index_config(idx)
    lot_size = idx_cfg.lot_size

    tf = cfg.timeframe_minutes or idx_cfg.timeframe_minutes
    expected_bars = _SESSION_MINUTES // tf
    ema_length = cfg.visuals.ema_period
    vwma_length = cfg.visuals.vwma_length
    st_factor = cfg.visuals.supertrend_factor
    st_period = cfg.visuals.supertrend_period
    expiry = f"{cfg.expiry_yy:02d}-{cfg.expiry_mm:02d}-{cfg.expiry_dd:02d}"

    target_d = datetime.strptime(date, "%Y-%m-%d").date()
    warmup_start_d = _warmup_start(target_d, warmup_days)
    fetch_from = warmup_start_d.strftime("%Y-%m-%d")
    fetch_to = date

    now = datetime.now(_IST)
    run_id = f"replay_{idx.value}_{date}_{now.strftime('%Y%m%d_%H%M%S')}"
    out_dir = (Path(out_root) if out_root else _BACKTESTS_DIR) / run_id
    out_dir.mkdir(parents=True, exist_ok=True)

    from app.adapters.fyers_adapter import FyersHistoricalDataAdapter
    adapter = FyersHistoricalDataAdapter()

    symbols_requested: list[str] = []
    loaded: list[dict] = []

    for sc in cfg.strikes:
        if not sc.enabled:
            continue
        label, price = sc.label, float(sc.price)
        if price <= 0:
            loaded.append({"label": label, "price": price, "ce_symbol": "", "pe_symbol": "",
                           "full_straddle": [], "target_straddle": [], "target_ce": [], "target_pe": [],
                           "warmup_count": 0, "failed": [],
                           "skip_reason": "STRIKE_PRICE_NOT_CONFIGURED (auto-spot unsupported in replay)"})
            continue

        ce_sym = build_fyers_symbol(idx.value, price, "CE", cfg.expiry_yy, cfg.expiry_mm, cfg.expiry_dd)
        pe_sym = build_fyers_symbol(idx.value, price, "PE", cfg.expiry_yy, cfg.expiry_mm, cfg.expiry_dd)
        symbols_requested.extend([ce_sym, pe_sym])

        skip_reason = None
        try:
            ce_raw = await adapter.fetch_raw_candles(ce_sym, str(tf), fetch_from, fetch_to)
            pe_raw = await adapter.fetch_raw_candles(pe_sym, str(tf), fetch_from, fetch_to)
        except Exception as e:  # noqa: BLE001
            ce_raw, pe_raw = [], []
            skip_reason = f"FETCH_ERROR: {e}"

        ce_f = _reject_off_grid(ce_raw, ce_sym, tf) if ce_raw else []
        pe_f = _reject_off_grid(pe_raw, pe_sym, tf) if pe_raw else []
        if ce_f and pe_f:
            full_straddle, failed = align_and_build_straddle(ce_f, pe_f, label=label)
        else:
            full_straddle, failed = [], []
            if not skip_reason:
                skip_reason = "NO_CANDLES_RETURNED"

        target_straddle = [c for c in full_straddle if _date_of(c) == date]
        warmup_count = len(full_straddle) - len(target_straddle)
        target_ce = [c for c in ce_f if _date_of(c) == date]
        target_pe = [c for c in pe_f if _date_of(c) == date]

        loaded.append({"label": label, "price": price, "ce_symbol": ce_sym, "pe_symbol": pe_sym,
                       "full_straddle": full_straddle, "target_straddle": target_straddle,
                       "target_ce": target_ce, "target_pe": target_pe,
                       "warmup_count": warmup_count, "failed": failed, "skip_reason": skip_reason})

    # ── Warmup trading-day list (from fetched warmup candles) ───────────────────
    warmup_days_seen: set[str] = set()
    for l in loaded:
        for c in l["full_straddle"]:
            d = _date_of(c)
            if d and d < date:
                warmup_days_seen.add(d)
    warmup_trading_days = sorted(warmup_days_seen)

    # ── Data quality (target-day) ───────────────────────────────────────────────
    strike_qualities = [
        build_strike_quality(
            label=l["label"], strike_price=l["price"], ce_symbol=l["ce_symbol"], pe_symbol=l["pe_symbol"],
            ce_candles=l["target_ce"], pe_candles=l["target_pe"], straddle_candles=l["target_straddle"],
            alignment_failures=l["failed"], timeframe_minutes=tf, expected_bars=expected_bars,
            warmup_straddle_count=l["warmup_count"], skip_reason=l["skip_reason"],
        )
        for l in loaded
    ]
    dq = aggregate_data_quality(
        index=idx.value, date=date, timeframe_minutes=tf, expected_bars=expected_bars,
        symbols_requested=symbols_requested, strike_qualities=strike_qualities,
        warmup_days=warmup_days, warmup_start=fetch_from if warmup_days > 0 else None,
        warmup_trading_days=warmup_trading_days,
    )

    # ── Indicator replay over FULL series (warmed); slice target for output ──────
    ind_target_replays: list[StrikeIndicatorReplay] = []
    parity_strikes: list[tuple] = []   # (label, full_straddle, full_rows, target_start_index)
    signal_records = []
    replay_trades = []   # Phase 5.4 — diagnostic simulated trades (empty unless --simulate-trades)
    for l in loaded:
        if not l["full_straddle"]:
            continue
        full = replay_strike_indicators(
            label=l["label"], strike_price=l["price"], straddle_candles=l["full_straddle"],
            ema_length=ema_length, vwma_length=vwma_length,
        )
        target_start = len(l["full_straddle"]) - len(l["target_straddle"])
        parity_strikes.append((l["label"], l["full_straddle"], full.rows, target_start))

        # target-only indicator rows for the headline output
        tgt = StrikeIndicatorReplay(label=l["label"], strike_price=l["price"])
        tgt.rows = [r for r in full.rows if r.bar_index >= target_start]
        tgt.bars = len(tgt.rows)
        ind_target_replays.append(tgt)

        # experimental signal computation (target-date records)
        signal_records.extend(compute_strike_signals(
            config=cfg, label=l["label"], strike_price=l["price"],
            straddle_candles=l["full_straddle"], indicator_rows=full.rows, target_date=date,
        ))

        # Phase 5.4 — diagnostic trade simulation (SIGNAL_CLOSE, candle-authority, NOT trusted)
        if simulate_trades:
            replay_trades.extend(simulate_strike_trades(
                config=cfg, label=l["label"], strike_price=l["price"],
                straddle_candles=l["full_straddle"], indicator_rows=full.rows,
                target_date=date, lot_size=lot_size, fill_model=fill_model,
            ))

    indicator_replay = IndicatorReplay(
        index=idx.value, date=date, ema_length=ema_length, vwma_length=vwma_length,
        strikes=ind_target_replays,
    )

    # ── Orchestration parity ────────────────────────────────────────────────────
    orchestration = build_orchestration_parity()

    # ── Indicator + structural + orchestration parity gate ──────────────────────
    parity = run_parity_gate(
        index=idx.value, date=date, data_quality_status=dq.status,
        strike_qualities=strike_qualities, indicator_strikes=parity_strikes,
        orchestration=orchestration, expected_bars=expected_bars,
        ema_length=ema_length, vwma_length=vwma_length,
        supertrend_factor=st_factor, supertrend_period=st_period,
    )

    # ── Signal parity (replay vs production audit_logs, read-only) ───────────────
    from db.database import DB_PATH
    signal_parity = run_signal_parity(
        index=idx.value, date=date, db_path=str(DB_PATH), replay_signals=signal_records,
    )

    # ── Golden fixture (load if present, copy as used) ──────────────────────────
    fixture_used = None
    fixture_path = _FIXTURES_DIR / f"golden_{date}_{idx.value}.json"
    if fixture_path.exists():
        try:
            with open(fixture_path) as f:
                fixture_used = json.load(f)
        except Exception:
            fixture_used = None

    # ── Experimental trade preview gate (STEP 7) ────────────────────────────────
    ind_status = next((c.status for c in parity.checks if c.name == "indicator_reference"), "NOT_ENOUGH_DATA")
    preview_allowed = (
        dq.status == "OK"
        and orchestration.status == "PASS"
        and ind_status in ("PASS",)
        and signal_parity.status in ("PASS", "NOT_ENOUGH_DATA")
    )
    trade_preview_created = False
    trade_preview_reason = "Parity gate not fully closed (orchestration_parity != PASS)"

    # ── Phase 5.4 trade simulation summary (diagnostic, NOT trusted) ─────────────
    trade_summary = None
    trade_simulation_status = "NOT_RUN"
    diagnostic_headline_pnl = None
    sim_limitations: list[str] = []
    if simulate_trades:
        trade_summary = build_trade_summary(
            index=idx.value, date=date, trades=replay_trades, fill_model=fill_model,
        )
        trade_simulation_status = "SIMULATED_UNTRUSTED"
        diagnostic_headline_pnl = trade_summary.net_pnl   # diagnostic only — NOT trusted
        sim_limitations = list(SIMULATOR_LIMITATIONS)

    # ── Run metadata + report ───────────────────────────────────────────────────
    replay_input = ReplayInput(
        index=idx.value, date=date, expiry=expiry, timeframe_minutes=tf,
        initial_capital=cfg.initial_capital, ema_length=ema_length, vwma_length=vwma_length,
        expected_bars=expected_bars, warmup_days=warmup_days,
        warmup_start=(fetch_from if warmup_days > 0 else None),
        warmup_trading_days=warmup_trading_days,
        strikes=[{"label": s.label, "price": s.price, "enabled": s.enabled} for s in cfg.strikes],
    )
    metadata = RunMetadata(
        run_id=run_id, created_at=now.isoformat(), index=idx.value, date=date,
        cli_args=cli_args or {"index": index, "date": date, "warmup_days": warmup_days, "golden": golden},
        safety={"REPLAY_MODE": REPLAY_MODE, "ALLOW_PRODUCTION_DB_WRITE": ALLOW_PRODUCTION_DB_WRITE,
                "ALLOW_BROKER_ORDER": ALLOW_BROKER_ORDER, "ALLOW_LIVE_WS": ALLOW_LIVE_WS},
        versions={"python": sys.version.split()[0], "phase": "5.2"},
    )

    files = ["config_snapshot.json", "data_quality.json", "indicator_replay.json",
             "parity_report.json", "signal_parity.json", "run_metadata.json", "report.json"]
    if fixture_used is not None:
        files.append("golden_fixture_used.json")
    if simulate_trades:
        files.extend(["trades.json", "trade_summary.json"])

    report = ReplayReport(
        run_id=run_id, index=idx.value, date=date, simulated=True, trades=[], headline_pnl=None,
        trade_simulation_trusted=False,
        trade_simulation_status=trade_simulation_status,
        fill_model=(fill_model if simulate_trades else None),
        diagnostic_headline_pnl=diagnostic_headline_pnl,
        limitations=sim_limitations,
        data_quality_status=dq.status, warmup_status=dq.warmup_status,
        parity_status=parity.parity_status, parity_validated=parity.parity_validated,
        indicator_parity_status=ind_status, orchestration_parity_status=orchestration.status,
        signal_parity_status=signal_parity.status,
        candleSource="REST",
        candleSourceMode="exploratory",
        sourceMismatchRisk="HIGH",
        replayMatchesLiveRecorded=None,
        reconciliationRunId=None,
        strikes_loaded=len([l for l in loaded if l["target_straddle"]]),
        indicator_bars_total=sum(s.bars for s in ind_target_replays),
        warmup_bars_total=sum(l["warmup_count"] for l in loaded),
        warnings=list(dq.warnings),
        next_required_fixtures=list(parity.next_required_fixtures) + (
            ["candle-data-source reconciliation: replay historical-REST straddle close vs "
             "live-recorded audit_logs close differ on this date — verify bar-by-bar (likely "
             "Fyers candle revision or live tick-close vs bar-close) before trusting signals/trades"]
            if signal_parity.status in ("FAIL", "PARTIAL") else []
        ),
        files_generated=files,
        note=(
            "Phase 5.2: data + warmup + indicator parity (strict) + orchestration parity + signal "
            "parity. No trade simulation. trade_simulation_trusted=false; headline_pnl=null until "
            "candle source reconciliation and orchestration parity (entry/exit) close. Historical "
            "REST candles are labeled exploratory until they are reconciled against live-recorded "
            "candles."
        ),
    )

    # ── Write outputs ───────────────────────────────────────────────────────────
    _write_json(out_dir / "config_snapshot.json", {"input": asdict(replay_input), "config": cfg.to_dict()})
    _write_json(out_dir / "data_quality.json", asdict(dq))
    _write_json(out_dir / "indicator_replay.json", asdict(indicator_replay))
    _write_json(out_dir / "parity_report.json", asdict(parity))
    _write_json(out_dir / "signal_parity.json", asdict(signal_parity))
    _write_json(out_dir / "run_metadata.json", asdict(metadata))
    _write_json(out_dir / "report.json", asdict(report))
    if fixture_used is not None:
        _write_json(out_dir / "golden_fixture_used.json", fixture_used)
    if simulate_trades:
        _write_json(out_dir / "trades.json", [asdict(t) for t in replay_trades])
        _write_json(out_dir / "trade_summary.json", asdict(trade_summary))

    return {
        "run_id": run_id, "run_dir": str(out_dir),
        "data_quality_status": dq.status, "warmup_status": dq.warmup_status,
        "warmup_days": warmup_days, "warmup_trading_days": warmup_trading_days,
        "parity_status": parity.parity_status, "parity_validated": parity.parity_validated,
        "indicator_parity_status": ind_status,
        "orchestration_parity_status": orchestration.status,
        "signal_parity_status": signal_parity.status,
        "trade_simulation_trusted": False, "headline_pnl": None,
        "trade_simulation_status": trade_simulation_status,
        "fill_model": (fill_model if simulate_trades else None),
        "diagnostic_headline_pnl": diagnostic_headline_pnl,
        "total_trades": (trade_summary.total_trades if trade_summary else 0),
        "closed_trades": (trade_summary.closed_trades if trade_summary else 0),
        "open_trades": (trade_summary.open_trades if trade_summary else 0),
        "trade_preview_created": trade_preview_created, "trade_preview_reason": trade_preview_reason,
        "strikes_loaded": report.strikes_loaded, "indicator_bars_total": report.indicator_bars_total,
        "warmup_bars_total": report.warmup_bars_total, "files": files,
    }
