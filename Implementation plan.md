# LIVE-11A — Risk UI Reachability & Operational Enablement AUDIT

**Scope**: Audit only. No code changes. No architecture reviews. No execution-path changes. Capability FALSE, kill switch ON, no broker orders.

---

## Phase 1 — Risk UI Reachability

### 1.1 Risk UI Implementation Trace

The **LIVE Risk Limits UI** (Daily MTM Limit, Daily Loss Limit, Max Open Orders, Max Lots Per Order) is implemented in **two locations**:

| # | Component | Route / Access | Backend Endpoint | Persistence |
|---|-----------|---------------|-----------------|-------------|
| 1 | [settings/page.tsx](file:///Users/yuvrajkalshetti/Downloads/tradingUi-main%202/trading-ui/app/settings/page.tsx#L43-L91) | `/settings` (Next.js page) | `GET /api/v1/live/risk-config` + `PUT /api/v1/live/risk-config` | `data/live_risk_config.json` |
| 2 | [AccountSummary.tsx](file:///Users/yuvrajkalshetti/Downloads/tradingUi-main%202/trading-ui/components/AccountSummary.tsx#L299-L605) | Dashboard → Account Summary | `GET/PUT/DELETE /api/v1/strategy/trades/{id}/risk-controls` | Per-trade SL/TGT (different scope) |

### 1.2 Navigation Entry Points

| Surface | Links to Risk UI? | Detail |
|---------|-------------------|--------|
| **Navbar** gear icon | ❌ NO | Opens `TradingSettingsModal` → has Broker API / Routing / Chart / Trading Rules / Automation / Notifications tabs. **No "Risk Limits" tab.** |
| **Sidebar → Settings** | ❌ NO | Same `TradingSettingsModal` opened via `onSettingsClick` callback in [MainLayout.tsx:L60](file:///Users/yuvrajkalshetti/Downloads/tradingUi-main%202/trading-ui/components/layout/MainLayout.tsx#L60) |
| **Sidebar → Trade Settings** | ❌ NO | Opens `StrategySettingsModal` (short/long/logic/visuals) |
| **Sidebar navigation items** | ❌ NO | Menu items: Dashboard, Trade Settings, My Trades, Settings, Backtest Lab, AI Analysis, AI Assistant — **no `/settings` link** |
| **Direct URL `/settings`** | ✅ YES | Next.js [app/settings/page.tsx](file:///Users/yuvrajkalshetti/Downloads/tradingUi-main%202/trading-ui/app/settings/page.tsx) renders a full "Trading Strategy Settings" page with Risk Limits |

> [!WARNING]
> **FINDING 1 — Risk UI is HIDDEN.** The `/settings` page exists and functions (loads/saves via `GET/PUT /api/v1/live/risk-config`), but there is **zero navigation** to it from any nav item, sidebar link, modal, or button. An operator must manually type `localhost:3000/settings` in the browser URL bar to reach it.

### 1.3 Backend Risk Config Authority Chain

```mermaid
flowchart LR
    A["Settings /settings page\n(Risk Limits form)"] -->|"PUT /api/v1/live/risk-config"| B["live_risk_routes.py\n(mutation)"]
    B -->|"save_risk_config_store()"| C["live_risk_config.json\n(persisted store)"]
    D["live_readiness_routes.py\n(GET /risk-config)"] -->|"get_risk_config()"| C
    E["live_readiness.py\n(evaluate_live_readiness)"] -->|"get_risk_config()"| C
    F["live_risk_enforcement.py\n(evaluate_runtime_risk)"] -->|"_risk_limits()"| C
    G["live_execution_service.py\n(submit boundary)"] -->|"evaluate_runtime_risk()"| F
```

- **Route (PUT)**: [live_risk_routes.py](file:///Users/yuvrajkalshetti/Downloads/tradingUi-main%202/pythonbackend/app/routes/live_risk_routes.py) — mounted at `/api/v1/live/risk-config`
- **Route (GET)**: [live_readiness_routes.py:L85](file:///Users/yuvrajkalshetti/Downloads/tradingUi-main%202/pythonbackend/app/routes/live_readiness_routes.py#L85) — `/api/v1/live/risk-config`
- **Store**: [live_risk_config.py](file:///Users/yuvrajkalshetti/Downloads/tradingUi-main%202/pythonbackend/app/services/live_risk_config.py) — single authority, atomic JSON persistence
- **Enforcement**: [live_risk_enforcement.py](file:///Users/yuvrajkalshetti/Downloads/tradingUi-main%202/pythonbackend/app/services/live_risk_enforcement.py) — `evaluate_runtime_risk()` wired into the submit boundary
- **Readiness**: [live_readiness.py](file:///Users/yuvrajkalshetti/Downloads/tradingUi-main%202/pythonbackend/app/services/live_readiness.py) — auto-sources from `get_risk_config()`

✅ Backend chain is complete: UI → API → validate → persist → readiness reads → enforcement reads. Single authority, no duplication.

### 1.4 Duplicate Risk Controls

| Control | Location | Status |
|---------|----------|--------|
| `TradingSettingsModal` → Trading Rules tab | [TradingSettingsModal.tsx:L326-L437](file:///Users/yuvrajkalshetti/Downloads/tradingUi-main%202/trading-ui/components/TradingSettingsModal.tsx#L326-L437) | **LOCAL-ONLY** — saves to `localStorage` only; `maxRiskPerTrade`, `stopLossPercent`, `takeProfitPercent` are NOT wired to the backend `live_risk_config` store. These are **not the LIVE risk limits**. |
| `AccountSummary` per-trade SL/TGT | [AccountSummary.tsx:L299-L605](file:///Users/yuvrajkalshetti/Downloads/tradingUi-main%202/trading-ui/components/AccountSummary.tsx#L299-L605) | **Different scope** — per-trade risk controls (`/api/v1/strategy/trades/{id}/risk-controls`), not the global LIVE risk config. Not a duplicate. |

> [!NOTE]
> The `TradingSettingsModal` → "Trading Rules" tab has `maxRiskPerTrade` / `stopLossPercent` / `takeProfitPercent` fields that persist to `localStorage` only and are **never** sent to the backend LIVE risk config. These are cosmetic/local and **do not enforce anything at runtime**. They are not duplicates of the LIVE risk limits — they are dead controls.

---

## Phase 2 — Instrument Master Provisioning

### 2.1 Provisioning Flow Trace

```mermaid
flowchart TD
    A["scripts/refresh_zerodha_instruments.py\n--refresh (default)"] -->|"credentials"| B["load_zerodha_instrument_refresh_credentials()"]
    B -->|"ENV or BROKER_REGISTRY"| C["refresh_instruments()"]
    C -->|"GET api.kite.trade/instruments"| D["validate_instruments_csv()"]
    D -->|"atomic write"| E["data/zerodha/instruments.csv"]
    F["zerodha_resolver.py\nresolver_readiness()"] -->|"load_instruments() + probe"| E
    G["live_readiness.py"] -->|"resolver_readiness()"| F
    H["broker_registry.py\nreadiness_for_role()"] -->|"resolver_readiness()"| F
```

- **Refresh CLI**: [refresh_zerodha_instruments.py](file:///Users/yuvrajkalshetti/Downloads/tradingUi-main%202/pythonbackend/scripts/refresh_zerodha_instruments.py)
  - `--refresh` (default): download → validate → atomic write
  - `--status`: read-only `resolver_readiness()` check
- **Resolver**: [zerodha_resolver.py](file:///Users/yuvrajkalshetti/Downloads/tradingUi-main%202/pythonbackend/app/adapters/zerodha_resolver.py)
  - `load_instruments()` — parse + cache by mtime
  - `resolve_zerodha_instrument()` — CanonicalInstrument → BrokerInstrumentRef
  - `resolver_readiness()` — master freshness + live NIFTY CE probe + BANKNIFTY probe
- **Master file**: `pythonbackend/data/zerodha/instruments.csv`
- **Stale threshold**: 25 hours (`STALE_THRESHOLD_HOURS`)
- **Expected lot sizes**: NIFTY=65, BANKNIFTY=30

### 2.2 Resolver Readiness Verdicts

`resolver_readiness()` returns:
- **READY**: master present, parsed OK, NIFTY CE probe resolves → tradingsymbol
- **BLOCKED**: master missing, parse error, or probe failure
- **UNKNOWN**: master present but no NIFTY options found

Readiness feeds into:
1. `evaluate_live_readiness()` → `instrumentMasterReady` (fail-closed)
2. `broker_registry.readiness_for_role("strategyExecution")` → `zerodhaInstrumentResolver`

> [!IMPORTANT]
> **FINDING 2 — Provisioning requires Zerodha credentials.** The refresh script needs `ZERODHA_API_KEY` + `ZERODHA_ACCESS_TOKEN` (from env or broker registry). Without a valid Zerodha session, the instrument master cannot be refreshed. This is a circular dependency: instrument master requires credentials → credentials require Zerodha login → login requires the broker account to be configured in the registry.

---

## Phase 3 — Zerodha Session Validation

### 3.1 Session Validation Trace

```mermaid
flowchart TD
    A["BrokerRoutingSettings.tsx\nValidate button"] -->|"POST /api/v1/broker/accounts/{id}/validate"| B["broker_account_routes.py"]
    B -->|"validate_account()"| C["broker_registry.py"]
    C -->|"validate_zerodha_profile()"| D["zerodha_auth.py\n(read-only profile call)"]
    D -->|"persist result"| E["data/broker_registry.json\n(tokenStatus, lastValidatedAt, profile)"]
    F["get_strategy_execution_session_status()"] -->|"read persisted"| E
    G["live_readiness.py"] -->|"session status"| F
    H["GET /api/v1/live/session-status"] -->|"read-only"| F
    I["scripts/zerodha_session.py\n--validate"] -->|"validate_account()"| C
```

- **UI**: [BrokerRoutingSettings.tsx](file:///Users/yuvrajkalshetti/Downloads/tradingUi-main%202/trading-ui/components/BrokerRoutingSettings.tsx) — Validate button per account, Login flow via Kite OAuth
- **Backend validation**: [broker_registry.py:validate_account()](file:///Users/yuvrajkalshetti/Downloads/tradingUi-main%202/pythonbackend/app/services/broker_registry.py#L292-L362) — read-only profile call, circuit breaker, persists result
- **Session status**: [get_strategy_execution_session_status()](file:///Users/yuvrajkalshetti/Downloads/tradingUi-main%202/pythonbackend/app/services/broker_registry.py#L463-L518) — read-only, IST-day freshness check
- **CLI**: [zerodha_session.py](file:///Users/yuvrajkalshetti/Downloads/tradingUi-main%202/pythonbackend/scripts/zerodha_session.py) — `--status` (no network), `--validate` (real call)

### 3.2 Connected Definition

`connected = has_creds AND tokenStatus == "VALID" AND validationFresh` where:
- `has_creds`: apiKey + accessToken both present
- `tokenStatus`: output of last `validate_zerodha_profile()` call
- `validationFresh`: `lastValidatedAt` is from the **current IST date** (tokens expire daily ~6am IST)

### 3.3 Navigation to Session Validation

| Surface | Access | Path |
|---------|--------|------|
| Navbar gear → Trading Settings → **Broker Routing** tab | ✅ Reachable | Settings → Broker Routing → account card → Validate / Login buttons |
| Sidebar → Settings → same modal | ✅ Reachable | Same path |
| CLI | ✅ Available | `python3 scripts/zerodha_session.py --validate` |

✅ Session validation is reachable from the operator-facing Trading Settings UI.

---

## Phase 4 — Static IP Verification

### 4.1 Egress IP Trace

```mermaid
flowchart TD
    A["GET /api/v1/live/readiness"] -->|"egress_ip_proof()"| B["m2_preflight.py"]
    B -->|"https://api.ipify.org"| C["Actual outbound IP"]
    B -->|"env or default"| D["Expected IP / Allowlist"]
    B --> E["match = egressIp ∈ allowlist"]
    E --> F["static_ipv4_ok → evaluate_live_readiness()"]
    G["scripts/verify_egress_ip.py"] -->|"validate_egress_config()\n+ egress_ip_proof()"| B
```

- **Runtime**: [live_readiness_routes.py:L55-L64](file:///Users/yuvrajkalshetti/Downloads/tradingUi-main%202/pythonbackend/app/routes/live_readiness_routes.py#L55-L64) — calls `egress_ip_proof()` on every `/live/readiness` poll
- **Implementation**: [m2_preflight.py:egress_ip_proof()](file:///Users/yuvrajkalshetti/Downloads/tradingUi-main%202/pythonbackend/app/services/m2_preflight.py#L77-L103) — real ipify.org fetch, fail-closed
- **Allowlist config**: `LIVE_EXPECTED_EGRESS_IP` (single) or `LIVE_EXPECTED_EGRESS_ALLOWLIST` (comma-separated) env vars; default `72.60.202.180`
- **Config validation**: [validate_egress_config()](file:///Users/yuvrajkalshetti/Downloads/tradingUi-main%202/pythonbackend/app/services/m2_preflight.py#L43-L54) — all entries must be valid IPv4
- **CLI**: [verify_egress_ip.py](file:///Users/yuvrajkalshetti/Downloads/tradingUi-main%202/pythonbackend/scripts/verify_egress_ip.py) — config validation + real egress check

### 4.2 IP Result in Readiness

The `egressIp` evidence is attached to the `/live/readiness` response ([line 72](file:///Users/yuvrajkalshetti/Downloads/tradingUi-main%202/pythonbackend/app/routes/live_readiness_routes.py#L72)):
```json
"evidence": {
  "egressIp": { "egressIp": "72.60.202.180", "expectedIp": "72.60.202.180", "allowlist": ["72.60.202.180"], "match": true }
}
```

✅ Static IP verification is fully implemented with runtime + CLI tooling.

---

## Phase 5 — Operational Proof Chains

### 5.1 Risk UI → Persisted Store → Readiness → Runtime Enforcement

| Step | Component | Status | Evidence |
|------|-----------|--------|----------|
| UI form | `/settings` page | ✅ **Implemented** but ❌ **NOT REACHABLE** from navigation | [settings/page.tsx:L43-L91](file:///Users/yuvrajkalshetti/Downloads/tradingUi-main%202/trading-ui/app/settings/page.tsx#L43-L91) |
| API (PUT) | `/api/v1/live/risk-config` | ✅ Mounted, validation + atomic persist | [live_risk_routes.py](file:///Users/yuvrajkalshetti/Downloads/tradingUi-main%202/pythonbackend/app/routes/live_risk_routes.py) |
| Persisted store | `data/live_risk_config.json` | ✅ Single authority with audit timestamp | [live_risk_config.py](file:///Users/yuvrajkalshetti/Downloads/tradingUi-main%202/pythonbackend/app/services/live_risk_config.py) |
| Readiness | `riskLimitsConfigured` + 4 per-field bools | ✅ Auto-sourced from store | [live_readiness.py:L129-L147](file:///Users/yuvrajkalshetti/Downloads/tradingUi-main%202/pythonbackend/app/services/live_readiness.py#L129-L147) |
| Runtime enforcement | `evaluate_runtime_risk()` | ✅ Wired into submit boundary | [live_risk_enforcement.py](file:///Users/yuvrajkalshetti/Downloads/tradingUi-main%202/pythonbackend/app/services/live_risk_enforcement.py) |
| Enforcement proof | `"evaluate_runtime_risk" in live_execution_service.py` | ✅ Source-verified at readiness time | [live_readiness.py:L108-L116](file:///Users/yuvrajkalshetti/Downloads/tradingUi-main%202/pythonbackend/app/services/live_readiness.py#L108-L116) |

### 5.2 Instrument Master → Resolver → Readiness

| Step | Component | Status | Evidence |
|------|-----------|--------|----------|
| Provisioning script | `scripts/refresh_zerodha_instruments.py` | ✅ Implemented | Downloads, validates, atomic writes |
| Master file | `data/zerodha/instruments.csv` | ⚠️ Requires Zerodha creds to refresh | Circular with session |
| Resolver | `resolve_zerodha_instrument()` | ✅ Local-only, cached | [zerodha_resolver.py:L241-L296](file:///Users/yuvrajkalshetti/Downloads/tradingUi-main%202/pythonbackend/app/adapters/zerodha_resolver.py#L241-L296) |
| Readiness | `resolver_readiness()` | ✅ Freshness + probe | [zerodha_resolver.py:L299-L394](file:///Users/yuvrajkalshetti/Downloads/tradingUi-main%202/pythonbackend/app/adapters/zerodha_resolver.py#L299-L394) |
| LIVE readiness integration | `instrumentMasterReady` | ✅ Auto-sourced, fail-closed | [live_readiness.py:L167-L180](file:///Users/yuvrajkalshetti/Downloads/tradingUi-main%202/pythonbackend/app/services/live_readiness.py#L167-L180) |

### 5.3 Broker Session → Registry → Readiness

| Step | Component | Status | Evidence |
|------|-----------|--------|----------|
| UI validation | Broker Routing → Validate button | ✅ Reachable | [BrokerRoutingSettings.tsx](file:///Users/yuvrajkalshetti/Downloads/tradingUi-main%202/trading-ui/components/BrokerRoutingSettings.tsx) |
| Backend validation | `validate_account()` → `validate_zerodha_profile()` | ✅ Read-only, circuit breaker | [broker_registry.py:L292-L362](file:///Users/yuvrajkalshetti/Downloads/tradingUi-main%202/pythonbackend/app/services/broker_registry.py#L292-L362) |
| Session status | `get_strategy_execution_session_status()` | ✅ No network, IST-day freshness | [broker_registry.py:L463-L518](file:///Users/yuvrajkalshetti/Downloads/tradingUi-main%202/pythonbackend/app/services/broker_registry.py#L463-L518) |
| LIVE readiness integration | `tokenValid` + `brokerSessionReady` + `brokerValidationRecent` | ✅ Auto-sourced | [live_readiness.py:L151-L163](file:///Users/yuvrajkalshetti/Downloads/tradingUi-main%202/pythonbackend/app/services/live_readiness.py#L151-L163) |

### 5.4 Static IP → Verification → Readiness

| Step | Component | Status | Evidence |
|------|-----------|--------|----------|
| Config | `LIVE_EXPECTED_EGRESS_IP` / `_ALLOWLIST` env vars | ✅ Env-configurable with default | [m2_preflight.py:L24-L31](file:///Users/yuvrajkalshetti/Downloads/tradingUi-main%202/pythonbackend/app/services/m2_preflight.py#L24-L31) |
| Verification | `egress_ip_proof()` via ipify.org | ✅ Real egress fetch | [m2_preflight.py:L77-L103](file:///Users/yuvrajkalshetti/Downloads/tradingUi-main%202/pythonbackend/app/services/m2_preflight.py#L77-L103) |
| LIVE readiness integration | `static_ipv4_ok` | ✅ Injected by route, fail-closed | [live_readiness_routes.py:L55-L69](file:///Users/yuvrajkalshetti/Downloads/tradingUi-main%202/pythonbackend/app/routes/live_readiness_routes.py#L55-L69) |

---

## Consolidated Findings

| # | Finding | Severity | Phase |
|---|---------|----------|-------|
| F1 | **Risk UI on `/settings` is NOT REACHABLE** from any navigation element (navbar, sidebar, modals). Operator must manually type the URL. | 🔴 HIGH | P1 |
| F2 | **`TradingSettingsModal` → Trading Rules tab** has dead risk controls (`maxRiskPerTrade`, `stopLossPercent`, `takeProfitPercent`) that save to `localStorage` only and are never enforced. These may confuse operators into thinking they've set risk limits when they haven't. | 🟡 MEDIUM | P1 |
| F3 | **No in-app link** to `/settings` exists anywhere in the sidebar, navbar, or any modal. The page is orphaned. | 🔴 HIGH | P1 |
| F4 | **Instrument master refresh** requires a valid Zerodha session (api_key + access_token). If the Zerodha session has not been established via Broker Routing, the refresh will fail with `ZERODHA_CREDENTIALS_UNAVAILABLE`. This creates a bootstrap dependency: session → instruments → readiness. | 🟡 MEDIUM | P2 |
| F5 | **Zerodha session validation** is properly reachable from the operator-facing Trading Settings → Broker Routing tab. No gap. | ✅ PASS | P3 |
| F6 | **Static IP verification** is fully implemented and exercised on every `/live/readiness` poll. CLI tooling also available. No gap. | ✅ PASS | P4 |

---

## Proposed Remediations (for approval before implementation)

### R1 — Expose Risk Limits in the operator-facing Trading Settings UI

> [!IMPORTANT]
> The `/settings` page Risk Limits section must be reachable from the TradingSettingsModal. Two options:

**Option A (Recommended)**: Add a "⚠️ Risk Limits" tab to `TradingSettingsModal` that embeds the same 4-field form + Save button, calling the same `PUT /api/v1/live/risk-config` endpoint. Remove the dead `localStorage`-only risk controls from the "Trading Rules" tab (or label them clearly as "local display preferences, not enforced").

**Option B**: Add a sidebar nav link to `/settings` (the existing page). This is simpler but the `/settings` page also has many non-risk controls (strike selection, strategy tag, logic, short/long strategy, visuals) that overlap with `StrategySettingsModal`.

### R2 — Remove or label dead risk controls

The `TradingSettingsModal` → Trading Rules tab fields (`maxRiskPerTrade`, `stopLossPercent`, `takeProfitPercent`, `maxPositions`, `riskLevel`) are `localStorage`-only and not enforced by the backend. Either remove them or add a clear "(local display only — not enforced)" label.

### R3 — Document the instrument master bootstrap sequence

The operational runbook should document:
1. Configure Zerodha account in Broker Routing
2. Login via Kite OAuth → token is stored
3. Run `scripts/refresh_zerodha_instruments.py` (uses the stored token)
4. Verify `scripts/refresh_zerodha_instruments.py --status` shows READY

---

## Verification Plan

### Automated Tests
```bash
cd pythonbackend && python -m pytest tests/test_m2_proof_and_risk_wiring.py -v
cd pythonbackend && python -m pytest tests/test_live8c_operational_readiness.py -v
cd pythonbackend && python -m pytest tests/test_live10a_operational_completion.py -v
cd pythonbackend && python -m pytest tests/test_zerodha_resolver.py -v
```

### Manual Verification
After implementing R1:
1. Open the app → click Settings gear in navbar → verify "Risk Limits" tab is visible
2. Enter values → Save → verify toast/status confirmation
3. Verify `GET /api/v1/live/risk-config` returns the saved values
4. Verify `/api/v1/live/readiness` shows `riskLimitsConfigured: true` in evidence
