# Independent Review — frontend-ia-redesign-plan.md

Reviewer: independent validation pass, 2026-07-23. Reverse-traced against current `main`.
Scope: validate the plan, not re-plan A–F. No code changes made.

**Verdict: APPROVE WITH CHANGES** — see §7 for the exact changes required before implementation.

---

## 1. What the plan got right (verified against code)

Every claim below was reverse-traced to the current source. All 19 element locations in the plan's Part 1 matrix are accurate.

| Plan claim | Verified evidence |
|---|---|
| Dashboard LIVE selector has NO confirmation modal | `StartupOrchestrator.tsx:463-473` → `selectMode()` (:265-287) POSTs `/api/v1/live/execution-mode` directly |
| Broker Routing selector has confirm modal + sync steps | `BrokerReadinessSection.tsx:266-294` (modal), `BrokerRoutingSettings.tsx:245-276` (`orchestrateMode`) |
| Chart API tab 100% dead | `testChartConnection` = hardcoded `alert('...Connected ✅')` (`TradingSettingsModal.tsx:135-138`); `chartInterval`/`chartSymbol` go to localStorage `tradingSettings`, whose ONLY reader is `MainLayout.tsx:54` — `removeItem` on logout |
| Notifications tab 100% dead | Backend `/auth/credentials` handler (`auth_routes.py:234-256`) consumes ONLY `brokerName`/`brokerApiKey`/`brokerSecret`; every other posted field is silently discarded |
| Trading Rules risk fields dead, honesty banner present | Banner at `TradingSettingsModal.tsx:404-410`; same backend evidence as above |
| Trading Rules "Trading Mode" locked toggle display-only | `TradingSettingsModal.tsx:438-452`, correctly labeled |
| Risk Limits tab clean, fully wired | `RiskLimitsSettings.tsx` → GET/PUT `/api/v1/live/risk-config`, configured/enforced meta shown |
| Broker Routing tab fully wired | All endpoints confirmed in `services/broker.ts:54-65` + backend routes exist |
| Footer "saved locally and encrypted" is false | It POSTs to `/auth/credentials` (writes `.env`) + plaintext localStorage |
| Navbar pill / engine badge / E-STOP / connection sources | `Navbar.tsx:53-73,109-137`, `page.tsx:306-338` — all match |
| Keep mode selector + Emergency Stop + Execution Status on dashboard | Agreed — §1.2 safety challenge is correct |

## 2. Where the plan is wrong or incomplete (labeled gaps)

**G1 — "Validation tab: No change needed" is factually wrong. This is the plan's biggest miss.**
The Validation tab is not just `ValidationDashboard` (telemetry). `page.tsx:667-673` also mounts `SystemHealthPanel` (934 lines) — never mentioned once in the plan. It renders:

- **"Broker Readiness" section** (`SystemHealthPanel.tsx:666-727`): `BrokerAuthCapabilities` + five evidence chips (Broker Connected / Token Valid / Instrument Master Fresh / Static IP / Order Placement Ready) — **the same `/api/v1/live/readiness` evidence keys** as `buildChecklist()` rows in `BrokerReadinessSection.tsx:27-50`, plus a full `/api/v1/broker/readiness` KV dump.
- **"LIVE Readiness" section** (`SystemHealthPanel.tsx:733-862`): full verdict (LIVE READY/BLOCKED), blockers, kill switch, capability, arm — a third rendering of the same payload the Deployment Checklist renders.
- **"Execution" status card** (`:333-350`): execution-mode + gate — duplicates dashboard Execution Status.
- **`SystemDiagnostics`** (`/api/v1/system/diagnostics`, LIVE-18): a fourth, backend-aggregated representation.

Total surfaces currently rendering LIVE-readiness facts: **5** (dashboard prep checklist, Broker Routing deployment checklist, its confirm modal, Validation "Broker Readiness" chips, Validation "LIVE Readiness" section — plus the SystemDiagnostics Readiness row). The plan's Part 3 claim "Distinct from Broker Routing readiness" is false; the user's instinct that broker readiness is duplicated across Broker Routing and Validation is confirmed by code.

**G2 — Hidden control the plan would have orphaned.**
The Validation "LIVE Readiness" section owns **Reconcile & Recover** (`POST /api/v1/live/reconciliation/resolve?recover=true`) and per-order **Adopt** (`SystemHealthPanel.tsx:774-848`). This is the ONLY UI surface for reconciliation recovery — an operational safety action, not display. Any consolidation touching that section must preserve it. The plan never mentions it.

