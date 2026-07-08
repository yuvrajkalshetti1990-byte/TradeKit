# OBSERVABILITY.md — production observability architecture

> Goal: **a production incident should be diagnosable without SSH whenever
> possible** — via API endpoints, the dashboard, and structured log events.
> Sections marked **[EXISTS]** document current behavior; **[PROPOSED]** items
> are the defined target for future phases (no code for them ships with this
> document).

---

## 1. Correlation & identity model

| ID | Where it lives | Notes |
|---|---|---|
| **Trade ID** `trade_id` | `trades` PK; every ENTRY_EVIDENCE / exit / BOOK log line | [EXISTS] the primary correlation key across runtime, DB, API, UI |
| **Session ID** `created_session_id` / `resolved_session_id` | `trades` columns; `engine_sessions` table | [EXISTS] ties a trade to the engine session that created/resolved it |
| **Order IDs** `client_order_id`, `broker_order_id`, `broker_exchange_order_id` | `trades` LIVE columns + `live_orders` table | [EXISTS] client id is ours (idempotency); broker ids come from ACKs |
| **Correlation ID** `correlation_id` | `trades` LIVE column; `live_orders` | [EXISTS in schema] stamped on the LIVE order path; joins order→fill→trade |
| **Straddle group** `straddle_group_id` | `live_orders` | [EXISTS] treats a straddle's two legs as ONE action in guards |
| **Strategy ID** | today: `index_name` + config hash (`RUNTIME_STARTUP_DIAGNOSTICS \| configHash=… strategyHash=…`) | [EXISTS] one strategy per index; a dedicated `strategy_id` becomes necessary only with multi-strategy-per-index [PROPOSED] |
| **Request ID** | — | [PROPOSED] middleware-assigned UUID echoed in responses + logs; today, correlate by timestamp + endpoint |

**Rule**: every new subsystem log line carries the most specific ID it has
(trade > order > strike > index).

## 2. Structured logging **[EXISTS]**

Convention: `EVENT_NAME | key=value | key=value` — pipe-delimited, grep-first.
Event names are load-bearing API for operators and monitor scripts: renaming
one is a breaking change (the modernization phases preserved logger names and
event strings byte-for-byte for this reason).

Canonical events by subsystem (non-exhaustive; grep the name to find the owner):

- **Startup/lifecycle**: `LIVE_DAILY_RESET`, `LIVE_RECOVERY_SCAN_STARTUP*`,
  `LIVE_STARTUP_RECON`, `RUNTIME_STARTUP_DIAGNOSTICS`, `*_SKIPPED` (fail-open
  boot, fail-closed trading), `LIFECYCLE_REGISTRY_CLEANUP`.
- **Recovery**: `CLEAN_START`, `CRASH_RECOVERY`, `REHYDRATION PNL SEEDED`,
  `PER_STRIKE_BANKED_SEEDED`, `OFFGRID_REPLAY_FILTER`.
- **Market data / ticks**: `WS_STARTED`, `TICK_WAITING_FOR_FIRST_QUOTE`,
  `TICK_FIRST_QUOTE_RECEIVED`, `TICK_GATE_BLOCK`, `FYERS_429_RETRY/EXHAUSTED`,
  `OFFGRID_CANDLE_REJECTED`, `STRIKE_DROPPED`.
- **Day open**: `DAY_OPEN_*`, `BACKFILL_ANCHOR_MISSING`, `FORENSIC_BOOTSTRAP`.
- **Entries/exits**: `ENTRY_EVIDENCE` (trade id, strike, price, trigger,
  indicators), `TICK_FORCED_SHORT/LONG`, `TICK_EXIT_SHORT/LONG`,
  `ENTRY_REJECTED_BY_ADAPTER`, `SR_LIVE_ENTRY_BLOCKED` (+ reasons list).
- **LIVE routing**: `LIVE entry blocked | reasons=[…] | runtimeFacts: …`
  (full fact evidence inline), `EXEC_ORCH_AUTOSTART_ENGINE`.

Each major-subsystem line should carry (and the existing events largely do):
timestamp (logging framework), subsystem (logger name), strategy (index),
trade/order id when applicable, the decision taken, and the outcome/reasons.
**[PROPOSED]** add explicit `latency_ms=` fields where §3 metrics need them.

## 3. Metrics

**[EXISTS] surfaces**: the UI debug strip (`BAR#`, `FRESH`, `LAST BAR`,
`SNAP`, `RENDER`), `/api/v1/strategy/status` (`lastDataReceivedAt`,
`invariant_breach`, warmup/bar state), `tick_feed_status` (per-symbol ages,
freshness gates), `/api/v1/market-data/*` health routes,
`/api/v1/system/diagnostics`, `/api/v1/live/diagnostics` (config/git/mode
parity snapshot), `/api/v1/mtm/summary` (incl. `warnings[]` and per-scope
protection state), `scratch/monitor_*.py` JSONL logs.

**Defined metric set** (names are the contract; [P] = proposed, not yet emitted):

