# PLAN: Surface the hidden Risk Limits page in navigation

**Rank: 4 of 5.** The LIVE risk-limits UI (Daily MTM Limit, Daily Loss Limit, Max Open Orders,
Max Lots Per Order) exists at `/settings` and its full backend chain works
(GET/PUT `/api/v1/live/risk-config` → `live_risk_config.json` → readiness + submit-boundary
enforcement), but **zero navigation reaches it** — the operator must type the URL by hand
(LIVE-11A audit FINDING 1, re-verified 2026-07-12: no `/settings` href anywhere in
`trading-ui/components/layout/` or `TradingSettingsModal.tsx`).

**Class: A** (display-only nav addition). Route: Code → Test. No approval gate.

---

## Goal

Add a "Risk Limits" navigation item (desktop + mobile) that routes to the existing `/settings`
page. Change nothing else about navigation, and nothing on the `/settings` page itself.

## Files to touch

1. `trading-ui/components/layout/Sidebar.tsx` — the only file that must change.
2. (Verify-only, no edits) `trading-ui/app/settings/page.tsx` — confirm it still loads and
   saves against the current backend.

## Current structure (verified)

- `Sidebar.tsx:5` already imports `ShieldX` from `lucide-react` — use it; add no new imports
  unless ShieldX is used elsewhere and unavailable.
- `Sidebar.tsx:150` — `menuItems` array; items are `{ name, icon, href, action }`;
  `href` items render as `<Link>` (map at line ~272) with active-state
  `pathname === href` via `navClass()` (line ~166); `action` items call `handleMenuClick(action)`.
- Line ~309 — a separate mobile "Settings" button opens `TradingSettingsModal` via
  `onSettingsClick`. **This is a different feature (broker/chart/trading settings modal), not
  the risk page. Leave it untouched.**

## Step-by-step

1. In `menuItems` (line ~150), insert after the "Trade Settings" entry:
   ```ts
   { name: "Risk Limits", icon: ShieldX, href: "/settings", action: undefined },
   ```
2. Check how existing `href` items (e.g. Dashboard `href: "/"`, Backtest Lab `href: "/backtest"`)
   close the mobile menu on navigate — if their `<Link>` has an `onClick` that closes the menu
   (or they're wrapped in `handleMenuClick`), the new item inherits the same treatment via the
   shared map at line ~272. Do not build a special case; the map must render it identically.
3. Run `cd trading-ui && npx tsc --noEmit && npm run lint`.
4. Manual verification with the app running (`bash start-all.sh --rebuild`):
   - Desktop: sidebar shows "Risk Limits" with the ShieldX icon → click → `/settings` renders
     the risk form → the item shows the active highlight while on `/settings`.
   - Mobile viewport (< 768px): open the hamburger menu → "Risk Limits" visible → tapping it
     navigates AND closes the menu.
   - On `/settings`: values load (GET `/api/v1/live/risk-config` returns 200 in the network
     tab), edit one field, Save, reload — value persists (PUT round-trip works).

## Edge cases a weaker model would miss

- **Do not rename or remove the existing "Settings" modal entry** to avoid "two settings"
  confusion — UI honesty rule: never remove existing UI elements. Two distinct names
  ("Settings" = modal, "Risk Limits" = page) is the resolution, not deletion.
- Active-state check is `pathname === href` — `/settings` works with strict equality; do not
  switch to `startsWith` (it would falsely highlight for any future `/settings/...` subroute
  and change behavior of the `/` Dashboard item).
- The sidebar renders in both a desktop persistent variant and a mobile drawer from the same
  component — verify the new item appears in **both** render paths (some items at lines
  300-330 are mobile-only blocks added outside `menuItems`; the new item must go in
  `menuItems`, not copied into the mobile-only block).
- `/settings` is a full Next.js page with its own header — no modal state (`onSettingsClick`)
  is involved; do not wire the new item to any callback.
- If the risk form fails to load (risk-config endpoint 4xx because of the API-auth middleware),
  that is a pre-existing backend/auth issue — report it, do not add frontend fallbacks or mock
  values (Architecture Law #4 / UI honesty).
- After the change, rebuild is required for the user to see it: `bash start-all.sh --rebuild`.

## Acceptance criteria

- [ ] `grep -n "Risk Limits" trading-ui/components/layout/Sidebar.tsx` → exactly one
      menuItems entry; diff touches only Sidebar.tsx.
- [ ] `npx tsc --noEmit` and `npm run lint` clean.
- [ ] Desktop + mobile navigation to `/settings` works; mobile menu closes on tap; active
      highlight correct on `/settings` and unchanged for all other items.
- [ ] Risk form load + save round-trip verified in the browser (one field edited, persisted
      across reload).
- [ ] Existing "Settings" (modal) and "Trade Settings" entries behave exactly as before.
