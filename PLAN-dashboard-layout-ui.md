# PLAN — Dashboard layout consolidation (UI-only)

> Owner: Yuvi · Drafted 2026-07-31 · Status: **approved and implemented — awaiting local build + visual verification**
>
> **Implementation delta vs. this plan (2026-07-31):**
> - `confirm()` used for engine OFF. Checked first: no generic confirm dialog
>   exists in the codebase. `LiveConfirmModal` is LIVE-readiness-specific, and
>   `confirm()` is already the house pattern for destructive engine actions
>   (`page.tsx` timeframe restart, `BrokerRoutingSettings` account delete).
> - `LoginModal.tsx` **deleted**, not retained. Verified genuinely dead: the only
>   import was `MainLayout`, and `tradingUser` appeared in no other file.
> - `net new`: −677 / +377 lines. `npx tsc --noEmit` exits 0. Lint introduces zero
>   new findings (the 4 `_` warnings in `StartupOrchestrator` are pre-existing on
>   `main` — confirmed by stash-and-rerun).
> - **`next build` NOT verified** — the sandbox cannot reach `registry.npmjs.org`
>   to fetch the linux SWC binary. Must be run locally. See §8.
> Classification: **Class A** (UI/display only) · BlastContext class: **E → A** (no backend, no strategy path)
> Branch: `local-ui-layout-1` · PR to `main`, never direct push

---

## 1. Problem

Four separate complaints, one root cause plus three unrelated small defects.

**P1 — dead vertical space (the red box).**
`app/page.tsx:406` is `flex items-start justify-between`. The LEFT column holds two
short chips (Last Data / T.MTM pill, ~70px tall). The RIGHT column holds
`StartupOrchestrator compact`, which renders the entire `ExecutionModePanel`
inline (`StartupOrchestrator.tsx:818-822`) — mode selector + Execution Status box +
blockers + warnings + Emergency Stop, ~380-420px tall. `items-start` means the
short column does not stretch; the height difference **is** the red box.

Consequence downstream: the strike table starts ~400px down the page, and at
`w-[60%]` (`page.tsx:656`) it horizontally scrolls its own columns while the
Account Summary at `w-[40%]` has slack.

**P2 — `(closed)` shown during pre-open.**
`Navbar.tsx:151` renders `(closed)` whenever `nifty.fresh !== true`. `fresh` is a
900-second last-trade age test. Between 09:00 and 09:15 IST the index has no
trades, so `fresh=false` and the label reads `(closed)` — which is wrong, the
market is in pre-open.

The backend **already returns the correct state**. `market_quotes_routes.py:95-99`
returns `data.session.sessionState` (`PRE_OPEN_COLLECTION` / `PRE_OPEN_REFERENCE` /
`NORMAL_OPEN` / …) and `marketSummaryAllowed`. `MarketProvider.tsx:89` stores only
`json.data.quotes` and **discards `json.data.session`**. Nothing to build — one
field to stop throwing away.

**P2b — NIFTY invisible on phones.**
The whole market pill is `hidden md:flex` (`Navbar.tsx:123`), i.e. hidden below
768px. Note the breakpoint mismatch: `useIsMobile` switches trees at **1024px**
(`hooks/useIsMobile.ts:18`) but the pill hides at **768px**. So between 768–1023px
the mobile page tree renders *with* a visible NIFTY pill; below 768px NIFTY
disappears entirely. The mobile mini-status line at `page.tsx:389-398` shows date,
last-data time and connection — but no price.

**P3 — Sign In in the top row.** Decided: remove the whole auth UI.

**P4 — Start/Stop as two buttons + always-on TICK/MOE chips.** Decided: single
ON/OFF toggle with a confirm on OFF; chips shrink to LED dots.

---

## 2. Non-goals — explicitly out of scope

Listed so scope creep is a visible violation, not a judgement call:

