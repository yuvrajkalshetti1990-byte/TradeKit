# Frontend IA Redesign — Final Implementation Plan

Status: **FINAL — awaiting operator approval. No code changes until approved.**
Supersedes: the audit-only version of this document (git history) — its Part 1/2 inventory was independently validated as accurate (see `frontend-ia-redesign-plan-review.md`) and is condensed into §2 here.
Scope: frontend only. **No backend changes anywhere in this plan.** `/auth/credentials` is explicitly untouched.

---

## 1. Ownership model (approved)

| Surface | Role | Owns | Does NOT own |
|---|---|---|---|
| **Dashboard** | **Operate** | The ONLY mutable PAPER/LIVE control (confirmed, identity-gated, audited), Execution Status, warnings, blocker summary + link, Emergency Stop | Readiness checklist detail, remediation guidance |
| **Settings → Broker Routing** | **Configure + LIVE Readiness Gate** | Deployment checklist (11 rows), preparation steps, remediation hints, LIVE Authorization / Server Arm records, current-mode display (read-only), data-provider/QTP/manual routing, broker accounts | Mode mutation |
| **Validation** | **Diagnose + Recover** | SystemDiagnostics, BrokerAuthCapabilities, market-data/WS/candle/anchor/MOE diagnostics, broker-readiness KV evidence, **Reconcile & Recover + Adopt** | LIVE verdict/checklist rendering (pointer only) |

Mental model: **Control / Gate / Evidence** — each backend truth has exactly one Control surface; the Gate renders where operators need it (checklist in Broker Routing, verdict summary on Dashboard); Evidence lives on Validation. Result: LIVE-readiness representations drop from 5 to: 1 gate (Broker Routing) + 1 summary (Dashboard) + 1 pointer (Validation) + the SystemDiagnostics evidence row.

### 1.1 Decision: single mutable mode control (RESOLVED)

**Broker Routing's PAPER/LIVE selector becomes read-only display.** The Dashboard selector is the single mutable control.

Justification for NOT keeping two mutable selectors:
- Two mutable controls require two call sites kept behaviorally identical forever (identity, reason, confirm, `rejected` handling, E-STOP). The only proof of "no divergence" is a single shared call site — at which point the second selector adds risk and zero capability.
- Today's divergence is real and audit-relevant: dashboard sends hardcoded `updatedBy:'OPERATOR'` with no identity gate; Broker Routing requires `sysInfo.operatorIdentity`. One path ends this class of bug permanently.
- A settings modal is the wrong home for a live-session control: conditionally mounted, two clicks deep, invisible during an incident.
- Cost accepted: while fixing blockers inside Broker Routing, the operator switches mode from the Dashboard (one click away). The Broker Routing mode display carries a "Change from Dashboard → Execution Mode" hint.

All safety semantics of the current Broker Routing selector move INTO the dashboard control (Phase 2b): confirmation modal with checklist, operator-identity gate, real `updatedBy` + `reason`, sync-steps result display, `status:'rejected'` handling, E-STOP lockout, LIVE→PAPER one-click (no modal), mode never silently reverted.

### 1.2 Resolved decisions (from review)

- **D1**: Reconcile & Recover + Adopt stay on the Validation tab; Broker Routing's failed "Reconciliation" checklist row gains navigation to it (§Phase 3).
- **D2**: Dashboard PAPER→LIVE gains a confirmation modal. One-click LIVE is intentionally removed. LIVE→PAPER and E-STOP stay one-click.
- **D3**: Broker API tab deleted entirely. Consequence (accepted, documented): the UI loses its only writer of Fyers app credentials (`FYERS_CLIENT_ID`/`FYERS_SECRET_KEY`) to `.env` via `POST /auth/credentials` (`auth_routes.py:234-256`). These are set-once values; `.env` remains the documented authority (CLAUDE.md) and is managed by manual edit / `sync_fyers_token.sh`. **The backend endpoint is NOT modified or deprecated.**

---

## 2. Validated current-state summary (condensed from the audit + review)

