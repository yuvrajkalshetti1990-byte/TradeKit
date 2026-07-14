# PLAN: WS Tick-Delivery P0 — root-cause and fix zero ticks reaching `_tick_received_at_cache`

**Rank: 1 of 5 — do this first.** Priority ladder layer 1 (live feed). Until this is closed,
LIVE forced entry cannot fire and the orchestrator downgrades LIVE→PAPER at market open.

**Class: C** (market-data ownership). Route: Planner → approval gate → Code → Test → Audit/Live.
Phase 0 below is read-only (Live-validation-only route) and needs no approval.

---

## Goal

On 2026-07-10 in production, Fyers WS delivered **zero ticks** into
`runner._tick_received_at_cache`: all 10 subscriptions stale, `ce_age == pe_age` identical to
the microsecond (a single shared baseline — no per-symbol tick was ever processed),
`WS_RECONNECT_STALE_TICKS stale=10/10 last_error=None` looping, and the execution orchestrator
downgraded LIVE→PAPER with `WAITING_FOR_FIRST_TICK`. Meanwhile the operator reported UI LTP
visibly updating from 09:15 — an unreconciled conflict (the UI may be fed by the REST quote
path while the WS path is dead).

Deliverable: (1) captured evidence identifying the exact failing layer, (2) a minimal fix,
(3) proof during a live session that per-symbol ticks flow and LIVE mode is not downgraded.

> **STATUS UPDATE 2026-07-12 — likely already fixed, pending live proof.** Commit `c959abd`
> (Fri 2026-07-10 11:48 IST, `SSL_CERT_FILE`/certifi patch for FYERS WS
> `CERTIFICATE_VERIFY_FAILED` on macOS) is the leading candidate root cause: a failed TLS
> handshake produces exactly this signature (zero frames → all 10 stale on a shared baseline;
> `last_error=None` is explained by the reconnect path clearing `_ws_last_error` at
> tick_processor.py:896). It landed mid-session Friday and the market has been closed since —
> **no market open has run with the fix**. Treat Phase 0 as the confirmation run: if ticks
> flow Monday, skip Phase 1 entirely and ship only Phase 0.5 (observability). Before Monday
> 09:10, also verify the fix is deployed on whichever machine trades
> (`git log -1 --oneline` there must include or postdate `c959abd`; note the root cause is
> macOS-specific — if the 07-10 failure was on the Ubuntu server, TLS may not be the answer
> and Phase 0 evidence matters even more).

## The exact pipeline (verified 2026-07-12, main @ 32e62ea)

```
Fyers WS socket
  → fyers_adapter.py:146  create_ws_socket(..., _raw_capture.wrap_ws_on_message(self._on_message), litemode=False)
  → runner _on_ws_message         strategy_runner.py:797-808
       reads msg["symbol"], msg["ltp"], msg["last_traded_time"], msg["vol_traded_today"]
       loop.call_soon_threadsafe(self._safe_enqueue, {...})
       ⚠ except Exception: pass   ← SILENT DISCARD (line ~808)
  → _safe_enqueue → self._tick_queue.put_nowait(msg)     strategy_runner.py:~947
  → TickProcessor._tick_loop      tick_processor.py:75-105
       writes _ltp_cache, _ltt_cache, _vol_cache, _tick_received_at_cache[symbol]
  → stale watchdog                tick_processor.py:860-900 (WS_RECONNECT_STALE_TICKS)
  → health endpoint               GET /api/v1/market-data/health  (market_data_health_routes.py:61;
                                  line 138 exposes dict(runner._tick_received_at_cache))
```

`RAW_CAPTURE=1` (env at process start) already wraps the WS callback
(`app/services/raw_capture.py`, hooked at `fyers_adapter.py:146`) and writes raw frames to
`data/capture/<YYYY-MM-DD>/ws.jsonl`. This is the Phase 0 evidence tool — no code needed.

## Hypotheses (test in this order)

- **H1 — no frames at all**: socket connects but Fyers sends nothing (auth/subscribe payload,
  SSL, symbol format). Signature: `ws.jsonl` empty or connection-only records.
- **H2 — frames arrive but are filtered**: `_on_ws_message` requires `msg.get("symbol")` and
  `msg.get("ltp")`; if Fyers frame keys differ (e.g. `ltp` absent in some frame types,
  snapshot vs stream frames), every frame is dropped before enqueue. Signature: `ws.jsonl`
  has frames whose dicts lack `symbol`/`ltp` keys or use different key names.
- **H3 — enqueue silently failing**: the `loop` captured at `_start_ws()` time is not the
  running loop (restart/re-arm path), so `call_soon_threadsafe` raises and line ~808
  `except Exception: pass` eats it forever. Signature: frames fine in `ws.jsonl`, keys fine,
  but `_tick_received_at_cache` empty and no `TICK_QUEUE_DROP`/`TICK_COALESCED` logs.
- **H4 — key mismatch**: frame symbol string differs from the subscribed/expected key
  (padding, exchange prefix), so cache fills under keys the readers never look up.
  Signature: health endpoint recv map non-empty but keys ≠ `_ws_subscribed_symbols`.

## Step-by-step

### Phase 0 — evidence capture (read-only; no approval needed)

1. On the production server (`ssh root@72.60.202.180`), after 15:30 IST or before 09:10 IST:
   add `RAW_CAPTURE=1` to the backend pm2 env (`pm2 restart trading-backend --update-env`
   after setting it in the ecosystem/env file the process uses). Confirm at boot: raw_capture
   logs its activation; default OFF means no log = not active.