- No backend file is opened. Zero Python changes.
- No change to any polling interval, endpoint, request shape or response parsing
  other than *retaining* a field already in the payload.
- No change to `StrikePricesTable`, `AccountSummary`, `OngoingTradesTable`,
  `PinePnLTable`, `QtpPanel` internals. They are moved, not edited.
- No change to `startEngine` / `stopEngine` / MTM save / MTM reset handlers or
  their request bodies.
- No frozen file (§16a) is touched. No high-risk file (§16c) is touched.
- Manual PAPER Trades table stays full-width at the bottom — unchanged.
- Mobile tree (`isMobile === true` branch, `page.tsx:602-639`) is unchanged except
  where explicitly stated in F2.

---

## 3. Target layout

```
┌───────────────────────────────────────────────────────────────────────────┐
│ TradeKit  Dashboard Charts AI Trades Validation │ 31/07 Fyers PAPER        │
│                    NIFTY 24,383 pre-open  BANKNIFTY  VIX  ■ STOPPED  ⚠3m ⚙ │  ← no Sign In
└───────────────────────────────────────────────────────────────────────────┘
┌──────────────────────────────────────────────────┬────────────────────────┐
│ [NIFTY] [SENSEX] [BANKNIFTY]                     │  ● ● ●   09:18:03      │  ← LED dots
│ ┌──────────────────────────────────────────────┐ │  [  off  ‖  ON  ]      │  ← engine toggle
│ │  STRIKE TABLE                    (~72% wide) │ │  ──────────────────    │
│ └──────────────────────────────────────────────┘ │  EXECUTION MODE        │
│ ┌──────────────────────────────────────────────┐ │  PAPER | LIVE          │
│ │  ACCOUNT SUMMARY · STRATEGY P&L              │ │  Execution status …    │
│ │                                              │ │  Emergency stop        │
│ └──────────────────────────────────────────────┘ │  ──────────────────    │
│                                                  │  T.MTM (ACCOUNT)       │
│                                                  │  +₹6,968  Pk ₹8,736    │
│                                                  │  ⚙ CONFIG              │
│                                                  │  ──────────────────    │
│                                                  │  ⚡ Square Off All      │
│                                                  │  🎯 QTP  🔄 Refresh     │
│                                                  │  (sticky top-16)       │
└──────────────────────────────────────────────────┴────────────────────────┘
┌───────────────────────────────────────────────────────────────────────────┐
│ MANUAL PAPER TRADES — full width, unchanged                               │
└───────────────────────────────────────────────────────────────────────────┘
```

Rail: `w-[320px] xl:w-[360px] shrink-0 sticky top-16 self-start`.
Left column: `flex-1 min-w-0` (the `min-w-0` matters — without it the strike
table's intrinsic width pushes the rail off-screen, which is the current
horizontal-overflow symptom).

Both tables already sit inside `overflow-x-auto` wrappers
(`StrikePricesTable.tsx:601`, `AccountSummary.tsx:633`), so widening the strike
table from 60% → ~72% strictly *reduces* internal scrolling. No new scroll risk.

---

## 4. Files changed — 5 files, all under `trading-ui/`

### F1 · `trading-ui/app/page.tsx` — the layout change

| Before | After |
|---|---|
| `L406` top bar `flex items-start justify-between` with LEFT chips + RIGHT tall orchestrator | Top bar **deleted**. Its contents move into the rail. |
| `L413-448` Last Data chip + TICK chip + MOE chip | Replaced by `<RailStatusDots />` — three dots + `lastDataReceivedAt` time. Same three source values (`strategyStatus.lastDataReceivedAt`, `tickUsable`, `moeEnabled`); same MOE `onClick → setActiveTab('validation')`. |
| `L452-556` T.MTM pill | Moved verbatim into the rail. Markup keeps the same `dirtyAccountRef` / `setAccountTopCfg` / `saveAccountMtm` / `resetAccountMtm` wiring. Config row wraps to 2 lines at 320px — acceptable, it is behind the `⚙ CONFIG` toggle. |
| `L560-595` right command cluster | Becomes the rail body: orchestrator → Square Off All → QTP / Refresh. |
| `L654-669` `flex gap-2` with `w-[60%]` + `w-[40%]` | `flex gap-3` with `flex-1 min-w-0` (tables, stacked `space-y-2`) + `w-[320px] xl:w-[360px] shrink-0 sticky top-16 self-start` (rail). |
| `L672-677` `<OngoingTradesTable/>` | Unchanged, unmoved. |
| `L649-651` IndexSelector | Unchanged, stays above the strike table inside the left column. |

