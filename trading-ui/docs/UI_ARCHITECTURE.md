# UI_ARCHITECTURE.md

The frontend equivalent of `ARCHITECTURE.md`. This is the living reference for how
`trading-ui/` is structured: who owns which fact, who polls, who fetches, who renders.

> Status: **Phases 0–6 implemented.** The Laws, domains, and ownership tables below
> are binding for all new frontend work. The rollout record and the original
> reverse-engineering audit live in the project plan (`frontend-ia-redesign`).
>
> Last updated: 2026-07-13

---

## 1. Frontend Architecture Law (non-negotiable)

**Law 1 — Frontend is VIEW ONLY.**
No business logic. No strategy calculation. No execution decision. No readiness
calculation. No duplicated backend logic. (Extends backend Architecture Law #1.)

**Law 2 — One Fact. One Owner. One Poller. Many Views.**
Every runtime fact has exactly one polling owner. Components never independently
fetch the same information.

**Law 3 — Pages compose. Domains own.**
Pages never own runtime state.

**Law 4 — Components render. Providers fetch.**
Business state lives only inside providers.

**Law 5 — Never compute backend facts again inside React.**
Display only. If the backend can derive a value, the frontend renders it — never
recomputes it.

Corollaries that carry over from the backend:
- The strike table's sole data source is `GET /api/v1/strategy/table-snapshot`.
  Under Law 2 the **provider** is that single consumer; the table renders what it gets.
- `connected` / `broker` come only from `/auth/status` — never from a broker-specific endpoint.
- No undocumented fallback logic, no mock defaults, no silent retries.

---

## 2. Domain ownership

Eight domains. Each owns its APIs, provider, components, and polling.
**Pages compose domains. Domains never depend on pages.**

| Domain | Owns |
|---|---|
| **Auth** | broker authentication, connection state, Fyers OAuth/token lifecycle |
| **Market** | strike table snapshot, market-data health, index quotes, `selectedIndex` |
| **Strategy** | engine status, MTM (all scopes), strategy trades, manual PAPER trades |
| **Execution** | selected mode, execution arm, emergency stop, capability, market-open entry |
| **Broker** | accounts, routing, broker readiness, capabilities |
| **Validation** | validation summary, system diagnostics, live readiness, reconciliation |
| **History** | closed trades, Pine P&L table, charts, backtest |
| **Settings** | strategy config, trading config, automation, risk limits |

---

## 3. Provider ownership (polling authority)

Four providers. Each polls **only** its own APIs, through its own service.
A single mega-provider is explicitly rejected — it recreates the god-component
problem at the data layer and forces unrelated re-renders.

### AuthProvider
| Fact | Endpoint | Interval |
|---|---|---|
| connection / broker | `/auth/status` | 5s |
| Fyers token validity | `/auth/fyers/token-status` | 2s (only while OAuth wait is active) |

### MarketProvider
| Fact | Endpoint | Interval |
|---|---|---|
| strike rows | `/api/v1/strategy/table-snapshot?index=<selected>` | 3s |
| tick-feed health | `/api/v1/market-data/health?index=<selected>` | 5s |
| index ticker (NIFTY/BN/VIX) | `/api/v1/market/index-quotes` | 5s |

Owns `selectedIndex` — the selected index is a Market fact, not a page fact.

### StrategyProvider
| Fact | Endpoint | Interval |
|---|---|---|
| engine status, freshness, config echo | `/api/v1/strategy/status?index=<selected>` | 2s |
| selected execution mode | `/api/v1/live/execution-mode` | 4s |
| MTM (account / strategy / manual) | `/api/v1/mtm/summary?index=<selected>` | 5s |
| strategy P&L rows | `/api/v1/strategy/trades?index=<selected>` | 5s |
| manual PAPER rows | `/api/v1/manual-trades?index=<selected>` | 2s |

### ValidationProvider *(lazy — mounted only when the Validation surface is open)*
| Fact | Endpoint | Interval |
|---|---|---|
| validation summary | `/api/v1/strategy/validation-summary` | 30s |
| system diagnostics | `/api/v1/system/diagnostics` | 5s |
| live + broker readiness | `/api/v1/live/readiness`, `/api/v1/broker/readiness` | 5s |

### Provider dependency rules
1. Providers never depend on pages.
2. Components never fetch.
3. Components consume provider state.
4. Services are called only by providers.
5. A provider needing another domain's fact (e.g. Strategy needs `selectedIndex`)
   consumes that provider's context read-only — it never re-fetches it.

**Measured** with a headless browser (`scripts/count-polls.js`), 60s steady-state
window on the dashboard tab, backend DOWN so the count equals the pure poller count
(a failed fetch costs one request and doesn't change the interval; backend-up counts
are latency-modulated and NOT comparable across runs):

| | before Phase 1 | after Phase 1 | after Phase 3 |
|---|---|---|---|
| desktop | 226 req/min | 179 | **155** (−31%) |
| mobile | 226 req/min | 137 | **113** (−50%) |

The identical 226 on both viewports was the proof of the double-mount: the viewport
made no difference because React mounted the mobile *and* desktop trees regardless
and CSS hid one. Phase 1 removed those duplicates (`table-snapshot` 40→20,
`market-data/health` 24→12, `live/execution-mode` 30→15). Phase 3 collapsed the
remaining multi-owner facts (`/auth/status` 3 owners → 1, `/market/index-quotes`
2 → 1, `/live/execution-mode` 4 fetch sites → 1). After Phase 3 every endpoint's
count is exactly `poll-rate × 1` — one fact, one poller, verified.

---

## 4. API ownership — `services/`

```
services/
  market.ts      table-snapshot · market-data/health · index-quotes
  strategy.ts    strategy/status · mtm/* · strategy/trades · manual-trades · book · risk-controls
  broker.ts      auth/status · auth/fyers/* · broker/accounts · broker/routing · live/*
  validation.ts  validation-summary · system/diagnostics · live/readiness · broker/readiness
  history.ts     strategy/history · chart-data · backtest
```

- **All HTTP requests originate only from services.** One `fetch` boundary in the app.
- **Providers call services. Components never call `fetch()` directly.**
- Services own URL construction, query params, error normalization, response typing.
- **Relative URLs only.** No `http://localhost:8000` — absolute localhost URLs break
  on the production server, which proxies through nginx.

Enforcement gate (Phase 4): `grep -rn "fetch(" components/ features/ app/` returns
zero hits outside `services/`.

---

## 5. Component ownership

Every major component declares: Owner · Consumes · Produces · Polling · API · Children.
**Target state — after Phase 3 no component polls; after Phase 4 no component fetches.**

| Component | Owner domain | Consumes | Produces | Polling | API | Children |
|---|---|---|---|---|---|---|
| `StrikePricesTable` | Market | MarketProvider | nothing | None | None | — |
| `Navbar` | Auth + Market | AuthProvider, MarketProvider | nothing | None | None | AITradingChat |
| `StartupOrchestrator` | Execution | StrategyProvider, AuthProvider | start/stop intent | None | via service | — |
| `AccountSummary` | Strategy | StrategyProvider | book / risk intent | None | via service | MtmProtectionPanel(STRATEGY) |
| `OngoingTradesTable` | Strategy | StrategyProvider | exit intent | None | via service | MtmProtectionPanel(MANUAL) |
| `PinePnLTable` | Strategy | StrategyProvider | book intent | None | via service | — |
| `MtmProtectionPanel` | Strategy | StrategyProvider | save / reset intent | None | via service | — |
| `SystemHealthPanel` | Validation | ValidationProvider | nothing | None | None | BrokerAuthCapabilities, SystemDiagnostics |
| `SystemDiagnostics` | Validation | ValidationProvider | nothing | None | None | — |
| `BrokerAuthCapabilities` | Validation / Auth | AuthProvider | nothing | None | None | — |
| `ValidationDashboard` | Validation | ValidationProvider | nothing | None | None | — |
| `TradingChart` | History | HistoryProvider / service | nothing | None | via service | — |
| `TradingHistory` | History | service (one-shot) | nothing | None | via service | — |
| `BrokerRoutingSettings` | Broker | AuthProvider + service | routing intent | None | via service | — |

**"Produces: intent"** = the component raises a user action (start engine, book trade,
save MTM config). The provider/service performs it. The component never decides.

---

## 6. Information hierarchy

Four operator priorities. **All layout work must respect these.**

| Priority | Facts | Placement |
|---|---|---|
| **P0** — always visible, no navigation | Engine State · Selected Mode · Broker Connection · Emergency Stop · Open Position · MTM · Tick Feed · Market Open Entry | global chrome + command bar |
| **P1** — primary surface (default view) | Strike Table · Orders · Active Trades · Risk Limits | dashboard body |
| **P2** — one click away | Validation · Diagnostics · Readiness · Reconciliation | Validation surface |
| **P3** — deliberate navigation | History · Charts · AI Analysis · Settings | routes / modals |

**Closed in Phase 6:** Tick Feed (● TICK chip) and Market Open Entry (◔ MOE ARMED
chip) sit in the command bar next to Last Data; an engaged Emergency Stop shows a
pulsing ⛔ E-STOP chip in the Navbar; Selected Mode was already a Navbar badge.
Deep detail (per-strike MOE decisions, readiness breakdowns) stays in Validation —
the chips are pointers, not duplicates.

### Layout zones
1. **Global chrome** (Navbar) — connection · index ticker · engine badge · mode badge. P0 authorities.
2. **Command bar** — ONE StartupOrchestrator · account MTM pill → `MtmProtectionPanel(ACCOUNT)` · emergency stop · QTP · refresh. P0.
3. **Primary surface** — StrikePricesTable (index-aware) + AccountSummary. P1.
4. **Secondary** — OngoingTradesTable (manual PAPER). P1.
5. **Drill-downs** (lazy-mounted) — Validation (P2) · History / Charts (P3).

Desktop and mobile render the **same tree** responsively. Mount one, never both.

---

## 7. Navigation hierarchy

- **Sidebar** — routes: `/` (Dashboard) · `/trades` · `/backtest` · `/ai-analysis`; opens Strategy/Trading settings modals.
- **In-page tabs** (`/`) — dashboard · charts · history · validation.

**[current]** Two nav systems overlap: the `/trades` route and the in-page "history"
tab both show trade history, and `PinePnLTable` is reachable only from `/trades`.
Phase 6 keeps ONE entry point per surface.

---

## 8. Folder structure (target)

```
trading-ui/
  app/                     routes; pages compose features, own no runtime state
  features/
    market/                components + hooks for the Market domain
    strategy/
    execution/
    validation/
    broker/
    history/
    settings/
  components/ui/           shared visual primitives (§9)
  providers/               AuthProvider · MarketProvider · StrategyProvider · ValidationProvider
  services/                the ONLY fetch boundary (§4)
  theme/                   tokens, colors, spacing
  hooks/                   usePolling — the polling engine, called only inside providers
  docs/UI_ARCHITECTURE.md  this file
```

---

## 9. Shared UI layer — `components/ui/`

Goal: **every dashboard surface speaks one visual language.**

`StatusBadge` · `HealthBadge` · `MetricCard` · `SectionCard` · `Panel` ·
`DataTable` · `LoadingState` · `EmptyState` · `Timestamp` · `InfoTooltip`

Domain primitives extracted in Phase 5:
- `MtmProtectionPanel(scope)` — replaces 3 divergent copies (ACCOUNT / STRATEGY / MANUAL),
  including a single `dirtyRef` implementation.
- `IndexSelector` — replaces 2 hardcoded index arrays.
- `useBookTrade()` — replaces 2 BOOK handlers.

`StatusBadge` owns the HALTED/STOPPED rule in ONE place: `invariant_breach: true`
→ red `● HALTED`; `engineRunning: false && !invariant_breach` → gray `■ STOPPED`.
Never show HALTED for an intentional user stop.

---

## 10. Design principles

1. Honesty over polish — never fake a value, a count, or a capability. PAPER is
   labelled PAPER. A control without backend ownership is visible but disabled,
   with a tooltip saying why.
2. Stale data must announce itself — freshness banners (>120s yellow, >300s red)
   are part of the contract, not decoration.
3. One visual language — new surfaces compose `components/ui/` primitives; no
   bespoke card/badge/table styling.
4. Lazy-mount everything below P1 — drill-downs do not poll while invisible.
5. No dead surface — unused components and endpoints are deleted, not archived.

---

## 11. Rollout status

| Phase | Scope | Status |
|---|---|---|
| 0 | Dead-code removal | **done** — `TradingPanel.tsx`, `app/settings.tsx`, `app/api/market/*` deleted; fake mobile counts removed |
| 1 | Kill double-mount (`useIsMobile` mount switch — mobile OR desktop, never both) | **done** — 226 → 179 desktop / 137 mobile req/min, measured |
| 2 | Scaffold: this doc, providers/, services/ | **done** — folded into the Phase 3 branch |
| 3 | Move polling into providers | **done** — 179/137 → 155/113 req/min; every endpoint at rate × 1 |
| 4 | Components become pure renderers | **done** — zero `fetch()` outside services/ (sole exception: the server-side proxy route); ai-analysis localhost fix |
| 5 | Dedupe + index correctness | **done** — `useMtmProtection` (3→1), `useBookTrade` (2→1), `IndexSelector`; snapshot follows `selectedIndex` (F4) |
| 6 | Information-hierarchy polish | **done** — TICK + MOE chips in command bar, E-STOP chip in Navbar, history→/trades link |

Success criteria: zero duplicate polling · zero duplicated API calls · zero
component-owned polling · zero duplicated MTM forms · zero duplicated BOOK logic ·
single owner for every runtime fact · single API service layer · responsive layout
without duplicate mounting · P0 visible without navigation · no business logic in
React components.
