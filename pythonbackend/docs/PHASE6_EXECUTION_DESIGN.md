# Phase 6 — StrategyRunner LIVE Preparation: Design & Migration Plan

> Status: DESIGN ONLY (no code). Implementation requires separate explicit
> approval per item. Even after implementation, LIVE remains disabled behind
> the existing gates. Date: 2026-06-11.

## 0. Design constraints (non-negotiable, inherited)

1. StrategyRunner never calls broker APIs directly (Architecture Law; today it
   imports only `get_broker_adapter` — preserved by Phase 1D's subprocess test).
2. PAPER behavior byte-identical after migration: replay cert + restart parity
   + 523-test suite must pass unchanged.
3. Fail-closed everywhere: no fill without broker confirmation, no LTP-as-fill,
   no silent retry, ambiguity → UNKNOWN + RECONCILIATION_REQUIRED.
4. Broker Registry remains the single LIVE-enablement authority (Phase 1C).
5. Frozen files stay frozen: `entry_engine.py`, `db/models.py`, `db/database.py`,
   runner rehydration block. The integration point is `_execute_entry` /
   `_execute_exit` *call boundaries*, not signal logic.

## 1. Target architecture

```
StrategyRunner (signals only — UNCHANGED decision logic)
   │  ExecutionIntent (side, label, qty=lots, price_ref, correlation_id)
   ▼
ExecutionService  ──────────────  single choke point, broker-agnostic
   ├── RiskGate.check(intent)            → ALLOW / BLOCK(reason)
   ├── OrderStateMachine                 → owns live_orders transitions
   ├── ExecutionAdapter (selected once, from Broker Registry routing)
   │     ├── PaperExecutionAdapter      (existing — instant simulated fill)
   │     └── ZerodhaLiveAdapter         (future — real, double-gated)
   ├── FillService                      → broker_fills → trade record
   └── ReconciliationService            → pre-entry clean check + post-ACK sync
```

### 1.1 ExecutionService (new: `app/execution/execution_service.py`)
- Sole entry: `async execute(intent: ExecutionIntent) -> ExecutionOutcome`.
- Runner change is ONE line class-level: `self.broker_adapter.place_order(...)`
  call sites (`_execute_entry`/`_execute_exit`) route through the service.
  Signal/exit logic untouched.
- Holds the correlation-id family (Phase 5 pattern: one id threads intent →
  order → fills → events → logs).
- PAPER path: service delegates straight to PaperExecutionAdapter — identical
  behavior, just one indirection (regression-provable).

### 1.2 RiskGate (new: `app/execution/risk_gate.py`) — ALL checks fail-closed
| Check | Source of truth |
|---|---|
| LIVE enabled at all | Broker Registry routing (`strategyExecutionMode`) — never StrategyConfig |
| Reconciliation clean | `is_live_entry_blocked_by_reconciliation()` (exists, Phase 3) + "no state recorded" = BLOCK for LIVE (stricter than PAPER) |
| Duplicate entry | open `live_orders` scan (exists in LIVE-6B) + per-strike active-trade check |
| Stale data block | exchange-timestamp freshness (Phase 2 `_EXCHANGE_STALENESS_MAX_S`) on the entry-relevant quote |
| Order rate guard | token bucket: ≤8 orders/sec (below Kite 10/s), ≤300/min (below 400), daily counter vs 5,000 (SEBI/broker, Phase 1F) |
| Broker kill switch | new `live_kill_switch` flag (DB-persisted, CLI/route settable): BLOCKS all LIVE intents; PAPER MTM ACCOUNT kill switch stays separate and unchanged |
| Lot/tick validity | instrument master (resolver) — never hardcoded (replaces `NIFTY_LOT_SIZE_FOR_MANUAL_TEST=65` for LIVE path; lot-size changes per expiry cycle) |
| Market session | NORMAL_OPEN only for entries |

### 1.3 BrokerAdapter interface cleanup
Today there are TWO `ExecutionAdapter` definitions (`contracts.py` Protocol +
`interfaces.py` ABC) and TWO `OrderRequest` (`contracts.py`, `models.py`).
Cleanup: keep `interfaces.py` ABC + `models.py` dataclasses as canonical;
`contracts.py` re-exports (deprecation note) until call sites migrate. No
behavior change — import shuffle with tests pinning identity.

### 1.4 PaperBrokerAdapter vs LiveBrokerAdapter separation
- `PaperExecutionAdapter` (exists): unchanged, fills immediately, writes PAPER
  trades only.
- `ZerodhaLiveExecutionAdapter` (future): real `place_order` via the LIVE-6B
  hardened path (tag, token-source gate, state machine). Keeps BOTH existing
  hard gates (`LIVE_SEND_CAPABILITY_IMPLEMENTED` source constant + env) — the
  service NEVER constructs it unless registry routing says LIVE *and* gates
  pass. Selection happens in one factory, logged loudly at startup.

### 1.5 OrderStateMachine formalization
`db/live_models.py` already owns states + `validate_live_order_transition` +
audited `update_live_order_status` (proven in Phases 1D/3). Formalization =
extract a thin `OrderStateMachine` class wrapping those functions (no new
states, no transition changes) so ExecutionService and the Phase 3 sync share
one object. The Phase 3 UNKNOWN-bridge becomes a named method
(`resolve_divergence(target)`).

### 1.6 Broker-confirmed fill handling (FillService)
- Reuses Phase 3 `live_order_sync` verbatim: history = status authority,
  tradebook = fill authority, idempotent `broker_fills`, never LTP.
- New: `PARTIALLY_FILLED` aggregation → a LIVE trade record opens ONLY when
  fills cover the full requested qty (full-or-nothing for strategy trades in
  v1; partial-timeout policy below). Trade entry price = qty-weighted broker
  fill average. DB `trades` writes go through existing `db/models` functions.
- Partial-fill policy v1 (simplest safe): if not fully filled within
  `FILL_TIMEOUT_S` (config, e.g. 120s) → cancel remainder (single cancel, no
  retry), record partial as a reduced-qty trade, flag
  `PARTIAL_FILL_OPERATOR_REVIEW` event. Never average-up by re-ordering.

### 1.7 Reconciliation before entry
ExecutionService calls ReconciliationService BEFORE every LIVE entry:
persisted recon state must be CLEAN *and* fresher than `RECON_MAX_AGE_S`
(e.g. 300s); else BLOCK with `RECONCILIATION_STALE`. The Phase 3 CLI becomes a
scheduled task (asyncio task inside the service, NOT in StrategyRunner) doing
the read-only orderbook/tradebook diff every N minutes during session.

### 1.8 SEBI/broker tagging compliance
Every LIVE order carries Kite `tag` (Phase 1E format, family `TKSTRAT<8hex>`
for strategy orders vs `LIVE6B…` manual test). Static-IP + rate guard +
daily-token posture per `BROKER_REGULATORY_READINESS.md`. If exchange/broker
later mandates explicit algo-id fields, they enter `OrderRequest` as optional
broker-specific extras — adapter-level, never in StrategyRunner.

## 2. Migration plan (each step separately approvable, PAPER-green after each)

| Step | Change | Risk | Proof |
|---|---|---|---|
| M1 | Interface cleanup (1.3) | low | suite + import-identity tests |
| M2 | ExecutionService wrapping PaperExecutionAdapter; runner call sites routed through it | medium (touches runner — BlastContext first) | replay cert + restart parity + suite; PAPER byte-identical |
| M3 | RiskGate in service, PAPER mode = transparent pass-through (log-only) | low | suite + gate unit tests |
| M4 | OrderStateMachine extraction + FillService (mocked broker) | medium | Phase 3 tests reused + lifecycle mocks |
| M5 | ReconciliationService scheduler (read-only) | medium | mocked scheduler tests |
| M6 | ZerodhaLiveAdapter real implementation behind BOTH hard gates (still disabled) | high — Class C planner gate again | full mocked lifecycle: entry→ACK→fills→trade; rejected; partial+cancel; ambiguous→UNKNOWN; restart recovery |
| M7 | Kill switch + rate guard wiring | medium | fail-closed tests |
| M8 | Supervised LIVE pilot: 1 strategy order, 1 lot, operator watching — only after M1–M7 green, server checklist done, broker confirmation (1F §7D) | — | go/no-go per FINAL GLOBAL RULE |

## 3. Explicitly NOT in Phase 6
UI LIVE controls (Phase 7) · auto square-off of real positions · any retry
logic · multi-account execution · options strategy changes of any kind.

## 4. Validation matrix (Phase 6 exit)
- Ownership: runner → ExecutionService → adapter only (subprocess import test
  extended to the service).
- No direct broker import in runner/service-PAPER path.
- Mocked broker lifecycle: all 8 M6 scenarios green.
- Fail-closed reconciliation: stale/missing recon blocks entry.
- No-LTP-as-fill AST guard extended to FillService.
- PAPER regression: replay cert SHA-256 identical; restart parity 375 bars;
  full suite green ×2.
- Dry-run/live adapter separation: PaperExecutionAdapter never constructs or
  imports the live adapter (source guard).
