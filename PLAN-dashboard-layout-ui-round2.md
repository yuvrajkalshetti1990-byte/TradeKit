# PLAN — Dashboard UI round 2 (sidebar, nav consistency, dead surface removal)

> Owner: Yuvi · Drafted 2026-07-31 · Status: **awaiting sign-off, no code written**
> Branch: continues `local-ui-layout-1` (round 1 committed at `c05cd46`)
> Classification: **Class A** for 4 of 5 items · **Class B** for the URL-routed views (§3)
> Backend files: **0**. Frozen files (§16a): **0**. High-risk files (§16c): **0**.

---

## 0. Honest scope warning — read this first

Round 1 was pure layout. Round 2 is **not** uniformly cosmetic. Two items change
behaviour and must be reviewed as such:

| Item | Truly cosmetic? |
|---|---|
| #2 timeframe relocation | No — changes where a **destructive** control lives |
| #4 URL-routed views | No — `activeTab` gains a URL as its source of truth |
| #1 account bar removal | Removes a real (unused) network call |
| #3 engine colours | Yes |
| #5 sidebar rail | Yes (CSS + one persisted preference) |

Nothing touches strategy, execution, P&L or market data. But "UI only" is not the
same as "behaviour identical", and #4 in particular deserves a real look.

---

## 1. #1 — Delete the account selector bar

**Evidence it is dead:**
- `AccountSummary.tsx:231` `activeAccountId` — written by `setActiveAccountId`,
  read **only** to pass back into the bar. Drives no request, no filter, no scope.
- `AccountSelectorBar.tsx:63,71,78` — three of four buttons hardcode `disabled`.
- `AccountSelectorBar.tsx:56-58` — **`Execution: PAPER` is a hardcoded string.**
  It renders "PAPER" even when the execution mode is LIVE. Your own screenshots
  show exactly this contradiction. This is a §10 UI-honesty violation shipping today.
- `AccountSummary.tsx:435-454` — `getBrokerAccountsRaw()` runs on mount; its result
  populates only the dead selector.

**Change:**
- Delete `components/AccountSelectorBar.tsx`.
- In `AccountSummary.tsx`: remove the import, the `<AccountSelectorBar>` render
  (~L618), the `accounts` / `accountsLoaded` / `activeAccountId` state (L229-231),
  and the `useEffect` at L435-454. Remove the now-unused `getBrokerAccountsRaw`
  import if nothing else uses it (**verify first**).

**Hook-order caution:** the comment at L433-434 warns that effect must run *before*
the `!mounted` early return or React error #310 fires. We are deleting the effect
entirely, not moving it, so ordering is unaffected — but do not "tidy" any other
hook while in there.

**Not removed:** broker account management in Settings → Broker Routing, which is
the real owner. The rail's Execution Status already shows genuine broker state.

---

## 2. #2 — Move the timeframe selector out of the top row

Today at `page.tsx:364-379`, inside `navSummary`.

**This is not a cosmetic control.** Changing it calls `startEngine` with a new
`timeframe_minutes`, which **restarts the engine** (`page.tsx:229-247`), and it is
blocked while trades are active. A destructive control sitting as a plain dropdown
in the header is a mis-affordance independent of the space it uses.

**Change:** move the selector into `StrategySettingsModal` → existing `inputs` tab
(`StrategySettingsModal.tsx:632`). The handler `handleTimeframeChange` moves with
it unchanged — same `alert` guards, same `confirm`, same `startEngine` call.

**Replacement in the header:** a **read-only** `3m` text chip, no `<select>`, no
click target, tooltip "Timeframe — change in Strategy Settings". You keep the
at-a-glance fact; you lose the accidental-restart surface.

Open question for you: modal, or the rail instead? Modal is my recommendation
(destructive controls belong behind a deliberate step). Rail keeps it one click
away. **Say which before I build.**

---

## 3. #4 — URL-routed dashboard views  ← the only Class B item

