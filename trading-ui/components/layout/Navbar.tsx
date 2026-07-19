'use client'

import React, { useState } from "react";
import { Menu, Settings, X, User, MoreVertical } from "lucide-react";
import AITradingChat from '../AITradingChat';
import { useAuth } from "@/providers/AuthProvider";
import { useIndexQuotes } from "@/providers/MarketProvider";
import { useExecutionMode } from "@/providers/StrategyProvider";

interface User {
  id: number;
  firstName: string;
  lastName: string;
  email: string;
  plan: string;
  avatar?: string;
}

interface NavbarProps {
  onSettingsClick: () => void;
  onMobileMenuToggle: () => void;
  isMobileMenuOpen: boolean;
  isSidebarVisible: boolean;
  onSidebarToggle: () => void;
  user?: User;
  onLogin: () => void;
  onLogout: () => void;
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
  user,
  onLogin,
  onLogout,
  headerNav,
  headerSummary
}) => {
  const [showUserDropdown, setShowUserDropdown] = useState(false);
  const [showAIChat, setShowAIChat] = useState(false);

  // Phase 3: this component polled /auth/status, /market/index-quotes and
  // /live/execution-mode itself — the same three facts page.tsx and others were
  // polling in parallel. It now consumes the domain providers, which own the
  // single poll for each. Rendering is unchanged; only the data source moved.
  const { connected, broker } = useAuth();
  const quotes = useIndexQuotes();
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

  // Execution mode — authoritative from this environment's backend only. Never read
  // from localStorage: that would let one environment's UI preference bleed into another.
  const tradingMode: 'paper' | 'live' =
    execMode?.selectedMode === 'LIVE' ? 'live' : 'paper';
  const emergencyStop = (execMode as { emergencyStop?: boolean } | null)?.emergencyStop === true;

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
            title={isSidebarVisible ? 'Hide Sidebar' : 'Show Sidebar'}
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
            {niftyPrice ? (
              <>
                <span className="font-semibold" style={{ color: 'var(--text-hi)', fontFamily: 'JetBrains Mono, monospace' }}>
                  {niftyPrice.toLocaleString('en-IN')}
                </span>
                {niftyLocked && lastSpotDate ? (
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
            )}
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

          {/* User Profile or Login */}
          {user ? (
            <div className="relative">
              <button
                onClick={() => setShowUserDropdown(!showUserDropdown)}
                className="flex items-center space-x-2 p-2 rounded-lg transition-colors"
                style={{ color: 'var(--text)' }}
              >
                <div className="w-7 h-7 rounded-full flex items-center justify-center" style={{ background: 'var(--accent)' }}>
                  <span className="text-white font-semibold text-xs">
                    {user.firstName[0]}{user.lastName[0]}
                  </span>
                </div>
                <div className="hidden sm:block text-left">
                  <div className="text-sm font-medium" style={{ color: 'var(--text-hi)' }}>
                    {user.firstName} {user.lastName}
                  </div>
                  <div className="text-xs" style={{ color: 'var(--text-mid)' }}>{user.plan} Plan</div>
                </div>
              </button>

              {/* User Dropdown */}
              {showUserDropdown && (
                <>
                  <div className="absolute right-0 mt-2 w-56 rounded-lg shadow-lg py-2 z-50" style={{ background: 'var(--bg-2)', border: '1px solid var(--line)' }}>
                    <div className="px-4 py-3" style={{ borderBottom: '1px solid var(--line-soft)' }}>
                      <div className="text-sm font-medium" style={{ color: 'var(--text-hi)' }}>{user.firstName} {user.lastName}</div>
                      <div className="text-sm" style={{ color: 'var(--text-mid)' }}>{user.email}</div>
                    </div>

                    <button
                      onClick={() => {
                        setShowUserDropdown(false);
                        onSettingsClick();
                      }}
                      className="w-full text-left px-4 py-2 text-sm flex items-center transition-colors"
                      style={{ color: 'var(--text)' }}
                    >
                      <Settings size={16} className="mr-3" />
                      Trading Settings
                    </button>

                    <button
                      onClick={() => {
                        setShowUserDropdown(false);
                        setShowAIChat(true);
                      }}
                      className="w-full text-left px-4 py-2 text-sm flex items-center transition-colors"
                      style={{ color: 'var(--text)' }}
                    >
                      🤖
                      <span className="ml-3">AI Trading Assistant</span>
                    </button>

                    <button
                      onClick={() => {
                        setShowUserDropdown(false);
                      }}
                      className="w-full text-left px-4 py-2 text-sm flex items-center transition-colors"
                      style={{ color: 'var(--text)' }}
                    >
                      <User size={16} className="mr-3" />
                      Your Profile
                    </button>

                    <div className="mt-2 pt-2" style={{ borderTop: '1px solid var(--line-soft)' }}>
                      <button
                        onClick={() => {
                          setShowUserDropdown(false);
                          onLogout();
                        }}
                        className="w-full text-left px-4 py-2 text-sm flex items-center transition-colors"
                        style={{ color: 'var(--bear)' }}
                      >
                        <svg className="w-4 h-4 mr-3" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                          <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M17 16l4-4m0 0l-4-4m4 4H7m6 4v1a3 3 0 01-3 3H6a3 3 0 01-3-3V7a3 3 0 013-3h4a3 3 0 013 3v1" />
                        </svg>
                        Sign Out
                      </button>
                    </div>
                  </div>

                  {/* Click outside to close dropdown */}
                  <div
                    className="fixed inset-0 z-40"
                    onClick={() => setShowUserDropdown(false)}
                  />
                </>
              )}
            </div>
          ) : (
            <button
              onClick={onLogin}
              className="px-4 py-2 text-white text-sm font-medium rounded-lg transition-colors"
              style={{ background: 'var(--accent)' }}
            >
              Sign In
            </button>
          )}
        </div>
      </div>

      {/* AI Trading Chat Modal */}
      <AITradingChat 
        isOpen={showAIChat}
        onClose={() => setShowAIChat(false)}
        currentData={{
          nifty: 25850,
          vix: 12.5
        }}
      />
    </header>
  );
};

export default Navbar;
