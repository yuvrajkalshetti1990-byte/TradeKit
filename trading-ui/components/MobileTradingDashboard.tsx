'use client'

import React, { useState, useEffect } from "react";
import { useExecutionMode } from '@/providers/StrategyProvider';
import StrikePricesTable from './StrikePricesTable';
import AccountSummary from './AccountSummary';
import TradingChart from './TradingChart';

const MobileTradingDashboard = () => {
  // Selected Mode is routing authority — read from the single /live/execution-mode
  // poller (StrategyProvider), never hardcoded (audit H3). null = not yet loaded.
  const execMode = useExecutionMode() as { selectedMode?: string } | null;
  const [activeTab, setActiveTab] = useState<'strikes' | 'account' | 'chart'>('strikes');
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
      <div className="flex mb-3 bg-gray-800 rounded-lg p-1">
        <button
          onClick={() => setActiveTab('strikes')}
          className={`flex-1 px-2 py-2 text-sm font-medium rounded-md transition-colors ${
            activeTab === 'strikes'
              ? 'bg-blue-600 text-white'
              : 'text-gray-300 hover:text-white hover:bg-gray-700'
          }`}
        >
          📊 Strikes
        </button>
        <button
          onClick={() => setActiveTab('account')}
          className={`flex-1 px-2 py-2 text-sm font-medium rounded-md transition-colors ${
            activeTab === 'account'
              ? 'bg-green-600 text-white'
              : 'text-gray-300 hover:text-white hover:bg-gray-700'
          }`}
        >
          💼 Account
        </button>
        <button
          onClick={() => setActiveTab('chart')}
          className={`flex-1 px-2 py-2 text-sm font-medium rounded-md transition-colors ${
            activeTab === 'chart'
              ? 'bg-purple-600 text-white'
              : 'text-gray-300 hover:text-white hover:bg-gray-700'
          }`}
        >
          📈 Chart
        </button>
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
          {activeTab === 'strikes' ? 'Strikes' : activeTab === 'account' ? 'Account' : 'Chart'}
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