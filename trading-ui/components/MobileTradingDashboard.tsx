'use client'

import React, { useState, useEffect } from "react";
import { useExecutionMode, useMtmSummary, useStrategyStatus } from '@/providers/StrategyProvider';
import { useSelectedIndex } from '@/providers/MarketProvider';
import StrikePricesTable from './StrikePricesTable';
import AccountSummary from './AccountSummary';
import OngoingTradesTable from './OngoingTradesTable';
import ValidationDashboard from './ValidationDashboard';
import SystemHealthPanel from './SystemHealthPanel';
import TradingChart from './TradingChart';
import AiIntelView from './ai-intel/AiIntelView';

const MobileTradingDashboard = () => {
  // Selected Mode is routing authority — read from the single /live/execution-mode
  // poller (StrategyProvider), never hardcoded (audit H3). null = not yet loaded.
  const execMode = useExecutionMode() as { selectedMode?: string } | null;
  // Phase E (audit #21/#22): mobile gains the Manual PAPER trades table and the
  // Validation surface — every P1/P2 capability reachable on a phone. Providers
  // are subscriber-gated, so the added tabs poll only while open.
  // 'ai' is present here as well as in the desktop page.tsx ON PURPOSE: page.tsx
  // mounts EITHER this tree or the desktop one (never both — that was the
  // double-mount bug), so a tab added only to page.tsx is invisible on a phone.
  // That is exactly what happened when the AI view shipped.
  const [activeTab, setActiveTab] = useState<'strikes' | 'account' | 'manual' | 'chart' | 'validation' | 'ai'>('strikes');
  const { selectedIndex } = useSelectedIndex();
  const strategyStatus = useStrategyStatus() as { engineRunning?: boolean } | null;
  const { mtm, refreshMtm } = useMtmSummary();
  const mtmManual = (mtm as { manual?: unknown } | null)?.manual ?? null;
  const [isFullscreen, setIsFullscreen] = useState(false);
  const [mounted, setMounted] = useState(false);

  useEffect(() => {
    setMounted(true);
  }, []);

  if (!mounted) {
    return null;
  }

  return (
    // Mounted only when useIsMobile() is true (page.tsx owns the mount switch) —
    // no `lg:hidden` guard needed; CSS-hiding is what caused the double-mount.
    <div>
      {/* Mobile Tab Navigation */}
      {/* flex-wrap + a per-button min width: with six tabs, a single non-wrapping
          row truncates labels on a ~375px phone. Wrapping to two rows keeps every
          tab VISIBLE and legible — deliberately not `overflow-x-auto`, which would
          push the last tab off-screen and reproduce the very bug this fixes. */}
      <div className="flex flex-wrap gap-1 mb-3 bg-gray-800 rounded-lg p-1">
        {([
          { id: 'strikes', label: '📊 Strikes', on: 'bg-blue-600' },
          { id: 'account', label: '💼 Acct', on: 'bg-green-600' },
          { id: 'manual', label: '📝 Manual', on: 'bg-amber-600' },
          { id: 'chart', label: '📈 Chart', on: 'bg-purple-600' },
          { id: 'validation', label: '⚖️ Valid', on: 'bg-red-600' },
          { id: 'ai', label: '🤖 AI', on: 'bg-blue-600' },
        ] as const).map((t) => (
          <button
            key={t.id}
            onClick={() => setActiveTab(t.id)}
            title={t.id === 'ai'
              ? "AI Market Intelligence — advisory-only. Never auto-executed."
              : undefined}
            className={`flex-1 min-w-[68px] whitespace-nowrap px-1 py-2 text-xs font-medium rounded-md transition-colors ${
              activeTab === t.id ? `${t.on} text-white` : 'text-gray-300 hover:text-white hover:bg-gray-700'
            }`}
          >
            {t.label}
          </button>
        ))}
      </div>

      {/* Mobile Controls */}
      <div className="flex items-center justify-between mb-3">
        <div className="flex gap-2">
          <button
            onClick={() => setIsFullscreen(!isFullscreen)}
            className="px-3 py-1 bg-gray-600 hover:bg-gray-700 text-white text-xs rounded transition-colors"
          >
            {isFullscreen ? '🗗 Normal' : '🗖 Expand'}
          </button>
          <button
            disabled
            title="Future action: requests fresh backend market-data snapshot. Does not restart engine or change trades."
            className="px-3 py-1 bg-blue-600/40 text-blue-300/50 text-xs rounded cursor-not-allowed opacity-50"
          >
            🔄 Refresh
          </button>
        </div>
        
        <div className="text-xs text-gray-400">
          {activeTab.charAt(0).toUpperCase() + activeTab.slice(1)}
        </div>
      </div>

      {/* Tab Content */}
      <div 
        className={`transition-all duration-300 ${
          isFullscreen 
            ? 'fixed inset-0 z-50 bg-[#0b1220] p-4 pt-12' 
            : 'relative'
        }`}
        style={{ height: isFullscreen ? '100vh' : '70vh' }}
      >
        {/* Fullscreen Close Button */}
        {isFullscreen && (
          <button
            onClick={() => setIsFullscreen(false)}
            className="absolute top-2 right-2 w-8 h-8 bg-red-600 hover:bg-red-700 text-white rounded-full text-sm z-10 flex items-center justify-center"
          >
            ✕
          </button>
        )}

        {activeTab === 'strikes' ? (
          <StrikePricesTable className="h-full" />
        ) : activeTab === 'account' ? (
          <AccountSummary className="h-full" />
        ) : activeTab === 'manual' ? (
          <div className="h-full overflow-y-auto">
            <OngoingTradesTable
              engineRunning={strategyStatus?.engineRunning || false}
              index={selectedIndex}
              mtmManual={mtmManual as never}
              refreshMtmSummary={refreshMtm}
            />
          </div>
        ) : activeTab === 'validation' ? (
          <div className="h-full overflow-y-auto space-y-4">
            <ValidationDashboard indexName={selectedIndex} />
            <SystemHealthPanel indexName={selectedIndex} />
          </div>
        ) : activeTab === 'ai' ? (
          // Scroll wrapper like the validation tab: AiIntelView is a long stack
          // (today cards -> agreement -> run status -> chart -> history ->
          // scoreboard) that cannot fit a phone viewport unscrolled.
          <div className="h-full overflow-y-auto">
            <AiIntelView index={selectedIndex} />
          </div>
        ) : (
          <TradingChart className="h-full" />
        )}
      </div>

      {/* Mobile Status — mode badge from backend truth, never hardcoded */}
      <div className="mt-3 text-xs text-gray-400 text-center">
        {execMode === null ? (
          <span className="inline-block px-2 py-0.5 rounded bg-gray-500/15 text-gray-400 border border-gray-500/20 font-bold text-[10px] uppercase tracking-widest">MODE —</span>
        ) : execMode.selectedMode === 'LIVE' ? (
          <span className="inline-block px-2 py-0.5 rounded bg-red-900/50 text-red-400 border border-red-500/50 font-bold text-[10px] uppercase tracking-widest">LIVE</span>
        ) : (
          <>
            <span className="inline-block px-2 py-0.5 rounded bg-amber-500/15 text-amber-400 border border-amber-500/20 font-bold text-[10px] uppercase tracking-widest">PAPER</span>
            <span className="ml-1.5 text-gray-500">· Live Data</span>
          </>
        )}
      </div>
    </div>
  );
};

export default MobileTradingDashboard;