# PHASE 2 DESIGN — Trading-Day Capture & Replay Harness

> Status: DESIGN GATE — awaiting Yuvi approval. No Phase 2 code exists.
> Class C. Approved direction (Phase 0 sign-off Q3/Q4): option B — true pipeline replay
> through the real strategy path, inside a sandboxed DB / fake-broker harness.
> Date: 2026-06-10.

---

## 0. Verified seam inventory (file:line evidence, audited 2026-06-10)

The design is built on seams that already exist:

| Seam | Evidence | Status |
|---|---|---|
| Market-data WS adapter | `strategy_runner.py:215-216` lazily instantiates `FyersMarketDataAdapter()`; `_start_ws()` routes WS through `self._market_data_adapter.subscribe()` with runner-owned callbacks (`:1295-1299`) | clean injection seam |
| Historical data adapter | `data_engine.py:157` lazily imports `FyersHistoricalDataAdapter` | clean injection seam |
| Execution adapter | `strategy_runner.py:222` lazily imports `PaperExecutionAdapter`; ABC contract in `app/adapters/interfaces.py:332` | fake broker already exists (PAPER) |
| **Residual direct call 1** | tick loop: `strategy_runner.py:1605-1606` → `fyers_model.fetch_quotes(all_syms, False)` via `to_thread` | needs module-attribute injection |
| **Residual direct call 2** | `strategy_runner.py:2823` → `fyers_model.fetch_symbol_history` | needs module-attribute injection |
| Spot price | `strategy_routes.py:123` → `fetch_quotes` | replay runs headless; route not exercised, stub anyway |
| DB path | `db/database.py:19` — `DB_PATH` module constant, read at call time (`:25`, `:396`) | overridable per-process without editing the FROZEN file |
| Replay safety flags | `app/replay/__init__.py` — `REPLAY_MODE / ALLOW_PRODUCTION_DB_WRITE / ALLOW_BROKER_ORDER / ALLOW_LIVE_WS` + `assert_replay_safe()` | reuse + extend |
| Wall clock | ~40 `datetime.now()/time.time()/date.today()` call sites in `strategy_runner.py` alone | time virtualization REQUIRED (see §4.3) |

All lazy imports resolve module attributes at call time → process-level injection in a
dedicated replay entrypoint works **without modifying StrategyRunner, data_engine, or
fyers_model behavior at rest**.

---

## 1. Raw append-only capture (runs in production, Stage 2A)

**Principle:** record exactly what Fyers sent, at the broker-client boundary, zero
transformation, zero influence on the data path.

**New module** `app/services/raw_capture.py`:
- `record(stream: str, request: dict, response: Any, latency_ms: float) -> None`
- In-process `queue.Queue` → single daemon writer thread → line-buffered appends.
- **Fail-safe contract:** every entry point wrapped in `try/except`; on ANY error the
  capturer permanently self-disables for the session and logs one
  `RAW_CAPTURE_DISABLED | reason=...` line. It can never raise into the data path,
  never block (bounded queue, drop-with-counter on overflow), never retry.

**Hook points** — guarded one-line calls (`if _capture: _capture.record(...)`) at the
existing choke points in `app/models/fyers_model.py` (NOT frozen, but data-path adjacent —
this is the only production-path edit in all of Phase 2):
1. `fetch_symbol_history()` response (+ 429/retry events at the same site)
2. `fetch_quotes()` response (1 Hz tick loop, ~22.5k records/day)
3. WS `on_message` raw payload — hooked in `FyersMarketDataAdapter` callback wrapper
   (`app/adapters/fyers_adapter.py`), not in the runner
4. `fetch_market_price()` / `fetch_nifty_price()` (spot)

**Store** — `pythonbackend/data/capture/<YYYY-MM-DD>/`:
```
history.jsonl   quotes.jsonl   ws.jsonl   spot.jsonl   meta.jsonl
```
Record schema (one JSON object per line, append-only, never rewritten):
```json
{"seq": 18234, "ts_wall": "2026-06-11T09:18:03.412+05:30", "ts_mono": 1234.567,
 "stream": "quotes", "request": {"symbols": ["NSE:..."]},
 "response": <raw JSON exactly as received>, "latency_ms": 41.2}
```
`seq` is a **global** monotonic counter across all streams — replay re-creates exact
cross-stream arrival order (WS vs REST interleaving), which kills one whole class of
nondeterminism.