- Dead/misleading settings tabs: Broker API (superseded by accounts CRUD; only live function is the `.env` writer above), Chart API (100% dead; fake test alert), Trading Rules (all controls dead; honesty banner present), Notifications (100% dead). localStorage `tradingSettings` has no reader (only `removeItem` on logout). Global footer Save posts everything to `/auth/credentials`, which consumes only `brokerName`/`brokerApiKey`/`brokerSecret`.
- Fully wired and kept as-is: Broker Routing sections, Risk Limits (`/api/v1/live/risk-config`), broker accounts CRUD.
- Dashboard `ExecutionModePanel` (`StartupOrchestrator.tsx:434-600`): mode selector (no confirm, hardcoded identity), Execution Status, ~11-row preparation checklist, warnings, Emergency Stop.
- Validation tab = `ValidationDashboard` + `SystemHealthPanel` (934 lines): duplicates the LIVE verdict/blockers ("LIVE Readiness" section, :733-862) and 5 readiness evidence chips ("Broker Readiness" section, :666-727); also owns Reconcile & Recover + Adopt (:774-848) — the app's only reconciliation-recovery surface.
- Stale plan assumption corrected: the automation scheduler IS started at backend boot (`main.py:155-156` → `start_scheduler()`); see Phase 4.
- Mobile: `ExecutionModePanel` renders on mobile via the full StartupOrchestrator card (`page.tsx:585`); `MobileTradingDashboard` reads only `selectedMode`. The Validation tab is desktop-only today.

---

## 3. Phases

Sequencing: 1 → 2a → 2b → 3. Each phase = one feature branch + one PR (per repo Git/PR workflow), independently revertable. Phase 2b is **safety-sensitive, not cleanup** — it changes how LIVE/PAPER routing is controlled (identity, confirmation, rejection handling, E-STOP) and ships alone.

Standard validation for EVERY phase (desktop + mobile):
- `cd trading-ui && npx tsc --noEmit` and `npm run lint`
- `bash start-all.sh --rebuild`, smoke on desktop viewport AND <768px mobile viewport
- No new pollers introduced (UI_ARCHITECTURE §3 — providers own all intervals)

---

### Phase 1 — Dead-tab cleanup (Class A)

**Files**: `trading-ui/components/TradingSettingsModal.tsx` (only file).

**Tasks**
1. Delete tab renders + nav entries: `broker`, `chart`, `trading`, `notifications`.
2. **Change default `activeTab` from `'broker'` to `'routing'`** (line 15) — without this, the modal opens on an empty panel.
3. Delete footer global Save button, `handleSave`, "Settings are saved locally and encrypted for security." text, `testChartConnection`, `testBrokerConnection`, `refreshAuthStatus`/`connStatus` (used only by deleted tabs), and the now-unused `settings` state fields + `saveAuthCredentials` import.
4. Tab list becomes: 🔀 Broker Routing · ⚠️ Risk Limits · ⏱️ Automation.

**Before/after UX**: 7 tabs (4 dead) + misleading global Save → 3 wired tabs, opens on Broker Routing, per-tab Save only.
**Ownership moved**: none. **Behavior changed**: none at runtime (deleted controls had no consumers) — EXCEPT the documented loss below.
**Documented functionality loss (accepted, D3)**: no UI writer for Fyers app credentials to `.env`. Zerodha/Fyers login flows are unaffected (StartupOrchestrator owns Fyers auth; Broker Accounts owns Zerodha). Backend `/auth/credentials` remains live and untouched.
**API/provider dependencies**: removes calls to `/auth/status` (modal-local copy) and `/auth/credentials`. No provider changes.
**Blast radius**: one component. No shared state, no providers, no other importers of the deleted code.
**Regression risks**: broken default tab (covered by task 2); dangling imports (tsc catches).
**Test matrix**: open modal → lands on Broker Routing; each remaining tab loads + saves; Fyers login via StartupOrchestrator; Zerodha login via Broker Accounts → Login/Validate; mobile: horizontal tab nav scrolls with 3 tabs.
**Rollback**: revert the PR — restores all tabs verbatim.

---

### Phase 2a — Move preparation diagnostics to Broker Routing (display-only, Class A/B)