**Today:** `activeTab` is `useState` in `page.tsx:105`. Charts / AI / Validation are
not routes. `/trades:93` and `/backtest:267` render bare `<MainLayout>`, so they get
no `headerNav` and no `headerSummary` — tabs, NIFTY, BankNifty, VIX and the engine
badge all vanish.

**Change:**
1. Extract the tab strip from `page.tsx:257-306` into
   `components/layout/HeaderTabs.tsx`. Tabs become `<a href>`: `/` , `/?view=charts`,
   `/?view=ai`, `/trades`, `/?view=validation`. Active state derives from
   `usePathname()` + `useSearchParams()`.
2. `page.tsx`: initialise `activeTab` from the `view` search param, defaulting to
   `dashboard`. Keep the existing `tk:open-validation` listener working — it must
   still switch to validation (it can push the param or set state; **state is
   simpler and I will keep state as the in-page mechanism**, with the URL only as
   the initial source and as what the links write).
3. `MainLayout`: render `<HeaderTabs>` by default so every page gets it, with the
   `headerNav` prop retained as an override.
4. Pass `headerSummary` (NIFTY/BankNifty/VIX/engine badge/TF chip) to `/trades` and
   `/backtest` so market context is consistent.

**Risks specific to this item:**
- `useSearchParams()` in the Next.js App Router requires a `<Suspense>` boundary or
  the page opts into dynamic rendering. If the build complains, wrap the consumer.
  **This is the most likely thing to break the build** — flagging it now.
- `headerSummary` on `/trades` and `/backtest` means those pages begin subscribing
  to the quotes/status providers. That is **not** a new poll — the providers are
  singletons with subscriber counts — but those pages will now hold subscriptions
  they did not before. Verify request cadence is unchanged in the Network tab.
- Deep-linking `/?view=validation` becomes possible. Harmless, arguably a win.

---

## 4. #5 — Sidebar → icon rail, delete the mock identity card

**Delete (all verifiably fake):**
- `Sidebar.tsx:179-253` user card — "Yuvraj", "Premium User", "Today 9:15 AM" are
  string literals; `accounts` at L52-56 hardcodes `TD2024001/2/3`, "Main Account",
  "Demo Account"; `+ Add New Account` fires `alert('Add new account coming soon!')`.
- `selectedAccount` / `setSelectedAccount`, `showAccountSwitcher` state.
- `killSwitchActive`, `setKillSwitchActive`, `showKillSwitchConfirm`,
  `handleKillSwitch`, `confirmKillSwitch` — **already dead**: `confirmKillSwitch` is
  never called, so `killSwitchActive` can never be true, so the card's Status was
  permanently "ACTIVE". Lint already flags `handleKillSwitch` as unused. Deleting
  the card removes the only reader, so all of this goes.

**Keep:** the KILL SWITCH button itself (`L256-268`) — it is already `disabled`
with an honest "Future control" tooltip, which is exactly what §10 requires. It
becomes the top icon in the rail, still disabled, tooltip intact.

**Rail behaviour:**
- Collapsed `w-14` (56px) icon strip, **always visible** — never fully hidden.
- Expand to `w-56` on hover, or pin open by clicking the ⋮ toggle.
- Pinned/collapsed preference persists in `localStorage` (`tk:sidebarPinned`).
- Expanded state **overlays** content rather than reflowing it, so no 224px jump.
- `MainLayout.tsx:92` `lg:pl-56` → `lg:pl-14`, giving the tables 182px.
- Every nav item keeps its exact `href` / `onClick`. Icon-only items get
  `title` + `aria-label`.

**Note:** the sidebar's inline AI chat (`L362+`) is mock/random with a Preview
disclaimer. It stays as-is — out of scope, and it is honestly labelled.

---

## 5. #3 — Engine status colours

`page.tsx:326-359` badge, and the rail toggle from round 1.

