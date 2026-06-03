'use client'

import React, { useState, useEffect } from "react";
import { Menu, Settings, X, User, MoreVertical } from "lucide-react";
import AITradingChat from '../AITradingChat';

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
}

const Navbar: React.FC<NavbarProps> = ({ 
  onSettingsClick, 
  onMobileMenuToggle, 
  isMobileMenuOpen,
  isSidebarVisible,
  onSidebarToggle,
  user,
  onLogin,
  onLogout
}) => {
  const [showUserDropdown, setShowUserDropdown] = useState(false);
  const [showAIChat, setShowAIChat] = useState(false);
  const [niftyPrice, setNiftyPrice] = useState<number | null>(null);
  const [niftyChange, setNiftyChange] = useState<number | null>(null);
  const [niftyLocked, setNiftyLocked] = useState(false);
  const [lastSpotDate, setLastSpotDate] = useState<string | null>(null);
  const [connected, setConnected] = useState(false);
  const [broker, setBroker] = useState<string | null>(null);
  const [tradingMode, setTradingMode] = useState<'paper' | 'live'>('paper');

  const isMarketOpen = (): boolean => {
    const now = new Date();
    const dayStr = now.toLocaleString('en-US', { timeZone: 'Asia/Kolkata', weekday: 'short' });
    if (dayStr === 'Sat' || dayStr === 'Sun') return false;
    const parts = new Intl.DateTimeFormat('en-US', {
      timeZone: 'Asia/Kolkata', hour: 'numeric', minute: 'numeric', hour12: false
    }).formatToParts(now);
    const h = parseInt(parts.find(p => p.type === 'hour')?.value ?? '0');
    const m = parseInt(parts.find(p => p.type === 'minute')?.value ?? '0');
    const mins = h * 60 + m;
    return mins >= 9 * 60 && mins <= 15 * 60 + 32;
  };

  useEffect(() => {
    const fetchNavData = async () => {
      try {
        // Auth status — single source of truth for connection + broker
        const statusRes = await fetch('/auth/status');
        const status = await statusRes.json();
        setConnected(status.connected ?? false);
        setBroker(status.broker);

        // NIFTY spot from engine snapshot (single source of truth — no separate polling).
        // Shows '--' when engine is down, which is correct: no engine = no live data.
        const snapRes = await fetch('/api/v1/strategy/table-snapshot?index=NIFTY');
        const snap = await snapRes.json();
        if (!isMarketOpen()) {
          setNiftyLocked(true);
          // Show persisted close price from last session when market is closed.
          if (snap.data?.niftySpot != null) {
            setNiftyPrice(snap.data.niftySpot);
            setLastSpotDate(snap.data.lastSpotDate ?? null);
          }
        } else {
          setNiftyLocked(false);
          setLastSpotDate(null);
          if (snap.status === 'success' && snap.data?.niftySpot != null) {
            setNiftyPrice(snap.data.niftySpot);
            setNiftyChange(snap.data.niftyChangePercent ?? null);
          } else {
            setNiftyPrice(null);
            setNiftyChange(null);
          }
        }

        // Load trading mode from localStorage (synced with modal)
        const savedSettings = localStorage.getItem('tradingSettings');
        if (savedSettings) {
          const settings = JSON.parse(savedSettings);
          setTradingMode(settings.tradingMode || 'paper');
        }
      } catch (error) {
        console.error('Error fetching nav data:', error);
        setConnected(false);
      }
    };

    fetchNavData();
    const interval = setInterval(fetchNavData, 5000);
    return () => clearInterval(interval);
  }, []);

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
            <span className="text-lg font-semibold" style={{ color: 'var(--text-hi)' }}>Trading Platform</span>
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