**Files**: `trading-ui/components/StartupOrchestrator.tsx`, `trading-ui/components/BrokerRoutingSettings.tsx`, `trading-ui/components/broker-routing/BrokerReadinessSection.tsx`.

**Tasks**
1. `StartupOrchestrator` `ExecutionModePanel`: remove the `hasPrep` checklist render block (:541-553). **KEEP `execBlockers()`** (:376-383) — it feeds the Blocked-state blocker list inside the Execution Status box, which stays. Add a one-line summary under Execution Status: `ⓘ N blockers — details in Settings → Broker Routing` (N = count of `preparation[]` steps with `ok===false`; rendered only when N>0).
2. `BrokerRoutingSettings` (the state owner): call `useExecutionMode()` from StrategyProvider and pass `preparation` + `warnings` down as props. **Do NOT add a fetch or poller** — the provider poll is app-wide and subscriber-gated; mounting the settings modal simply subscribes.
3. `BrokerReadinessSection`: new "Preparation steps" block rendered between the Deployment Checklist and the "LIVE cannot start because" panel, using the existing ✓/⏳/✗ icon semantics (recoverable → ⏳).

**Before/after UX**: dashboard right panel loses ~150px of diagnostic rows, keeps status + blocker count; Broker Routing gains live preparation steps beneath its checklist.
**Ownership moved**: preparation *display* moves Dashboard → Broker Routing. Data ownership unchanged (`/api/v1/live/execution-mode → preparation[]`, StrategyProvider).
**Behavior changed vs display-only**: display-only. No mutation paths touched.
**API/provider dependencies**: `useExecutionMode()` newly consumed inside the settings tree. None added to the network layer.
**Blast radius**: 3 files; `ExecutionModePanel` is shared by compact (desktop) and full (mobile) renders, so both change identically.
**Regression risks**: blocker count disagreeing with the moved list (derive both from the same `preparation[]`); accidentally removing the Blocked-state blocker list (guarded by test matrix).
**Test matrix**: LIVE mode with failing prep → dashboard count matches Broker Routing list; recoverable vs non-recoverable icons correct; PAPER mode → no count line; mobile full card shows summary not list; settings modal closed → no extra polling (verify via network tab).
**Rollback**: revert PR — checklist returns to dashboard.

---

### Phase 2b — Mode-control consolidation (SAFETY-SENSITIVE, Class B — ships alone)

This phase changes how LIVE/PAPER routing is controlled. It is not cleanup. Review rated it medium risk; the full matrix below is mandatory before merge.

**Files**: `trading-ui/components/StartupOrchestrator.tsx`, `trading-ui/components/broker-routing/BrokerReadinessSection.tsx`, `trading-ui/components/BrokerRoutingSettings.tsx`, new `trading-ui/components/broker-routing/LiveConfirmModal.tsx` (extracted, shared-styled), `trading-ui/components/broker-routing/shared.tsx` (types).

