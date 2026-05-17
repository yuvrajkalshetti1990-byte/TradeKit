# Live Data Health Check
> tradingUi-main 2 — generated 2026-05-15

## Live Flow (Mermaid)

```mermaid
sequenceDiagram
    participant Fyers
    participant RunLoop as _run_loop (asyncio)
    participant UpdateStrike as _update_strike_data
    participant IncEngine as update_indicators_incremental
    participant StrikeState as strike.indicators
    participant SnapshotAPI as GET /table-snapshot
    participant Frontend as StrikePricesTable (3s poll)

    Note over RunLoop: Wakes at tf-grid boundary + 3s<br>(e.g. NIFTY tf=5 → 09:20:03, 09:25:03...)
    RunLoop->>RunLoop: compute target_time = floor(now / tf) - tf
    RunLoop->>UpdateStrike: _process_bar(target_time)
    UpdateStrike->>Fyers: fetch_strike_candles(today, today) [per label, parallel]
    Fyers-->>UpdateStrike: all 5-min candles for today
    UpdateStrike->>UpdateStrike: find candle where date == target_iso
    UpdateStrike->>IncEngine: update_indicators_incremental(prev_snap, new_candle)
    IncEngine-->>StrikeState: IndicatorSnapshot(rsi, roc, plusDI, minusDI, adx, chop, ...)
    StrikeState-->>UpdateStrike: strike.indicators updated
    UpdateStrike-->>RunLoop: done (all 5 strikes)
    RunLoop->>RunLoop: sleep until next tf boundary

    Frontend->>SnapshotAPI: GET /table-snapshot?index=NIFTY (every 3s)
    SnapshotAPI->>StrikeState: read strike.indicators for each label
    SnapshotAPI-->>Frontend: {strikes[], snapshotTs, lastBarTs, dataFreshSec, barIndex}
    Frontend->>Frontend: render table + indicators footer + DEBUG strip
```

---

## Component Timing

| Component | Frequency | Notes |
|-----------|-----------|-------|
| `_run_loop` wakeup | Every 5 min (NIFTY) | Aligned to 09:15, 09:20, 09:25… +3s safety buffer |
| `fetch_strike_candles` | Per bar, per label | Full-day range; 30s cache on Fyers history |
| `update_indicators_incremental` | Per bar | RSI, ADX, EMA, VWAP, VWMA, ROC, CHOP, SuperTrend |
| `GET /table-snapshot` | On demand (3s poll) | Reads in-memory strike state; no DB call |
| Frontend render | Every 3s | `setInterval` in `StrikePricesTable` |

---

## Stale-State Risk Register

| Risk | Trigger | Guard |
|------|---------|-------|
| **Candle miss** | `new_candle` search fails | CANDLE_MISS warning log + available timestamps printed |
| **Stale data halt** | `dataFreshSec > stale_data_halt_sec` | `_run_loop` emits RISK HALT, stops engine |
| **History cache serving old bar** | Cache TTL 300s → was serving 5-min-stale data | Fixed: TTL reduced to 30s |
| **Wrong target time** | `now - 1min` gave non-boundary times (e.g. 14:19) | Fixed: snap to `floor(now/tf)*tf - tf` |
| **Timestamp discontinuity false-positive** | 60s threshold fired on every 5-min bar | Fixed: threshold = `tf*2*60 + 30` |
| **CRASH_RECOVERY drops roc/chop** | DB rehydration overwrites buffers with empty lists | Fixed: re-bootstrap from candle buffer after rehydrate |
| **ATM shows wrong row** | Dynamic inference (round(spot/50)) didn't match config | Fixed: `isATM = (label == "S3")` |

---

## Debug Strip (bottom of indicators footer)

Fields shown in the UI at all times:

```
BAR#42   FRESH: 87s   LAST BAR: 14:15:00   SNAP: 14:17:33   RENDER: 14:17:34
```

| Field | Source | Healthy value |
|-------|--------|---------------|
| `BAR#` | `runner.state.bar_index` | increments every tf minutes |
| `FRESH` | `snapshotTs - lastBarTs` (seconds) | < 360s (1 bar behind ok); red if > 600s |
| `LAST BAR` | `runner.state.current_time` IST | advances every 5 min |
| `SNAP` | server time of snapshot generation | tracks wall clock |
| `RENDER` | browser time of last fetch | confirms JS polling is running |

Color coding for `FRESH`:
- Green: ≤ 120s
- Yellow: 121–600s
- Red: > 600s (stale, investigate)

---

## Bottlenecks

1. **Fyers REST latency** — each bar triggers N×2 history fetches (N strikes × CE+PE). With 5 strikes, that's 10 concurrent HTTP calls. Fyers rate limits at ~10 req/s; all 10 run in parallel via `asyncio.gather`.

2. **30s history cache** — within a bar, the second `/table-snapshot` poll (3s later) hits the cache. Cache invalidates every 30s, so at worst a bar arrives 30s late into the cache. This is fine for 5-min bars.

3. **No WebSocket** — all data is REST-polled. Live price between bar closes is NOT updated (only bar OHLC at close). The straddle LTP shown in the table is the CLOSE of the last completed bar, not a tick price.

---

## Reconnect / Restart Behavior

- **Cold start**: `_warmup()` fetches last 3 days of candles, seeds `RecursiveState`, bootstraps indicators.
- **CRASH_RECOVERY**: `_sync_strike_state_from_db` rehydrates RSI/ADX RMA from DB; roc/chop re-bootstrapped from candle buffer separately.
- **Token expiry**: Fyers model returns `None` on API call; strike update is skipped; stale-data halt fires after `stale_data_halt_sec`.

---

## Success Condition

All of the following must be true for a healthy live session:

- [ ] `FRESH` stays below 360s (data updates every 5 min + minor lag)
- [ ] `BAR#` increments every ~5 min
- [ ] `LAST BAR` timestamp advances in 5-min steps
- [ ] Backend log shows no `CANDLE_MISS` warnings
- [ ] Backend log shows no `TIMESTAMP_DISCONTINUITY` events
- [ ] RSI/ADX/ROC/CHOP/CHOP all show numeric values (not `--`) after warmup
