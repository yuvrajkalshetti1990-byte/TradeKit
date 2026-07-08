# Frontend State & Polling Architecture (Phase 10, 2026-07-08)

## Current model

- **View-only frontend** (Architecture Law #1): no strategy computation, no
  fallback values. Every panel renders backend API responses.
- **One polling primitive**: `hooks/usePolling.ts`. All periodic fetches go
  through it — `setInterval` is banned in components (the single remaining
  exception is `StartupOrchestrator`'s OAuth-callback `pollRef`, a
  start/stop-on-demand poller tied to the login flow's lifecycle, documented
  inline).
- **Status ownership**: `page.tsx` owns `selectedIndex` + the shared
  `mtmSummary` (5s) consumed by the top bar, `AccountSummary`, and
  `OngoingTradesTable`. Engine status is owned by `StartupOrchestrator`
  (`/strategy/status`), connection status by `Navbar` (`/auth/status`).
  Components never duplicate another component's poll for the same data —
  when a second consumer appears, lift the poll to the nearest shared owner
  (as `mtmSummary` already is), do not add a parallel interval.

## Poll inventory (post-Phase 10)

| Owner | Endpoint | Interval | Hook options |
|---|---|---|---|
| `StrikePricesTable` | `/strategy/table-snapshot` | 5s | (pre-existing adopter) |
| `page.tsx` | `/mtm/summary` | 5s | immediate |
| `PinePnLTable` | `/strategy/status` | 3s | enabled: mounted |
| `OngoingTradesTable` | `/manual-trades` | 2s | (pre-existing adopter) |
| `StartupOrchestrator` | `/execution-mode` | 4s | immediate: false (mount effect owns first load) |
| `StartupOrchestrator` | `/strategy/status` | 2s | immediate: false, enabled while WARMING_UP/STARTING/READY |
| `BrokerRoutingSettings` | readiness summary | 5s | immediate: false (loadAll owns first load) |
| `SystemDiagnostics` | `/system/diagnostics` | prop | deps: [indexName]; reset-on-resubscribe kept as its own effect |
| `BrokerAuthCapabilities` | `/auth/status` | prop | isCancelled() replaces ad-hoc `alive` flag |
| `TradingChart` | (local countdown) | 1s | enabled: mounted |
| `Navbar`, `AccountSummary`, `ValidationDashboard`, `SystemHealthPanel`, `trades/page` | various | various | (pre-existing adopters) |

## Why polling is retained (for now)

1. The backend exposes REST only — there is no push channel yet; inventing one
   is a backend feature, out of scope for a behavior-preserving phase.
2. Poll intervals are part of observed UI behavior (staleness banners in
   `StrikePricesTable` key off data ages tuned to these cadences).
3. The dirty-ref pattern (unsaved-form protection, CLAUDE.md Session 18)
   assumes poll-driven hydration; changing the transport must not race it.

## Migration path → SSE/WebSocket (future, needs its own approval)

1. **Backend**: add `GET /api/v1/stream` (SSE first — simpler than WS, works
   through the existing nginx proxy with `proxy_buffering off`). One event
   type per current endpoint payload: `table-snapshot`, `status`,
   `mtm-summary`, `manual-trades`. The engine already computes each of these
   per tick/bar; publish on change instead of recomputing per request.
4. **Frontend**: add `useEventStream(eventType)` beside `usePolling` with the
   same consumer contract (components keep their setState logic). Migrate one
   panel at a time; keep `usePolling` as the automatic fallback when the
   stream is disconnected (explicit, documented fallback — surfaced in the
   UI as a "polling" badge, never silent).
3. **Cutover rule**: a panel switches transport only after its SSE payload is
   proven byte-identical to its polled payload for a full session (shadow
   comparison, same discipline as engine parity gates).
4. **End state**: `usePolling` remains for genuinely low-frequency panels
   (diagnostics), SSE covers the live-data panels, WS only if bidirectional
   needs appear (none today — all writes are plain POSTs).
