'use client'

import React from "react";
import { Menu, Settings, X } from "lucide-react";
import { useExecutionMode } from "@/providers/StrategyProvider";

interface NavbarProps {
  onSettingsClick: () => void;
  onMobileMenuToggle: () => void;
  isMobileMenuOpen: boolean;
  isSidebarVisible: boolean;
  onSidebarToggle: () => void;
  // Optional header slots: view tabs (own row) and the market/status chip row.
  headerNav?: React.ReactNode;
  headerSummary?: React.ReactNode;
}

/**
 * Navbar — two rows.
 *
 *   Row 1 (h-14): [☰] [logo] [E-STOP?]  …chip row…  [⚙]
 *   Row 2 (h-10, lg+): view tabs, centred
 *
 * Why two rows: the tabs and the chip row were previously competing for the same
 * 56px strip. Around 1100–1280px they collided and flex-wrap pushed content onto
 * a second line — the navbar "splitting in two". Giving tabs their own row makes
 * that impossible by construction rather than by tuning breakpoints.
 *
 * ONE hamburger, not two. It was [☰ mobile drawer] + [⋮ desktop pin] side by side,
 * which asked the user to learn which icon did what. Same button now: below lg it
 * opens the drawer, at lg+ it pins the icon rail. Both are "show me the sidebar".
 *
 * NIFTY moved out of here into HeaderMarketSummary so all market chips live in one
 * component and cannot disagree about styling or breakpoints.
 */
const Navbar: React.FC<NavbarProps> = ({
  onSettingsClick,
  onMobileMenuToggle,
  isMobileMenuOpen,
  isSidebarVisible,
  onSidebarToggle,
  headerNav,
  headerSummary,
}) => {
  const execMode = useExecutionMode();
  const emergencyStop = (execMode as { emergencyStop?: boolean } | null)?.emergencyStop === true;

  return (
    <header className="fixed top-0 left-0 right-0 z-50 topbar-dark">

      {/* ── Row 1 ─────────────────────────────────────────────────────────── */}
      <div className="h-14 px-3 sm:px-4 flex items-center gap-3">

        {/* Left: one sidebar control + brand. shrink-0 so the chip row can never
            squeeze the brand into an ellipsis. */}
        <div className="flex items-center gap-2 sm:gap-3 shrink-0">
          <button
            onClick={() => {
              // Below lg the drawer is the sidebar; at lg+ the rail is always on
              // screen and this pins it open. One affordance, two contexts.
              if (window.innerWidth < 1024) onMobileMenuToggle();
              else onSidebarToggle();
            }}
            className="p-2 -ml-1 rounded-md transition-colors hover:bg-white/5"
            style={{ color: 'var(--text-mid)' }}
            aria-label="Toggle sidebar"
            title={
              typeof window !== 'undefined' && window.innerWidth < 1024
                ? 'Menu'
                : isSidebarVisible ? 'Collapse sidebar to icons' : 'Pin sidebar open'
            }
          >
            {isMobileMenuOpen ? <X size={20} /> : <Menu size={20} />}
          </button>

          <div className="flex items-center gap-2">
            <div
              className="w-8 h-8 rounded-lg flex items-center justify-center shrink-0"
              style={{ background: 'var(--accent)' }}
            >
              <span className="text-white font-bold text-sm">T</span>
            </div>
            {/* Wordmark is the one thing worth sacrificing on a small phone. */}
            <span
              className="hidden sm:inline text-base font-semibold"
              style={{ color: 'var(--text-hi)' }}
            >
              TradeKit
            </span>
          </div>

          {/* Engaged emergency stop must be visible on EVERY viewport — it lives
              in the always-rendered cluster and is never responsive-hidden. */}
          {emergencyStop && (
            <div
              className="px-2 py-1 rounded-full text-[10px] font-bold uppercase tracking-wide
                         bg-red-900/70 border border-red-500 text-red-200 animate-pulse whitespace-nowrap"
              title="Emergency Stop is ENGAGED — new entries are frozen in PAPER and LIVE (strategy, market-open and manual). Open positions can still be exited. Disengage from the engine panel."
            >
              ⛔ E-STOP
            </div>
          )}
        </div>

        {/* Centre: the chip row. min-w-0 + overflow-x-auto is the safety net —
            if a width we did not anticipate still overflows, the row scrolls
            horizontally instead of wrapping and growing the navbar taller. */}
        {headerSummary && (
          <div className="flex-1 min-w-0 flex items-center gap-2 overflow-x-auto no-scrollbar">
            {headerSummary}
          </div>
        )}

        {/* Right */}
        <button
          onClick={onSettingsClick}
          className="p-2 -mr-1 rounded-md transition-colors hover:bg-white/5 shrink-0"
          style={{ color: 'var(--text-mid)' }}
          title="Trading Settings"
          aria-label="Trading Settings"
        >
          <Settings size={18} />
        </button>
      </div>

      {/* ── Row 2: view tabs ──────────────────────────────────────────────── */}
      {/* lg+ only. Below that the same destinations are in the sidebar drawer,
          so nothing is unreachable on a phone. */}
      {headerNav && (
        <div
          className="hidden lg:flex h-10 items-center justify-center border-t"
          style={{ borderColor: 'var(--line)' }}
        >
          {headerNav}
        </div>
      )}
    </header>
  );
};

export default Navbar;
