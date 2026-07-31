'use client'

import React, { Suspense, useState, useEffect, useSyncExternalStore } from "react";
import Navbar from "./Navbar";
import Sidebar from "./Sidebar";
import HeaderTabs from "./HeaderTabs";
import HeaderMarketSummary from "./HeaderMarketSummary";
import TradingSettingsModal from "../TradingSettingsModal";
import StrategySettingsModal from "../StrategySettingsModal";

type Props = {
  children: React.ReactNode;
  // Optional header slots rendered inside the top Navbar.
  //
  // `headerNav` now DEFAULTS to the shared HeaderTabs, so every page keeps the
  // same tab strip. Previously only the dashboard passed it, which is why /trades
  // and /backtest lost the tabs entirely. The dashboard still overrides it to pass
  // its live activeView for instant highlighting.
  headerNav?: React.ReactNode;
  headerSummary?: React.ReactNode;
};

/**
 * Sidebar pin preference, modelled as an external store.
 *
 * localStorage IS an external system, so useSyncExternalStore is the correct
 * primitive: it gives a server snapshot (always collapsed) that is distinct from
 * the client snapshot, which avoids both a hydration mismatch AND the cascading
 * re-render that a read-in-useEffect + setState would cause.
 */
const PIN_KEY = 'tk:sidebarPinned';
const pinListeners = new Set<() => void>();

const pinStore = {
  subscribe(cb: () => void) {
    pinListeners.add(cb);
    // Keep multiple tabs in agreement.
    window.addEventListener('storage', cb);
    return () => { pinListeners.delete(cb); window.removeEventListener('storage', cb); };
  },
  getSnapshot(): boolean {
    try { return localStorage.getItem(PIN_KEY) === '1'; } catch { return false; }
  },
  // Server has no localStorage — always render the collapsed rail.
  getServerSnapshot(): boolean { return false; },
  toggle(current: boolean) {
    try { localStorage.setItem(PIN_KEY, current ? '0' : '1'); } catch { /* storage disabled */ }
    pinListeners.forEach((cb) => cb());
  },
};

const MainLayout: React.FC<Props> = ({ children, headerNav, headerSummary }) => {
  const [isSettingsOpen, setIsSettingsOpen] = useState(false);
  const [isStrategyOpen, setIsStrategyOpen] = useState(false);
  const [isMobileMenuOpen, setIsMobileMenuOpen] = useState(false);
  // Desktop sidebar PIN state — not visibility. The rail is always on screen at
  // 56px on lg+; this only decides whether it is expanded to 224px with labels.
  // Defaults to collapsed so the workspace is wide out of the box.
  const isSidebarVisible = useSyncExternalStore(
    pinStore.subscribe, pinStore.getSnapshot, pinStore.getServerSnapshot,
  );
  const toggleSidebarPin = () => pinStore.toggle(isSidebarVisible);

  // The `tradingUser` localStorage identity, LoginModal mount and Navbar avatar
  // dropdown were removed as dead product surface: the header Sign In button was
  // the only entry point, `tradingUser` was read nowhere outside this file, and
  // nothing downstream gated on it. The AI Trading Assistant it also fronted has
  // an independent mount in Sidebar.tsx, so no capability was lost. Broker
  // authentication is unrelated and untouched — that is Fyers/Zerodha OAuth via
  // AuthProvider and /auth/status, not this.

  // Phase 3: when the Broker Routing readiness gate links to the Validation tab's
  // recovery action, close this settings modal so the tab underneath is visible.
  // The page component handles the actual tab switch on the same event.
  useEffect(() => {
    const close = () => setIsSettingsOpen(false);
    window.addEventListener('tk:open-validation', close);
    return () => window.removeEventListener('tk:open-validation', close);
  }, []);

  return (
    <div className="min-h-screen bg-zinc-900">
      <Navbar
        onSettingsClick={() => setIsSettingsOpen(true)}
        onMobileMenuToggle={() => setIsMobileMenuOpen(!isMobileMenuOpen)}
        isMobileMenuOpen={isMobileMenuOpen}
        isSidebarVisible={isSidebarVisible}
        onSidebarToggle={toggleSidebarPin}
        headerNav={headerNav ?? (
          // HeaderTabs reads useSearchParams, so it needs its own Suspense
          // boundary for pages that are otherwise statically prerendered.
          <Suspense fallback={null}><HeaderTabs /></Suspense>
        )}
        headerSummary={headerSummary ?? <HeaderMarketSummary />}
      />

      <div className="flex">
        <Sidebar
          isMobileMenuOpen={isMobileMenuOpen}
          isSidebarVisible={isSidebarVisible}
          onSettingsClick={() => setIsSettingsOpen(true)}
          onTradingClick={() => setIsStrategyOpen(true)}
          onExpand={() => {
            if (!isSidebarVisible) toggleSidebarPin();
          }}
          onClose={() => setIsMobileMenuOpen(false)}
        />

        {/* Main Content.

            `lg:pl-14` is CONSTANT and must stay in lockstep with the Sidebar's
            collapsed `lg:w-14`. The reserve never changes, so pinning the rail
            open overlays the content instead of reflowing it — that is what
            removes the 224px jump the old show/hide toggle caused. Do not make
            this padding conditional on isSidebarVisible again. */}
        {/* Navbar is h-14 (56px) everywhere, plus an h-10 (40px) tabs row at lg+.
            pt must track that total: 56px below lg, 96px (pt-24) at lg+. If you
            change the navbar row heights, change these three offsets together —
            here, Sidebar's `top-*`, and the dashboard rail's sticky `top-*`. */}
        <main className="flex-1 pt-14 lg:pt-24 min-h-screen bg-zinc-50 lg:pl-14">
          <div className="w-full px-1">
            {children}
          </div>
        </main>
      </div>

      {/* Mobile Menu Overlay */}
      {isMobileMenuOpen && (
        <div 
          className="fixed inset-0 bg-black bg-opacity-50 z-40 lg:hidden"
          onClick={() => setIsMobileMenuOpen(false)}
        />
      )}

      {/* Trading Settings Modal */}
      <TradingSettingsModal 
        isOpen={isSettingsOpen}
        onClose={() => setIsSettingsOpen(false)}
      />

      {/* Strategy Settings Modal — opens on the Inputs tab by default */}
      <StrategySettingsModal
        isOpen={isStrategyOpen}
        onClose={() => setIsStrategyOpen(false)}
        defaultTab="inputs"
      />
    </div>
  );
};

export default MainLayout;
