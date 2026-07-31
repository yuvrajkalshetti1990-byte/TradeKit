'use client'

import React from "react";
import { Menu, Settings, X, MoreVertical } from "lucide-react";
import { useAuth } from "@/providers/AuthProvider";
import { useIndexQuotes, useMarketSession } from "@/providers/MarketProvider";
import { useExecutionMode } from "@/providers/StrategyProvider";

interface NavbarProps {
  onSettingsClick: () => void;
  onMobileMenuToggle: () => void;
  isMobileMenuOpen: boolean;
  isSidebarVisible: boolean;
  onSidebarToggle: () => void;
  // Optional dashboard slots: view tabs rendered next to the TradeKit title, and
  // extra market/engine summary items appended after NIFTY in the center pill.
  headerNav?: React.ReactNode;
  headerSummary?: React.ReactNode;
}

const Navbar: React.FC<NavbarProps> = ({
  onSettingsClick,
  onMobileMenuToggle,
  isMobileMenuOpen,
  isSidebarVisible,
  onSidebarToggle,
  headerNav,
  headerSummary
}) => {
  // Phase 3: this component polled /auth/status, /market/index-quotes and
  // /live/execution-mode itself — the same three facts page.tsx and others were
  // polling in parallel. It now consumes the domain providers, which own the
  // single poll for each. Rendering is unchanged; only the data source moved.
  const { connected, broker } = useAuth();
  const quotes = useIndexQuotes();
  const session = useMarketSession();
  const execMode = useExecutionMode();

  // NIFTY from the read-only market-quotes endpoint. Independent of the engine and
  // the 09:15 boundary, so the header updates from pre-open (09:00) onward.
  // `fresh` (last-traded age <= 900s) decides live vs locked/closed display; a stale
  // quote is shown with its quote date rather than as live.
  const nifty = (quotes?.nifty ?? null) as {
    ltp?: number | null; fresh?: boolean; changePercent?: number | null; quoteTime?: string | null;
  } | null;
  const niftyPrice = nifty?.ltp ?? null;
  const niftyLocked = niftyPrice != null && nifty?.fresh !== true;
  const niftyChange = niftyPrice != null && nifty?.fresh === true ? (nifty.changePercent ?? null) : null;
  const lastSpotDate = niftyLocked && nifty?.quoteTime ? nifty.quoteTime.slice(0, 10) : null;

  // Pre-open honesty fix. `fresh` is a 900s last-trade age test, so between 09:00
  // and 09:15 IST — when the index legitimately has no trades — a locked quote was
  // labelled "(closed)", which is wrong: the market is in pre-open. The session
  // state is BACKEND-OWNED (market_quotes_routes.py → data.session.sessionState);
  // the UI never infers it from the wall clock, which would lie on holidays and
  // after hours. Missing/UNKNOWN session => falls through to the previous
  // "(closed)" / quote-date behavior unchanged (fail to the honest old string).
  const inPreOpen = niftyLocked && (session?.sessionState ?? '').startsWith('PRE_OPEN');

  // Execution mode — authoritative from this environment's backend only. Never read
  // from localStorage: that would let one environment's UI preference bleed into another.
  const tradingMode: 'paper' | 'live' =
    execMode?.selectedMode === 'LIVE' ? 'live' : 'paper';
  const emergencyStop = (execMode as { emergencyStop?: boolean } | null)?.emergencyStop === true;

  // Single NIFTY renderer, shared by the desktop pill and the sub-md mobile chip
  // so the two can never disagree about price, state or colour.
  const niftyValue = niftyPrice ? (
    <>
      <span className="font-semibold" style={{ color: 'var(--text-hi)', fontFamily: 'JetBrains Mono, monospace' }}>
        {niftyPrice.toLocaleString('en-IN')}
      </span>
      {inPreOpen ? (
        <span className="ml-1" style={{ color: 'var(--amber)' }}>pre-open</span>
      ) : niftyLocked && lastSpotDate ? (
        <span className="ml-1" style={{ color: 'var(--text-mid)' }}>
          ({new Date(lastSpotDate + 'T00:00:00').toLocaleDateString('en-GB', { day: 'numeric', month: 'short' })})
        </span>
      ) : niftyLocked ? (
        <span className="ml-1" style={{ color: 'var(--text-mid)' }}>(closed)</span>
      ) : niftyChange !== null ? (
        <span className="ml-1" style={{ color: niftyChange >= 0 ? 'var(--bull)' : 'var(--bear)' }}>
          ({niftyChange >= 0 ? '+' : ''}{niftyChange}%)
        </span>
      ) : null}
    </>
  ) : (
    <span style={{ color: 'var(--text-lo)' }}>--</span>
  );

  return (
    <header className="fixed top-0 left-0 right-0 h-14 z-50 topbar-dark">
      <div className="h-full px-4 flex items-center justify-between">

        {/* Left side - Logo and Brand */}
        <div className="flex items-center space-x-3">
          {/* Mobile menu toggle */}
          <button
            onClick={onMobileMenuToggle}
            className="lg:hidden p-2 rounded-md transition-colors"
            style={{ color: 'var(--text-mid)' }}
          >
            {isMobileMenuOpen ? <X size={20} /> : <Menu size={20} />}
          </button>

          {/* Desktop sidebar toggle - three dots */}
          <button
            onClick={onSidebarToggle}
            className="hidden lg:flex p-2 rounded-md transition-colors"
            style={{ color: 'var(--text-mid)' }}
            title={isSidebarVisible ? 'Collapse sidebar to icons' : 'Pin sidebar open'}
          >
            <MoreVertical size={20} />
          </button>

          <div className="flex items-center space-x-2">
            <div className="w-8 h-8 rounded-lg flex items-center justify-center" style={{ background: 'var(--accent)' }}>
              <span className="text-white font-bold text-sm">T</span>
            </div>
            <span className="text-lg font-semibold" style={{ color: 'var(--text-hi)' }}>TradeKit</span>
          </div>

          {/* P0 (audit H4): engaged emergency stop must be visible on EVERY viewport.
              Lives here (always-rendered left cluster), not in the md-hidden pill. */}
          {emergencyStop && (
            <div className="px-2 py-0.5 rounded text-[10px] font-bold uppercase bg-red-900/70 border border-red-500 text-red-200 animate-pulse"
                 title="Execution emergency stop is ENGAGED — no LIVE orders will be sent. Disengage from the engine panel.">
              ⛔ E-STOP
            </div>
          )}

          {/* Dashboard view tabs — rendered immediately after the TradeKit title */}
          {headerNav && (
            <div className="hidden lg:flex items-center">{headerNav}</div>
          )}

          {/* Mobile NIFTY chip. The centre market pill is `hidden md:flex`, so below
              768px the spot price disappeared entirely — note this is a DIFFERENT
              boundary from useIsMobile's 1024px tree switch, which is why 768–1023px
              looked fine while phones showed nothing. Lives in the always-rendered
              left cluster and is `md:hidden`, so exactly one NIFTY is on screen at
              any width. Same `niftyValue` node as the pill — same data, same poll,
              no new subscription — and it therefore inherits the pre-open label on
              every route that uses MainLayout, not just the dashboard. */}
          <div className="md:hidden flex items-center text-xs px-2 py-1 rounded-full whitespace-nowrap"
               style={{ background: 'var(--bg-3)', color: 'var(--text)' }}>
            <span style={{ color: 'var(--text-mid)' }}>NIFTY:&nbsp;</span>
            {niftyValue}
          </div>
        </div>

        {/* Center - Market Status */}
        <div className="hidden md:flex items-center space-x-3 text-xs px-4 py-1.5 rounded-full" style={{ background: 'var(--bg-3)', color: 'var(--text)' }}>
          <span style={{ color: 'var(--text-mid)' }}>{new Date().toLocaleDateString('en-GB')}</span>
          <span style={{ color: 'var(--line)' }}>|</span>
          <div className="flex items-center space-x-1">
            <div className="w-2 h-2 rounded-full" style={{ background: connected ? 'var(--bull)' : 'var(--bear)' }}></div>
            <span style={{ color: connected ? 'var(--bull)' : 'var(--bear)' }}>
              {connected ? (broker || 'Connected') : 'Disconnected'}
            </span>
          </div>
          <span style={{ color: 'var(--line)' }}>|</span>
          <div className={`px-2 py-0.5 rounded text-[10px] font-bold uppercase ${
            tradingMode === 'live' ? 'bg-red-900/50 border border-red-500/50' : 'border'
          }`} style={tradingMode === 'live' ? { color: 'var(--bear)' } : { color: 'var(--accent)', borderColor: 'var(--accent)' }}>
            {tradingMode}
          </div>
          <span style={{ color: 'var(--line)' }}>|</span>
          <div>
            <span style={{ color: 'var(--text-mid)' }}>NIFTY: </span>
            {niftyValue}
          </div>

          {/* Dashboard summary — BankNifty / VIX (kept adjacent to NIFTY), engine
              status and timeframe selector. Provided by the dashboard page. */}
          {headerSummary && (
            <>
              <span style={{ color: 'var(--line)' }}>|</span>
              {headerSummary}
            </>
          )}
        </div>

        {/* Right side - User & Actions */}
        <div className="flex items-center space-x-2">

          {/* Settings Button */}
          <button
            onClick={onSettingsClick}
            className="p-2 rounded-lg transition-colors"
            style={{ color: 'var(--text-mid)' }}
            title="Trading Settings"
          >
            <Settings size={18} />
          </button>
        </div>
      </div>
    </header>
  );
};

export default Navbar;