`meta.jsonl` records: process start/stop, config snapshot hash, token refresh events,
capture-disabled events, drop counters.

**Volume estimate:** quotes ≈ 22.5k × ~1.5 KB ≈ 35 MB/day; WS full-data ≈ 10–50 msg/s
peak ≈ 50–150 MB/day; history ≈ trivial. Total < 200 MB/day uncompressed. Retention:
keep N=10 sessions (configurable), oldest dir deleted by the writer at startup only.

**Flag:** `RAW_CAPTURE=1` env var read once at startup. Default **OFF**. Read-only status
exposed via existing health route pattern (`captureEnabled`, `captureDrops`) — no new
write endpoints.

---

## 2. Sandbox DB isolation (Stage 2B)

`db/database.py` is FROZEN — it is not edited. Instead, the replay entrypoint
(`scripts/run_pipeline_replay.py`) sets, **before any app import completes**:

```python
import db.database as _db
_db.DB_PATH = Path(sandbox_dir) / f"replay_{date}.db"
```

`DB_PATH` is read at call time inside `init_db()`/`get_db_connection()` (`database.py:25,396`),
so every consumer — including frozen `db/models.py` — lands in the sandbox.

**Triple proof of isolation, enforced at runtime:**
1. Pre-flight assert: `_db.DB_PATH` resolves inside the sandbox dir, else hard abort.
2. Production `strategy_data.db` (+ `-wal`/`-shm`) SHA-256 + mtime recorded before replay
   and re-verified after — recorded in the certification report.
3. Extended `assert_replay_safe()` from `app/replay/__init__.py` asserted at entrypoint
   start AND after runner stop.

Sandbox dir: `pythonbackend/data/backtests/pipeline_replay_<date>_<runid>/` (same
convention as the existing isolated replay outputs).

---

## 3. Fake broker — no real order path

- Execution adapter: the existing `PaperExecutionAdapter` (already the production PAPER
  path) wrapped in a counting proxy → certification report records every
  `place_order/square_off` call. Zero new execution logic.
- `ALLOW_BROKER_ORDER=False` asserted (existing flag).
- The replay entrypoint never imports `zerodha_live_adapter` / `live_order_ownership` /
  LIVE-6B paths; a negative import assertion (`sys.modules` check after run) is part of
  the report.
- `fetch_positions`, `validate_token`, `get_fyers_instance`, token loading → inert stubs
  injected at entrypoint (no network possible: the replay process additionally runs with
  a socket-guard that raises on any outbound connection attempt except localhost — belt
  and braces; configurable off for debugging).

---

## 4. Replay injection boundary (Stage 2B)

All injection happens in **one new file** `scripts/run_pipeline_replay.py` (+ a
`app/replay/pipeline/` package for the feeder classes). Zero edits to StrategyRunner,
data_engine, incremental/signal/entry engines, db layer.

### 4.1 Data feeders (implement existing ABCs from `app/adapters/interfaces.py`)
- `ReplayMarketDataAdapter(MarketDataAdapter)` — `subscribe()` returns a fake WS handle;
  a feeder task pushes captured `ws.jsonl` messages into the runner-owned `on_message`
  callback at virtual-time order (global `seq`). Injected by patching
  `app.adapters.fyers_adapter.FyersMarketDataAdapter` → replay class BEFORE the runner's
  lazy import at `strategy_runner.py:215` executes.
- `ReplayHistoricalDataAdapter(HistoricalDataAdapter)` — serves captured `history.jsonl`
  responses keyed by (symbol, range), byte-identical to what live received. Patched at
  `app.adapters.fyers_adapter.FyersHistoricalDataAdapter`.