**G3 — "MERGE — both call same POST" understates the delta between the two mode selectors.**
Both hit `POST /api/v1/live/execution-mode`, but:

| | Dashboard (`selectMode`) | Broker Routing (`orchestrateMode`) |
|---|---|---|
| `updatedBy` | hardcoded `'OPERATOR'` (`StartupOrchestrator.tsx:270`) | real `sysInfo.operatorIdentity` (`BrokerRoutingSettings.tsx:246-251`) |
| Operator-identity gate | none | blocks mode change if unset; LIVE button disabled (`BrokerReadinessSection.tsx:109`) |
| `reason` field | not sent | sent |
| Confirmation modal | none | yes |
| `status:'rejected'` handling (LIVE→PAPER blocked with open exposure) | handled (`:274-277`) | **not handled** (only checks `res.ok`) |

The dashboard path bypasses the operator-identity requirement and pollutes the audit trail (`selectedBy='OPERATOR'`). The merge is therefore not "add a modal" — it must also adopt identity-gating (new `/api/v1/system/info` dependency for the dashboard) AND the merged handler must keep the dashboard's `rejected`-shape handling, which the Broker Routing handler currently lacks.

**G4 — E-STOP asymmetry between the two selectors.**
Dashboard disables both mode buttons while emergency stop is engaged (`StartupOrchestrator.tsx:453,464`). The Broker Routing selector does not check `emergencyStop` at all. Backend gates presumably protect, but the merged control must behave consistently.

**G5 — Broker API tab deletion has a real (small) functionality loss the plan under-states.**
`/auth/credentials` → `update_env_file()` writes `FYERS_CLIENT_ID`/`FYERS_SECRET_KEY` or `ZERODHA_API_KEY`/`ZERODHA_API_SECRET` into `.env` (`auth_routes.py:240-253`). Deleting the tab removes the only UI writer of the **Fyers app credentials** in `.env` (Broker Routing accounts CRUD stores per-account keys in the account store — a different path). Acceptable: these are set-once values and `.env` is already the documented authority (CLAUDE.md), but state it explicitly. Also: plan Q1's idea of deprecating the endpoint (HTTP 410) is a backend Class-B change — **out of scope for a frontend IA phase; leave the backend untouched.**

**G6 — Phase 1 misses a required task: the modal's default tab is `'broker'`** (`TradingSettingsModal.tsx:15`). Deleting the tab without changing the default renders an empty panel on every open. Default must become `'routing'`.

**G7 — Automation claim is stale.** The scheduler IS started at backend boot (`main.py:155-156` → `auto_schedule.start_scheduler()`, `_running=True`, exposed as `schedulerWired`). The plan's "scheduler isn't active (Phase C)" and Phase 3's premise are likely outdated — verify `/api/v1/automation/status` at runtime before treating Automation as partially wired.

**G8 — Mobile is never mentioned.** `ExecutionModePanel` is shared by compact and full renders; the full card mounts on mobile (`page.tsx:585`). Phase 2 changes hit mobile equally — fine, but the test plan must include it. `MobileTradingDashboard` itself reads only `selectedMode` — no other impact.

## 3. Broker Readiness — single-owner ruling

Mental model to apply everywhere: **Control / Gate / Evidence.**
Each backend truth gets exactly ONE Control surface; the Gate (readiness verdict + checklist + remediation) renders where the Control lives; raw Evidence lives on the observability surface. Duplicates of the Gate are what create "two surfaces disagreeing" risk — precisely what LIVE-18's aggregated diagnostics endpoint was built to kill.

**Ruling: Settings → Broker Routing (`BrokerReadinessSection`) is the single primary owner** of the LIVE readiness verdict, Deployment Checklist, remediation hints, LIVE Authorization / Server Arm records, and the PAPER→LIVE confirm modal. Reason: readiness gates the mode control, and the mode control lives there. Gate and Control must be co-located.

Consequences per surface:

| Surface | Keeps | Loses | Gets |
|---|---|---|---|
| **Broker Routing** | Everything it has + absorbs dashboard prep diagnostics (plan Phase 2, agreed) | — | Preparation steps list |
| **Dashboard** | Mode selector, Execution Status badge, warnings, Emergency Stop | 11-row prep checklist | 1-line blocker count + link (plan Phase 2, agreed) |
| **Validation tab** | `ValidationDashboard` (telemetry), `SystemDiagnostics` (aggregated evidence — the anti-disagreement design), `BrokerAuthCapabilities` (per-capability HTTP codes exist nowhere else), **Reconcile & Recover + Adopt** (see D1), market-data / anchor / MOE / subscriptions sections | The duplicated "LIVE Readiness" verdict + blockers rendering, and the 5 duplicated readiness chips in "Broker Readiness" | 1-line pointer: "LIVE readiness verdict & checklist → Settings → Broker Routing" |

Resulting representations of the LIVE verdict: **1 owner + 1 dashboard summary + 1 pointer + the SystemDiagnostics evidence row** — down from 5 parallel derivations. The `/api/v1/broker/readiness` KV dump (token expiry, symbol master path, permissions) stays on Validation: that is evidence, not gate.

## 4. Safety-critical ownership check (post-change)

| Concept | Control (one place) | Gate | Evidence | Clean? |
|---|---|---|---|---|
| LIVE/PAPER routing | Merged selector (dashboard + Broker Routing → one orchestration path, identity-gated, confirmed) | Broker Routing checklist | SystemDiagnostics `Execution` row | ✅ after Phase 2b |
| Emergency Stop | Dashboard button only | — | Navbar ⛔ badge, exec cards | ✅ already |
| LIVE readiness | — (read-only) | Broker Routing (owner) | Validation | ✅ after Phase 3 |
| Reconciliation | Reconcile & Recover (Validation — see D1) | Checklist row in Broker Routing | SystemDiagnostics + recover result | ✅ with cross-link |
| Broker routing config | Broker Routing tab | Routing readiness chip | readiness chips | ✅ already |
| Risk limits | Risk Limits tab | Checklist "Risk Configuration" row | readiness evidence | ✅ already |

No concept ends up with two mutating surfaces. The only cross-surface flow is checklist row "Reconciliation ❌" (Broker Routing) → action (Validation); fix with a link in the remediation hint.

## 5. Revised phases with blast radius

Plan ordering is mostly sound; the required change is **splitting Phase 2** (it bundles a display-only move with a safety-critical behavior change) and **adding the missing Validation phase**.

### Phase 1 — Remove dead tabs (as planned, + G6)
- **Files**: `TradingSettingsModal.tsx` only.
- **Tasks**: delete `broker`/`chart`/`trading`/`notifications` tab renders + tab list entries + footer global Save + footer "encrypted" text + now-unused `settings` fields/`handleSave`/`testChartConnection`; **change default `activeTab` to `'routing'`** (G6).
- **Behavioral impact**: loses UI writer of Fyers app `.env` credentials (G5 — accepted, document it). Fyers login lives in StartupOrchestrator; Zerodha login lives in Broker Accounts. No backend change.
- **Regression risk**: None–Low. **Validation**: `npx tsc --noEmit`, `npm run lint`, open modal → lands on Broker Routing; save on each remaining tab; Fyers login via StartupOrchestrator; Zerodha login via Broker Accounts.

### Phase 2a — Move prep diagnostics off dashboard (display-only)
- **Files**: `StartupOrchestrator.tsx` (remove prep-list render; KEEP `execBlockers()` — it feeds the Blocked status box, not just the checklist), `BrokerReadinessSection.tsx` (+ parent wiring).
- **Missing dependency the plan didn't state**: `BrokerRoutingSettings` does not fetch `/api/v1/live/execution-mode` (its `loadAll` covers routing/accounts/readiness/capability/live/sysinfo/arm — `preparation[]` is not there). Use the existing app-wide `useExecutionMode()` from StrategyProvider (subscriber-gated) — do NOT add a new poller (UI_ARCHITECTURE §3).
- **Regression risk**: Low–Medium. **Validation**: blocker count matches prep list; mobile full card renders correctly; Broker Routing shows prep steps live while modal open.