State/hooks touched: **none added, none removed.** `showAccountMtmConfig`,
`useMtmProtection`, `useMtmSummary`, `useStrategyStatus`, `useMarketHealth` all
keep the same call sites — only their JSX position moves.

### F2 · `trading-ui/components/layout/Navbar.tsx`

1. **Pre-open label.** `L146-156` gains one branch *before* the `niftyLocked` branch:
   `sessionState` starts with `PRE_OPEN` → render `pre-open` (amber). Everything
   else identical, including the `lastSpotDate` and `niftyChange` branches.
2. **Mobile NIFTY.** New compact chip in the always-rendered left cluster
   (next to the E-STOP slot, `L107-114`), classed `md:hidden` so it appears only
   where the big pill is hidden. Reads the same `nifty` object — no new subscription.
   Benefit over patching `page.tsx`: works on `/trades` too, not just the dashboard.
3. **Remove auth UI.** Delete `L186-284` (Sign In button, avatar, dropdown),
   `L46 showUserDropdown`, `L47 showAIChat`, `L288-296 <AITradingChat>`, the
   `AITradingChat` import (`L5`), the `User` interface and the `user` / `onLogin` /
   `onLogout` props.
   **Verified safe:** `AITradingChat` has a second, independent mount in
   `Sidebar.tsx:32,351,362`. Removing the Navbar copy does **not** orphan the AI
   assistant. The `⚙` settings button (`L177-184`) is separate and stays.

### F3 · `trading-ui/providers/MarketProvider.tsx` + `services/market.ts`

- `market.ts:19` — widen the type:
  `data?: { quotes?: …; session?: { sessionState?: string; nowIst?: string; marketSummaryAllowed?: boolean } }`
- `MarketProvider.tsx:89` and `:97` — also `setSession(json.data.session ?? null)`.
- Export `useMarketSession()` reading context **without** a new `useResource`
  subscription — same pattern already used by `useMarketHealthError` (`L146`) and
  `useRefreshQuotes` (`L158`).

**No new fetch. No new poll. Same single `/index-quotes` call, one more field kept.**

### F4 · `trading-ui/components/StartupOrchestrator.tsx` — compact branch only

Replace `L715-751` (the two-button row) with one segmented toggle.

- ON click → existing `startEngine` handler, unchanged, no confirm (starting is safe).
- OFF click → `confirm('Stop the <INDEX> engine? Tick and candle loops halt and the
  engine will rehydrate on restart.')` → on true, existing `stopEngine` handler.
- `isProcessing` / `isStarting` / `isLoading` disabled logic copied as-is.
- **The `!marketOpen` gate is NOT re-added** (Non-negotiable Rules: early 07:00
  warmup start is intentional).
- `isAuth` branch, Fyers login card, manual-token paste, `ExecutionModePanel`
  mount: **untouched**.
- The full (non-compact) render at `L827+` — used by the mobile tree — is
  **untouched**. Mobile keeps two buttons.

### F5 · `trading-ui/components/layout/MainLayout.tsx`

Drop `user` state, the `localStorage.getItem('tradingUser')` effect, `handleLogin`,
`handleLogout`, the `<LoginModal>` mount and the now-unused props passed to Navbar.
`headerNav` / `headerSummary` slots and both settings modals stay.

