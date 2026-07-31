'use client'

import React from 'react';
import { usePathname, useSearchParams } from 'next/navigation';

/**
 * HeaderTabs — the single view-tab strip, shared by every page.
 *
 * Previously these tabs lived inline in app/page.tsx and were driven by local
 * `activeTab` state, so they existed ONLY on the dashboard: /trades and /backtest
 * rendered a bare <MainLayout> and lost the tabs (and the market summary) entirely.
 *
 * The dashboard's Charts / AI / Validation views are now addressable as `?view=`
 * on `/`, which makes every tab a plain link that behaves identically from any
 * route. Side benefit: views are bookmarkable and the back button works.
 *
 * NOTE: `?view=` is the INITIAL source of truth for the dashboard's activeTab.
 * Once on the dashboard, in-page switching still uses React state (see page.tsx),
 * so the tk:open-validation event and tab clicks stay instant and do not depend on
 * the router. This is deliberate: routing every tab click would add a navigation
 * to a hot path for no user-visible gain.
 */
export type DashboardView = 'dashboard' | 'charts' | 'ai' | 'validation';

const TABS: { label: string; view: DashboardView | null; href: string; title?: string }[] = [
  { label: '📋 Dashboard', view: 'dashboard', href: '/' },
  { label: '📊 Charts', view: 'charts', href: '/?view=charts' },
  {
    label: '🤖 AI', view: 'ai', href: '/?view=ai',
    title: "AI Market Intelligence — advisory-only. Never auto-executed; the only action is a human clicking 'Use AI strikes', which posts through the existing manual strike-selection endpoint.",
  },
  {
    label: '🗂 Trades', view: null, href: '/trades',
    title: 'Trades — Pine P&L, active/history ledgers and full session history',
  },
  { label: '⚖️ Validation', view: 'validation', href: '/?view=validation' },
];

/**
 * `activeView` lets the dashboard override the URL-derived active state with its
 * live in-page state, so clicking a tab highlights instantly even though the URL
 * is what a fresh load reads. Other pages omit it and get pathname-based matching.
 */
export default function HeaderTabs({ activeView }: { activeView?: DashboardView }) {
  const pathname = usePathname();
  const searchParams = useSearchParams();

  const onDashboard = pathname === '/';
  const urlView = (searchParams.get('view') as DashboardView | null) ?? 'dashboard';
  const current: DashboardView | null = onDashboard ? (activeView ?? urlView) : null;

  const isActive = (t: (typeof TABS)[number]) =>
    t.view === null ? pathname === t.href : onDashboard && current === t.view;

  return (
    <div className="flex gap-1 bg-gray-800 rounded-lg p-1 ml-2">
      {TABS.map((t) => (
        <a
          key={t.href}
          href={t.href}
          title={t.title}
          className={`px-3 py-1 text-sm font-medium rounded-md transition-colors whitespace-nowrap ${
            isActive(t)
              ? 'bg-blue-600 text-white'
              : 'text-gray-300 hover:text-white hover:bg-gray-700'
          }`}
        >
          {t.label}
        </a>
      ))}
    </div>
  );
}