### Phase 2b — Harmonize the mode selectors (separate PR — behavior change)
- **Files**: `StartupOrchestrator.tsx`, `BrokerReadinessSection.tsx`, `BrokerRoutingSettings.tsx`, likely extract a shared confirm-modal + a shared `useModeOrchestration` (needs `/api/v1/system/info` for operator identity on the dashboard).
- **Must-haves the plan missed** (G3/G4): identity-gating on the dashboard (`updatedBy` = real identity, LIVE disabled without it), keep `status:'rejected'` handling in the merged handler, make E-STOP behavior symmetric (disable mode change while engaged, both surfaces).
- **Regression risk**: Medium — this touches the LIVE routing control.
- **Validation matrix**: PAPER→LIVE with/without operatorIdentity; LIVE→PAPER with open LIVE exposure (rejected path surfaces reason); mode change attempt during E-STOP (both surfaces); LIVE→PAPER stays one-click/no-modal; mobile full card; audit fields (`selectedBy`) show real identity.

### Phase 3 (NEW) — Validation tab consolidation (the phase the plan lacks)
- **Files**: `SystemHealthPanel.tsx` (heavy edit), no provider changes.
- **Tasks**: remove the "LIVE Readiness" verdict/blockers duplication and the 5 duplicated readiness chips; keep `/api/v1/broker/readiness` KV evidence, `BrokerAuthCapabilities`, `SystemDiagnostics`, and Reconcile & Recover + Adopt (G2 — position per D1); add pointer line to Broker Routing; add link from the Broker Routing checklist's Reconciliation remediation hint to the Validation action.
- **Regression risk**: Low–Medium (read-only removals + one preserved control). **Validation**: Reconcile & Recover + Adopt still work end-to-end; dashboard chips' "full detail lives in Validation tab" tooltips (`page.tsx:411,422`) still true for tick/MOE; QtpPanel `onOpenValidation` unaffected.

### Phase 4 / 5 — plan's Phases 3/4 (conditional on backend)
Re-verify G7 first: the scheduler already runs at boot; the Automation tab may be closer to fully wired than the plan assumes.

All phases are frontend Class A/B. No frozen files, no parity-sensitive files, no replay cert needed. Standard gates: `npx tsc --noEmit` + `npm run lint` + manual smoke per matrix above.

## 6. Answers to the plan's open questions

- **Q1**: Do NOT deprecate `/auth/credentials` (backend change, out of scope; it still legitimately writes `.env` app credentials). Just remove the UI. Revisit deprecation as a separate backend task if ever.
- **Q2**: Yes — remove the footer Save AND the "saved locally and encrypted" text. Both are dishonest as-is.
- **Q3**: Yes — add the confirmation modal to the dashboard selector. Losing one-click PAPER→LIVE is the point, not a cost: a one-click, unconfirmed, identity-less entry into LIVE routing contradicts every gate this platform builds (§13.5 discipline). Keep LIVE→PAPER and E-STOP one-click.

## 7. Verdict and required changes

**APPROVE WITH CHANGES.** The plan's Part 1/Part 2 audit work is accurate and well-evidenced (every spot-checked file:line was correct), and Phases 1–2 point in the right direction. But it audited only half the problem surface: it never opened `SystemHealthPanel.tsx`, so it missed the largest duplication in the app, an orphanable safety control, and three concrete defects in its own merge/deletion specs.

Required before implementation:
1. Add Phase 3 (Validation consolidation) with the Broker Routing single-owner ruling (§3) — this was the user's central question and the plan answered it incorrectly ("no change needed").
2. Rewrite the Phase 2 selector-merge spec per G3/G4 (identity gating, `rejected` handling, E-STOP symmetry) and split Phase 2 into 2a/2b.
3. Add the Phase 1 default-tab fix (G6) and the G5 functionality-loss note.
4. Correct stale claims: Validation "distinct/no change" (G1), Automation "scheduler not active" (G7).
5. Drop the Q1 backend-deprecation idea from this workstream's scope.

**Decisions needing operator approval:**
- **D1 — Where does Reconcile & Recover live?** Recommend: stays on the Validation tab (it is an evidence-driven recovery action; burying it inside a settings modal hurts incident response), with a cross-link from the Broker Routing checklist. Alternative: move it next to the Deployment Checklist.
- **D2 — Dashboard PAPER→LIVE confirmation modal**: recommend YES (accept losing one-click LIVE). Explicit approval required because it changes a live-session control.
- **D3 — Broker API tab**: recommend full deletion (Fyers app credentials become `.env`-managed only, which is already the documented authority). Alternative: keep a minimal "App Credentials (.env)" utility inside Broker Routing.