Keep `LoginModal.tsx` on disk — dead but recoverable. Deleting it makes the revert
a restore-from-git instead of a one-line re-add.

---

## 5. Ownership chain — proof nothing functional moves

| Layer | Before | After |
|---|---|---|
| Config | `strategy_config_*.json` | identical |
| Runtime state | `StrikeState` | identical |
| Subscription / Fyers / cache / transform | backend | **not opened** |
| API | `/table-snapshot`, `/strategy/status`, `/mtm/summary`, `/manual-trades`, `/index-quotes`, `/live/execution-mode` | identical endpoints, identical intervals, identical parsing; `/index-quotes` keeps one extra field it was already receiving |
| UI | `StrikePricesTable` sole consumer of `/table-snapshot` (Law 1) | still sole consumer — moved in the DOM, not edited |
| Safety / P&L | backend-owned | untouched |

Architecture Law check: (1) frontend still computes nothing — the LED dots render
booleans the backend already emits; (2) no second data path introduced; (3) no
parity file; (4) no fallback added — the pre-open label is a **new honest branch**
on a value the backend supplies, not a fabricated default; (5) determinism is
backend-only; (6) ATM logic untouched; (7) readiness logic untouched.

---

## 6. Blast radius

**Files:** 5, all `trading-ui/`. **Backend files: 0. Python: 0. SQL: 0.**

**Frozen boundaries (§16):** none touched.
`strategy_runner.py`, `entry_engine.py`, `indicator_model.py`,
`incremental_engine.py`, `regime_engine.py`, `trade_state.py`, `db/models.py`,
`db/database.py` — all untouched.

**Component consumers of the changed files:**

| Changed | Imported by | Effect |
|---|---|---|
| `page.tsx` | nothing (route root) | contained |
| `Navbar.tsx` | `MainLayout` only | prop signature shrinks; `MainLayout` is the only caller and is edited in the same commit |
| `MainLayout.tsx` | `app/page.tsx:384`, `app/trades/page.tsx:93`, `app/backtest/page.tsx:267` | **verified**: `/trades` and `/backtest` render bare `<MainLayout>` with no props. Only `app/page.tsx` passes `headerNav`/`headerSummary`, both of which are kept. Removing the auth props affects no caller. |
| `MarketProvider.tsx` | `Navbar`, `page.tsx`, `StrikePricesTable`, others via hooks | additive only — existing hooks unchanged |
| `StartupOrchestrator.tsx` | `page.tsx` (compact + full) | compact branch only; full branch byte-identical |

Note the BlastContext caveat in CLAUDE.md: the frontend graph has **weak TSX
symbol extraction**. Use `radius`/`context` to identify files, then read them —
do not trust frontend symbol-level output as impact proof.

---

## 7. Regression risk register

| # | Risk | Likelihood | Mitigation |
|---|---|---|---|
| R1 | Rail pushed off-screen / horizontal scroll returns | Medium | `min-w-0` on the flex-1 left column. Verify at 1280 / 1440 / 1920. |
| R2 | T.MTM config inputs unusable at 320px | Medium | `flex-wrap` already present (`L511`). Verify SAVE/RESET reachable without scroll. |
| R3 | `dirtyAccountRef` breaks → 5s poll overwrites typing | Low | Move JSX verbatim; do not re-wire handlers. Test: type in Target, wait 10s, value must persist. |
| R4 | Tick/MOE state harder to read as dots | Medium | `title` tooltips on every dot; red dot is a filled pulse, not a subtle tint. |
| R5 | Accidental engine stop via toggle | **High if unguarded** | `confirm()` on OFF. Mid-session stop → orphaned trades / naked leg (RCA-2026-07-16). |
| R6 | Removing Navbar auth breaks AI assistant | **Ruled out** | Sidebar has an independent mount (`Sidebar.tsx:351`). |
| R7 | `MainLayout` prop removal breaks another route | **Ruled out** | All 3 call sites checked: `/trades:93` and `/backtest:267` render `<MainLayout>` with no props; only `app/page.tsx:384` passes props, and those are kept. |
| R8 | `pre-open` label shows when session payload absent | Low | Fall back to today's exact behaviour when `sessionState` is missing/`UNKNOWN`. Fail to the honest old string, never to `pre-open`. |
| R9 | Sticky rail overlaps the fixed 56px navbar | Low | `top-16` (64px) > `h-14` (56px). Verify on scroll. |