- `replay_fetch_quotes(symbols, use_cache)` / `replay_fetch_symbol_history(...)` —
  module-attribute patches on `app.models.fyers_model` covering the two residual direct
  call sites (runner:1605, runner:2823). Quotes are served by virtual timestamp: the
  feeder returns the captured response whose `ts_wall` is the latest ≤ virtual-now.

### 4.2 Sequencing contract
Replay preserves the captured global `seq` order across streams. REST responses are
returned when the runner asks (pull), WS messages are pushed on the virtual clock —
matching production semantics (REST = pull at runner cadence, WS = broker push).

### 4.3 Time virtualization (the hard part — stated, not hidden)
The runner aligns to the 3-min grid, runs a 1 Hz tick loop, gates forced entry to a
7-second window, and resets state on IST session boundaries — all from wall clock
(~40 call sites in strategy_runner alone, more in trade_state/data_engine). Replaying at
20:00 with real time would silently disable all time-gated behavior. Therefore:

- A `VirtualClock` (replay process only): `virtual_now = session_anchor + (real_elapsed × speed)`.
- Patched at entrypoint, process-wide, before app imports: `datetime.now` /
  `datetime.today` / `date.today` / `time.time` (via a freezegun-style shim limited to
  the replay process) **plus** `asyncio.sleep(x)` → `real_sleep(x / speed)` so the
  runner's own grid arithmetic stays untouched and consistent.
- `speed` configurable: `1` (true real-time pace) up to `60` (375-min session ≈ 6.3 min
  real). At speed 60 the 1 Hz tick loop fires ~60/s real — measured and reported;
  certification runs use the highest speed that produces bit-identical output vs
  speed=1 on a reference day (determinism check built into Stage 2C).
- Risk acknowledged: clock shimming is the most fragile element. Mitigation: the shim is
  validated by a dedicated test that replays a golden scenario at speed 1 vs speed 60
  and requires identical DB content; any mismatch fails certification loudly.

### 4.4 What is explicitly NOT injected
Indicator math, signal/entry/exit engines, candle construction, P&L, MTM — the entire
pipeline downstream of the broker boundary runs unmodified production code. That is the
point of option B.

---

## 5. No production DB writes — see §2 (sandbox + SHA-256 proof + extended
`assert_replay_safe`). Additionally the replay entrypoint refuses to start if
`RAW_CAPTURE=1` is set in its own environment (capture is production-only, replay is
offline-only — the two modes are mutually exclusive by construction).

## 6. No StrategyRunner runtime risk
- Stage 2A (capture) touches only `fyers_model.py` (4 guarded one-line hooks) +
  `fyers_adapter.py` (1 callback wrapper) + new `raw_capture.py`. Runner untouched.
- Stage 2B/2C (replay) is a separate offline process; production runtime never imports
  `app/replay/pipeline/`.
- The ONLY candidate runner edit in all of Phase 2 is decision **D3** below (one
  checksum log line) — explicitly opt-in, your call.

---

## 7. Validation criteria (Stage 2C — certification)

A replay run is certified against its capture day by `phase2_replay_cert`:
1. **Isolation proof** — production DB SHA-256 unchanged; zero non-paper order calls;
   no LIVE module imports; `assert_replay_safe` held.
2. **Candle parity** — per strike, per bar: SHA-256 over
   `(timestamp, o, h, l, c, volume)` of sandbox `candles` rows vs production `candles`
   rows for the same day. 100% match required.
3. **Indicator/state parity** — sandbox `strike_state` + audit_logs indicator values vs
   production same-day rows, diffed bar-by-bar and classified through the existing
   `parity_classify` + `divergence_registry.yaml` (BUG / WHITELISTED / UNCLASSIFIED).
   Success = zero BUG, zero UNCLASSIFIED.
4. **Signal/trade parity** — sandbox `trades` vs production `trades` (auto strategy
   only): same entries, exits, reasons, prices, lots, realized_pnl. Forced-entry /
   ignore_logic / tick-exit events covered by registry entries DIV-003/004/005/007.
5. **Snapshot parity** — replay polls `table-snapshot` equivalent state at each candle
   close; compared against the production day's `scratch/monitor_snapshot.py` JSONL
   (already runs in production per P0 monitoring).