| State | Now | After |
|---|---|---|
| Running (PAPER) | green `● PAPER · Live Data` | green `● ON · PAPER` — unchanged hue |
| Running (LIVE) | red `● LIVE` | **unchanged** — LIVE stays red, it is the loudest fact |
| Stopped | grey `■ STOPPED` | **muted red** `■ OFF`, no pulse |
| Invariant breach | red `● HALTED` | **saturated red + pulse**, keeps the word HALTED |
| Warming | amber | unchanged |
| Market closed | blue | unchanged |

The `■` vs `●` glyph difference is deliberate and carries the distinction even for
a red-green colour-blind reader. The CLAUDE.md rule — never show `● HALTED` for an
intentional stop — is preserved: STOPPED keeps `■` and never pulses.

---

## 6. Files changed — 8 files

| File | Item | Class |
|---|---|---|
| `components/AccountSelectorBar.tsx` | #1 | delete |
| `components/AccountSummary.tsx` | #1 | A |
| `app/page.tsx` | #2 #3 #4 | B |
| `components/StrategySettingsModal.tsx` | #2 | A |
| `components/layout/HeaderTabs.tsx` | #4 | new |
| `components/layout/MainLayout.tsx` | #4 #5 | A |
| `components/layout/Sidebar.tsx` | #5 | A |
| `app/trades/page.tsx`, `app/backtest/page.tsx` | #4 | A |

---

## 7. Regression risk register

| # | Risk | Likelihood | Mitigation |
|---|---|---|---|
| R1 | `useSearchParams` breaks the production build (Suspense/dynamic) | **Medium** | Build locally before commit. Wrap in `<Suspense>` if it complains. |
| R2 | Removing the AccountSummary effect shifts hook order → React #310 | Low | We delete, never reorder. Verify no other hook moves. |
| R3 | Rail overlay covers table content on narrow screens | Medium | Overlay only ≥lg; below lg keeps today's off-canvas drawer. |
| R4 | `lg:pl-14` mismatches rail width, content clipped or gapped | Medium | Single source: one Tailwind width constant used by both. |
| R5 | Muted red OFF read as an error at a glance | Low | `■` glyph + no pulse + no border, vs HALTED's pulse + border. |
| R6 | TF chip becomes read-only and you can't find the control | Medium | Tooltip names the exact location; Strategy Settings opens on `inputs`. |
| R7 | `/trades` + `/backtest` now subscribe to market providers | Low | Providers are ref-counted singletons. Verify Network cadence unchanged. |
| R8 | Deleting `killSwitchActive` also deletes the Status display | **Intended** | Status was permanently "ACTIVE" — a constant, not a signal. |

---

## 8. Verification

1. `npx tsc --noEmit` → clean
2. `npm run lint` → no new findings vs `local-ui-layout-1` baseline (expect the
   `handleKillSwitch` unused-var warning to **disappear**)
3. **`bash start-all.sh --rebuild` — run locally.** Round 1 could not be built in
   the sandbox (no npm registry egress for the linux SWC binary); the same limit
   applies here, and R1 makes an actual build more important this round, not less.
4. Network tab: `/api/v1/broker/accounts` gone; every other endpoint identical in
   cadence and count — including on `/trades` and `/backtest`.
5. Click every nav item from all three routes; confirm each lands where its old
   `href`/`onClick` did.
6. Visual: 1280 / 1440 / 1920 and 390 / 768 / 1023px. Rail collapsed and pinned.
7. Confirm `■ OFF` and `● HALTED` are distinguishable side by side.

---

## 9. Open items — answer before implementation

1. **Timeframe destination**: Strategy Settings modal (my recommendation), or the
   right rail?
2. **Rail hover-expand**: is hover-to-expand wanted, or pin-only? Hover can feel
   twitchy when you're moving the cursor toward the strike table.
3. **KILL SWITCH in a 56px rail**: icon-only with tooltip, or should the rail
   auto-expand a labelled kill-switch row given it's a safety control?