---

## 8. Verification — required before PR

Ordered. Every step is read-only or frontend-only; none require the engine to trade.

1. ✅ `cd trading-ui && npx tsc --noEmit` → exit 0
2. ✅ `cd trading-ui && npm run lint` → 14 errors / 28 warnings, **all pre-existing
   on `main`**. Only changed file appearing is `StartupOrchestrator.tsx` with 4 `_`
   unused-var warnings, confirmed identical on a stashed baseline. Zero new findings.
3. ⬜ **`bash start-all.sh --rebuild` — YOU MUST RUN THIS.** `next build` could not
   be executed in the sandbox: it tries to download `@next/swc-linux-x64-gnu` and
   the environment has no npm registry access (`EAI_AGAIN registry.npmjs.org`).
   This is an environment limit, not a code signal — `tsc --noEmit` type-checked
   and parsed every changed file, so syntax and types are sound, but the
   production bundle is unproven until you build locally.
4. **Visual, engine STOPPED**, at 1280 / 1440 / 1920 and at 390 / 768 / 1023px:
   no red-box gap, no horizontal page scroll, rail sticks on scroll, NIFTY visible
   at 390px.
5. **Data identity check — the one that actually matters.** With the engine
   running, capture before/after and diff:
   ```
   curl -s localhost:8000/api/v1/strategy/table-snapshot?index=NIFTY > after_table_snapshot.json
   diff before_table_snapshot.json after_table_snapshot.json
   ```
   (`before_table_snapshot.json` already exists at repo root.) Repeat for
   `/strategy/status` and `/mtm/summary`. **Any diff beyond timestamps = stop.**
6. Network tab: request count and cadence per endpoint identical to `main`.
   Specifically confirm `/index-quotes` is still one call, not two.
7. Interaction pass: engine ON → OFF (confirm appears, Cancel truly cancels) ·
   T.MTM SAVE/RESET · QTP opens and shows live strikes · Refresh Market Data ·
   MOE dot → Validation tab · index switch NIFTY→SENSEX→BANKNIFTY.
8. Pre-open label: cannot be tested at 09:00 on demand. Test by stubbing the
   provider's `session` value in devtools, or accept a next-session live check
   and record it in the PR as a known-untested-live item. **Do not claim verified
   until seen at 09:05 IST on a trading day.**

---

## 9. Rollback

Single squashed commit on `local-ui-layout-1`. Revert = `git revert <sha>`.
No migration, no persisted state, no config schema change, nothing to undo on the
server beyond a frontend rebuild:
`cd ~/TradeKit/trading-ui && npm run build && pm2 restart trading-frontend`.

Frontend-only, so `deploy/deploy.sh`'s backend restart is **not** required — which
also means this cannot trip the market-hours guard. Still: do not rebuild the
frontend during 09:15–15:30 IST while positions are open.

---

## 10. Open items requiring a decision before code

1. **Rail width** — 320px, or 360px, or `xl:` responsive as specced? Affects
   whether the T.MTM config row wraps.
2. **Square Off All** — currently `disabled` with "backend ownership pending".
   Keep it visible-but-disabled in the rail (honest, per §10 UI honesty), or move
   it behind the Validation tab until the backend owns it?
3. ~~`/trades` MainLayout coupling~~ — **resolved**, see R7. No action.
4. **Actual pre-open price** (vs. label) — separate scope, needs a backend feed
   change. Not in this PR.