6. **Determinism** — same capture replayed twice (and speed 1 vs speed N on the
   reference day) produces byte-identical sandbox DB dumps. Flags any wall-clock leak,
   dict-order or float-accumulation nondeterminism.

**Known gap stated upfront:** REST `fetch_quotes` at 1 Hz cannot capture what happened
*between* polls; replay reproduces what the engine SAW, which is exactly the goal —
but live-vs-replay tick-path equality holds only to the granularity of captured ticks.

## 8. Rollback / disable
- Capture: `RAW_CAPTURE` unset (default) → hook lines are inert constant-checks;
  self-disable on any internal error; removal = delete 5 hook lines + module.
- Replay: offline tool; not reachable from production runtime; delete
  `scripts/run_pipeline_replay.py` + `app/replay/pipeline/` to remove.
- No schema changes, no migrations, no new endpoints that mutate state.

## 9. Expected report format
`data/backtests/pipeline_replay_<date>_<runid>/phase2_replay_cert.json`:
```json
{
  "schema_version": 1, "capture_date": "...", "run_id": "...",
  "capture_manifest": {"history": {"records": n, "sha256": "..."}, "quotes": {...},
                        "ws": {...}, "spot": {...}, "drops": 0},
  "speed": 60, "virtual_session": ["09:15:00", "15:30:00"],
  "isolation": {"prod_db_sha_before": "...", "prod_db_sha_after": "...",
                 "identical": true, "order_calls": {"paper": n, "non_paper": 0},
                 "live_modules_imported": false},
  "candle_parity":    {"bars": n, "match": n, "mismatch": []},
  "indicator_parity": {"BUG": 0, "WHITELISTED": n, "UNCLASSIFIED": 0, "by_registry_id": {}},
  "trade_parity":     {"live_trades": n, "replay_trades": n, "diffs": []},
  "snapshot_parity":  {"polls": n, "match": n, "diffs": []},
  "determinism":      {"double_replay_identical": true, "speed_invariant": true},
  "verdict": "PASS | FAIL", "limitations": ["..."]
}
```
Plus a human `.md` summary (same style as PHASE1B report) and the closed-candle
checksum log (`CANDLE_CLOSE_CHECKSUM` events) for direct live/replay log diffing.

---

## Decision points — need your explicit ruling before code

- **D1 — capture hooks in `fyers_model.py`** (4 guarded one-liners + 1 adapter callback
  wrapper): the only production-path edit. Approve placement?
  *Recommended: yes — it is the single choke file; alternatives (HTTP-layer monkeypatch
  in main.py) are less explicit and harder to audit.*
- **D2 — time virtualization** process-wide clock shim + scaled `asyncio.sleep`, replay
  process only, validated by speed-invariance test. Approve approach and speed cap (60×)?
- **D3 — one log line in `_process_bar()`** emitting `CANDLE_CLOSE_CHECKSUM | strike=.. |
  sha=..` in production, enabling direct live/replay log diff. Touches the high-risk
  runner (1 line, log-only). Approve, or derive checksums from DB rows only (weaker:
  misses in-memory-vs-DB divergence)? *Recommended: approve the line.*
- **D4 — WS capture volume** full-data messages ≈ 50–150 MB/day. Approve, or litemode
  fields only?
- **D5 — sandbox via entrypoint `DB_PATH` override** (no frozen-file edit). Approve, or
  prefer adding env-var support inside frozen `database.py` (requires your explicit
  frozen-file waiver)? *Recommended: entrypoint override — frozen file stays untouched.*
- **D6 — retention** 10 sessions of raw capture (~2 GB). OK?

## Stage plan & effort
- **2A capture** (production, flag-gated): raw_capture module + 5 hook lines + tests — ~1 session. Ships first, runs ≥1 full day before 2B starts (need real capture data).
- **2B replay harness** (offline): feeders + clock + sandbox + entrypoint — ~2–3 sessions.
- **2C certification**: capture day D, replay day D, full report — ~1 session + 1 trading day wait.
- Gate between stages: 2A code review before production enable; 2C report before any Phase 3 claims.