2. During the next market open (09:14–09:25 IST), while the engine runs, save:
   - `data/capture/<today>/ws.jsonl` (raw frames)
   - `curl -s localhost:8000/api/v1/market-data/health?index=NIFTY` once per minute
     (server has API auth middleware — include the API key header if enforced)
   - backend log lines matching `WS_STARTED|WS_ERROR|WS_RECONNECT|TICK_LOOP|TICK_QUEUE|TICK_FIRST_QUOTE|MARKET_OPEN_ENTRY`
3. Offline analysis (local, scratchpad): for the 09:15–09:20 window compare
   (a) distinct `symbol` values seen in `ws.jsonl` frames,
   (b) `_ws_subscribed_symbols` (visible in health payload / WS_STARTED log),
   (c) keys of the health endpoint recv map.
   Match against the hypothesis signatures above. **Stop and report which hypothesis is
   proven before writing any fix.**

### Phase 0.5 — low-risk observability hardening (can ship immediately, tiny diff)

These change no behavior and make H1/H3 distinguishable even without RAW_CAPTURE:

4. In `strategy_runner.py` `_on_ws_message`: replace the bare `except Exception: pass`
   (line ~806-808) with a counter `self._ws_enqueue_error_count += 1` plus ONE rate-limited
   warning (`WS_ENQUEUE_DROPPED | count=N | err=...`, log at most once per 60s). Also add
   `self._ws_frames_received += 1` at the top of the callback (before any filtering) and
   `self._ws_frames_filtered += 1` when `sym`/`ltp` check fails. Initialize all three in
   `__init__` next to `_tick_received_at_cache` (line ~178).
5. In `market_data_health_routes.py`: expose the three counters in the `/health` response.
6. This is instrumentation-only: no gate, no execution logic touched. Still run
   `pytest` (baseline: 1219 passed via `.venv/bin/python -m pytest pythonbackend/tests/`)
   and `npx tsc --noEmit` untouched-frontend sanity.

### Phase 1 — the fix (approval gate: present the proven hypothesis first)

7. Fix ONLY the proven layer, minimally:
   - H1 → fix connect/subscribe (auth payload, SSL_CERT_FILE parity with the c959abd macOS
     fix, symbol format via Symbol Master validation).
   - H2 → extend key extraction in `_on_ws_message` to the actual Fyers frame schema seen in
     `ws.jsonl` (e.g. accept the real LTP key). Do NOT invent fallbacks beyond what frames
     prove (Architecture Law #4).
   - H3 → re-capture the running loop at (re)start: store `self._loop = asyncio.get_running_loop()`
     inside `_start_ws()` each time it runs (it already does — verify the reconnect path
     `_stop_ws()/_start_ws()` in tick_processor.py:890-893 rebuilds the closure with the live
     loop; if `_start_ws` is called from a non-async context anywhere, that's the bug).
   - H4 → normalize the cache key at the single write point (tick_processor.py:82/102), never
     at the read points.
8. Also reconcile the UI conflict: identify what fed UI LTP on 2026-07-10 while WS was dead.
   Check whether the candle loop / REST `fetch_quotes` path also writes anything the
   table-snapshot reads. Document the answer in the PR body — if a REST path can mask a dead
   WS, say so explicitly (do not "fix" it by adding fallback logic).

## Edge cases a weaker model would miss

- `except Exception: pass` in a broker callback means the failure mode produces **zero log
  evidence** — do not conclude "no frames" from silent logs alone; that's exactly what H3 looks like.
- `ce_age == pe_age` to the microsecond means the ages came from a **shared fallback baseline**
  (e.g. `_ws_last_connect_at`), not per-symbol ticks — don't chase per-symbol staleness causes.
- The stale watchdog reconnect loop (`_stop_ws`/`_start_ws`) **rebuilds the callback closure**;
  a fix that only works on first start can still fail after the first reconnect. Test both.
- `WS_RECONNECT_STALE_TICKS ... last_error=None` means the socket thinks it is healthy —
  reconnecting cannot fix H2/H3/H4; the loop is a symptom, not the disease.
- RAW_CAPTURE is fail-safe (self-disables on internal error) — check for a
  `RAW_CAPTURE_DISABLED` line before trusting an empty `ws.jsonl`.
- Deploy caution: the user trades LIVE daily from 09:15 IST. Merge + deploy **only after
  15:30 IST close**. `LIVE_TRUTH_RECOVERY_ENABLED=true` is set in the server `.env` — leave it.
- Local mac needed `SSL_CERT_FILE` patched for Fyers WS (commit c959abd) — a local repro
  failing to connect may be an environment artifact, not the production bug.
- Git workflow: feature branch + PR, never main; `git commit --no-verify` (pre-commit hook
  false-positives on `indicator_model`).

## Acceptance criteria

- [ ] Phase 0 evidence bundle saved and one hypothesis proven with file/line/log citations.
- [ ] During a live session: `GET /api/v1/market-data/health` shows a distinct, advancing
      `recvAt` per subscribed symbol (10/10), refreshed ≈ every second.
- [ ] No `WS_RECONNECT_STALE_TICKS ... last_error=None` loop across a full session.
- [ ] `TICK_FIRST_QUOTE_RECEIVED` fires for every strike shortly after 09:15.
- [ ] Orchestrator stays in selected LIVE mode (no `WAITING_FOR_FIRST_TICK` downgrade);
      one `MARKET_OPEN_ENTRY_DECISION` line exists with a valid terminal outcome.
- [ ] New counters visible in `/health`; `_ws_frames_received` > 0 and
      `_ws_enqueue_error_count == 0` during the session.
- [ ] `.venv/bin/python -m pytest pythonbackend/tests/` — 1219+ passed, 0 failed.
- [ ] If any strategy-path file changed: sandboxed replay cert (same-tree before/after hash
      identity) + `python -m parity.test_restart_parity` pass.