| Metric | Definition | Today |
|---|---|---|
| `ws_tick_latency_s` | now − last WS tick per subscribed symbol | EXISTS as `tick_feed_status` ages; [P] export |
| `tick_freshness_s` | max(CE age, PE age) per strike; gate at 60s | EXISTS (gate + `TICK_GATE_BLOCK`); [P] export |
| `bar_freshness_s` | now − `last_data_received_at` | EXISTS (`FRESH` strip; yellow >120s, red >300s) |
| `day_open_acquisition_latency_s` | 09:15:00 → first accepted anchor per strike; plus source + confirmed flags | source/confirmed EXIST in snapshot; latency [P] |
| `indicator_latency_ms` | bar receipt → indicators updated | [P] (bounded today by candle-loop logs) |
| `signal_latency_ms` | indicators → proc_signal decision | [P] |
| `entry_latency_ms` | decision → adapter/broker accept | [P] (timestamps exist on trades: `submitted_at`) |
| `broker_api_latency_ms` | per REST call, per broker | [P] (429 events EXIST) |
| `order_ack_latency_ms` | submit → `acknowledged_at` | columns EXIST; metric [P] |
| `fill_latency_ms` | ack → `filled_at` | columns EXIST; metric [P] |
| `exit_latency_ms` | exit decision → close accepted | [P] |
| `readiness_health` | blockers count + names, per gate evaluation | EXISTS via `/live/readiness` + blocked-entry logs |
| `engine_health` | engineRunning / isWarmingUp / invariant_breach / barIndex | EXISTS via `/strategy/status` |

**[PROPOSED] export path**: a `/api/v1/metrics` endpoint (Prometheus text
format) fed from the existing in-process facts — no new state, just exposure.

## 4. Production troubleshooting flows (no SSH)

Each flow uses only: dashboard panels, API endpoints, and (if log access
exists via pm2 UI) grep-able event names.

**No entry fired**
1. `/strategy/status`: `engineRunning`? `isWarmingUp`? `invariant_breach`
   (HALTED badge vs STOPPED)? 2. `/table-snapshot`: strike LTPs non-zero
   (P0 feed), `openReliable`? 3. `/mtm/summary`: ACCOUNT scope halted (kill
   switch blocks all entries)? 4. LIVE only — `/live/readiness`: blocker list
   is the answer verbatim; logs `SR_LIVE_ENTRY_BLOCKED | reasons=[…]`.
   5. Forced entry specifically: was it armed before 09:15? `forced_entry_used`
   one-shot already consumed? `TICK_GATE_BLOCK` (stale leg ticks)?

**No exit fired**
1. Exits are tick-authority: `/market-data` health + debug strip `FRESH`.
2. `TICK_GATE_BLOCK` for the strike (tick older than 60s freezes trading).
3. Exit readiness is minimal by design (ADR-005) — if LIVE exit blocked,
   `evaluate_exit_readiness` blockers name the transmit problem.

**Day-open issues** — `/table-snapshot` `dayOpenSource/Confirmed/Mismatch/
openReliable`; `—` in OPEN = honest "unreliable", not a bug. Log chain:
`DAY_OPEN_*` → `BACKFILL_ANCHOR_MISSING` → 09:18 confirmation. Repair tool
(engine stopped): `repair_entry_prices.py --dry-run`.

**Broker failures** — `/auth/status` (sole connection truth), `/live/
capabilities`, `FYERS_429_*` (rate limit — do NOT parallelize history),
`-300 Invalid symbol` → validate the generated symbol against the master
BEFORE blaming WS/frontend (CLAUDE.md §5).

**Readiness failures** — `/live/readiness` blocker names map 1:1 to facts:
`NOT_READY_staticIpv4Ok` → egress IP ≠ server IP (see `factEvidence.egressIp`
in the blocked-entry log); `NOT_READY_brokerSessionReady` → re-login;
`KILL_SWITCH_NOT_DISENGAGED` / `EXECUTION_NOT_ARMED` → operator actions.

**Restart failures** — startup logs in order: `LIVE_DAILY_RESET` →
`CLEAN_START`/`CRASH_RECOVERY` → `REHYDRATION PNL SEEDED` →
`PER_STRIKE_BANKED_SEEDED`. Any `*_SKIPPED` line = full traceback attached
(Phase 1). DAY P&L = ₹0 after restart → check the seeding lines fired.

**Replay mismatches** — run the parity ladder in order: `parity_diff`
(internal drift) → `tv_parity_diff` (authoritative; if internal passes but TV
fails, BOTH reference and engine are wrong — fix reference_pine.py first) →
golden-scenario hashes → `OFFGRID_REPLAY_FILTER` counts (contaminated DB
candles distort indicators).

**Position reconciliation** — `/live/diagnostics` + `LIVE_STARTUP_RECON |
ok=… blocked=…`; dirty recon REJECTS new LIVE submissions (never re-routes,
never auto-squares-off — ADR-006 #4); clear by resolving the named diffs.

**MTM issues** — `/mtm/summary` per-scope `last_trigger_reason/time`,
`last_squareoff_status`, `warnings[]`. Scope semantics differ by design
(ACCOUNT latches, STRATEGY/MANUAL don't — ADR-006 #6). "Session P&L" in the
manual panel is all-time (known labeling issue, Session 19). Same-session
banked-vs-restart divergence: validate BOTH immediate post-exit state AND
post-restart rehydration (CLAUDE.md §8).

## 5. Gaps register (honest)

1. No request-ID middleware; no metrics export endpoint; latency fields not
   yet emitted ([PROPOSED] above).
2. Log access still requires pm2/SSH on the prod box — a read-only
   `/api/v1/logs/events?name=…` tail endpoint would close the "without SSH"
   goal for log-level flows. [PROPOSED]
3. `save_operational_event()` known-broken kwargs at some call sites
   (pre-existing, frozen-adjacent — do not fix without instruction).