**Tasks**
1. **Dashboard becomes the single mutable control.** `selectMode('LIVE')` no longer POSTs directly; it opens `LiveConfirmModal`.
   - On modal open: one-shot `getLiveReadinessRaw()` + `getSystemInfoRaw()` (existing services; fresh facts at decision time; **no poller added**). Modal renders the same 11 checklist rows (reuse `buildChecklist()` — export it from `BrokerReadinessSection` or move to `shared.tsx`).
   - Identity gate: LIVE confirm button disabled when `sysInfo.operatorIdentity` is absent, with the same tooltip Broker Routing uses today. The mutation sends `{ mode, reason: 'Operator set execution mode LIVE', updatedBy: sysInfo.operatorIdentity }` — **never** the hardcoded `'OPERATOR'`.
   - Keep the existing `status:'rejected'` handling from `selectMode` (:274-277) — it is the LIVE→PAPER-with-open-exposure path and must surface the backend reason verbatim. (The current `orchestrateMode` lacks this; the merged handler keeps the dashboard's version.)
   - E-STOP: mode buttons remain disabled while `emergencyStop` is engaged (current dashboard behavior, now the only path — closing the review's G4 asymmetry).
   - LIVE→PAPER: one click, no modal, `rejected` handled.
   - Post-confirm: render `syncSteps` from the mutation response inside the modal result area; mode is never silently reverted — blockers shown, matching LIVE-12 semantics.
2. **Broker Routing selector demoted to display.** `BrokerReadinessSection` mode area becomes a read-only current-mode chip (PAPER amber / LIVE red) + "Change from Dashboard → Execution Mode". Remove `onOrchestrateMode`, `showLiveConfirm`, `onOpenLiveConfirm`, `onCancelLiveConfirm`, `liveSwitchBusy`, `syncSteps` props and the inline modal. Remove `orchestrateMode`/`openLiveConfirm`/`syncSteps` state from `BrokerRoutingSettings`.
3. Everything else in `BrokerReadinessSection` (authorization, arm, checklist, remediation, overall status) is untouched.

**Before/after UX**: two divergent mutable selectors → one confirmed, identity-gated dashboard control; Broker Routing shows mode + gate, mutates nothing.
**Ownership moved**: mode mutation Broker Routing → Dashboard (exclusive).
**Behavior changed vs display-only**: BEHAVIOR CHANGE — confirmation now required for PAPER→LIVE; audit identity becomes real; Broker Routing can no longer mutate mode.
**API/provider dependencies**: existing `setExecutionMode`, `getLiveReadinessRaw`, `getSystemInfoRaw` services; `useExecutionMode()` provider. Nothing new on the backend.
**Blast radius**: 4-5 files; the mode-mutation call sites in the app drop from 2 to 1 (`grep setExecutionMode` must return exactly one component call site post-change, plus the service definition).
**Regression risks**: losing `rejected` handling; identity gate accidentally blocking PAPER→PAPER/LIVE→PAPER (gate applies to the LIVE confirm only; mode-change-blocked-without-identity applies to the mutation as today's `orchestrateMode` does); stale readiness snapshot in modal (mitigate: fetch on open + Refresh link); mobile modal layout.

**Safety-critical test matrix (all must pass, desktop AND mobile):**

| # | Scenario | Expected |
|---|---|---|
| 1 | PAPER→LIVE, operator identity configured | Modal with live checklist → Confirm → mode LIVE, `selectedBy` = real identity, syncSteps shown |
| 2 | PAPER→LIVE, no operator identity | Confirm disabled + tooltip; no POST fired |
| 3 | LIVE→PAPER, no open LIVE exposure | One click, no modal, mode PAPER |
| 4 | LIVE→PAPER, open LIVE exposure (backend `status:'rejected'`) | Rejection reason surfaced verbatim; mode stays LIVE |
| 5 | E-STOP engaged | Both mode buttons disabled on Dashboard; Broker Routing shows display-only mode (no mutation path exists) |
| 6 | LIVE confirmed while blockers exist | Mode stays LIVE, blockers listed, never silently reverted |
| 7 | Modal cancel | No POST, state unchanged |
| 8 | Broker Routing tab | No mutable mode control present; chip matches `/api/v1/live/execution-mode` within one poll tick |
| 9 | Mobile full card | Modal usable; confirm/cancel reachable; checklist readable |
| 10 | Audit check | Backend capability/arm records show real identity, not `'OPERATOR'` |

**Rollback boundary**: revert the PR — restores both current selectors exactly (including today's divergence). No data migration; nothing persisted client-side.

---

### Phase 3 — Validation consolidation (Diagnose + Recover) (Class A/B)

**Files**: `trading-ui/components/SystemHealthPanel.tsx`, `trading-ui/components/broker-routing/BrokerReadinessSection.tsx` (remediation link), `trading-ui/app/page.tsx` (navigation listener).

**Tasks**
1. In `SystemHealthPanel` remove ONLY the duplicated gate renderings:
   - The 5 readiness chips in "Broker Readiness" (:675-701) — same `/api/v1/live/readiness` evidence as the Broker Routing checklist.
   - The "LIVE Readiness" verdict badge + KV grid + blockers list (:733-769) — third copy of the gate.
   - Replace with one pointer line: "LIVE readiness verdict and checklist → Settings → Broker Routing".
2. **PRESERVE, verbatim**: `SystemDiagnostics`, `BrokerAuthCapabilities` (per-capability HTTP codes exist nowhere else), the full `/api/v1/broker/readiness` KV evidence grid (token expiry, permissions, symbol master), all market-data/WS/subscriptions/candle/anchor/MOE sections, merged warnings, and **Reconcile & Recover + Adopt** — promoted into its own titled section ("Reconciliation recovery") since its parent section shrinks.
3. Cross-navigation: when the Broker Routing checklist's Reconciliation row is failing, its remediation hint becomes a link → closes the settings modal and switches the page to the Validation tab. Mechanism: a lightweight custom window event (e.g. `tk:open-validation`) dispatched from the settings tree, listener in `page.tsx` calls `setActiveTab('validation')` (same pattern class as QtpPanel's `onOpenValidation`, without threading props through `MainLayout`). No new provider.
4. Known limitation (documented, unchanged): Validation is desktop-only; on mobile the link is hidden.

**Before/after UX**: Validation loses two redundant gate sections; keeps all evidence depth + recovery actions; gains nothing to disagree with Broker Routing about.
**Ownership moved**: LIVE verdict/checklist rendering → Broker Routing exclusively (already its owner after 2a/2b; this removes the duplicates).
**Behavior changed vs display-only**: display-only removals + one preserved control relocated within the same page + new navigation link.
**API/provider dependencies**: unchanged (`useReadiness` still supplies the KV evidence; reconciliation services untouched).
**Blast radius**: 3 files.
**Regression risks**: breaking Reconcile & Recover / Adopt (guarded below); dashboard chip tooltips (`page.tsx:411,422`) still say "full detail lives in the Validation tab" — remains true (tick/MOE detail stays); event listener leak (cleanup in useEffect).
**Test matrix**: Reconcile & Recover runs end-to-end (CLEAN and BLOCKED outcomes render; cancelled/adopted/skipped/mismatch lists render); Adopt button flow works and refreshes; pointer line renders; failed Reconciliation row in Broker Routing → link closes modal + lands on Validation; passing row → no link; desktop + mobile smoke (mobile: no crash from absent validation tab).
**Rollback**: revert PR — restores duplicated sections.

---

### Phase 4 — Automation (verification first; no work scheduled)

Stale-assumption check before ANY Automation UI work: the scheduler is started at backend boot (`main.py:155-156`, `auto_schedule.start_scheduler()`, `schedulerWired=_running`). At runtime, inspect `GET /api/v1/automation/status` (schedulerWired, lastPrepareRun, lastSelectRun, nextRunIst) against the tab's "Phase C placeholder" copy. Outcome A (scheduler live): update the tab's status copy — Class A. Outcome B (wired but inert): leave as-is. Nothing else in this phase; conditional backend-dependent settings (session timeout, EOD square-off, default per-trade risk) stay out of scope until separately specified.

---

## 4. Final element disposition (delta from the audit version)

| Element | Audit said | Final |
|---|---|---|
| Dashboard mode selector | KEEP | KEEP — becomes the ONLY mutable control (confirmed, identity-gated) |
| Broker Routing mode selector | MERGE | **DEMOTE to read-only display** + pointer to Dashboard |
| Dashboard prep checklist | MOVE | MOVE to Broker Routing (2a) |
| Validation "LIVE Readiness" section | (unexamined) | **DELETE duplicate gate rendering; keep Reconcile & Recover + Adopt** |
| Validation "Broker Readiness" 5 chips | (unexamined) | **DELETE** (KV evidence grid + BrokerAuthCapabilities stay) |
| Broker API / Chart API / Trading Rules / Notifications tabs | DELETE | DELETE (Phase 1; default tab → routing; `.env`-writer loss documented) |
| Global footer Save + "encrypted" text | Remove | DELETE (Phase 1) |
| Navbar pill, engine badge, E-STOP badge, connection, warnings, Emergency Stop, Risk Limits, routing sections, accounts CRUD | KEEP | KEEP unchanged |

## 5. Out of scope / explicitly not done

- Any backend change, including `/auth/credentials` (no 410, no removal).
- Engine, strategy, broker-adapter, or parity-sensitive files — untouched; no replay cert required (frontend-only).
- Pushing to `main` or merging PRs (operator reviews and merges, per repo workflow).
