'use client';

import React, { useState } from 'react';
import { useStrategyTrades } from '@/providers/StrategyProvider';
import MainLayout from '@/components/layout/MainLayout';
import PinePnLTable from '@/components/PinePnLTable';
import TradingHistory from '@/components/TradingHistory';
import MarketOpenStraddle from '@/components/MarketOpenStraddle';

// Phase A (audit H1/H2/H6/H7): this page renders ONLY backend truth.
// Phase B (audit #9): rows come from StrategyProvider — the single
// /strategy/trades poller — instead of a page-owned fetch loop. NIFTY pin
// preserved: /trades is reached only by full-page navigation, so providers
// remount with selectedIndex='NIFTY' and the route has no index selector
// (unpinning DEFERRED). `optionType` and `exitPrice` render the backend DTO
// fields verbatim — no frontend inference, no fabricated market data.
interface Trade {
  id: string;
  symbol: string;
  /** Backend option_type verbatim: CE | PE | STR (straddle). */
  type: string;
  strike: string;
  side: 'BUY' | 'SELL';
  quantity: number;
  entryPrice: number;
  currentPrice: number;
  exitPrice: number | null;
  entryTime: string;
  status: 'OPEN' | 'CLOSED';
  pnl: number;
  pnlPercent: number;
}

const TradesPage = () => {
  const [activeTab, setActiveTab] = useState<'pine' | 'active' | 'history' | 'full' | 'straddle'>('pine');

  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const allTrades = (useStrategyTrades() ?? []) as any[];

  const activeTrades: Trade[] = allTrades.filter(t => t.active).map(t => ({
    id: t.tradeId,
    symbol: t.index,
    type: t.optionType,
    strike: t.strikeLabel,
    side: t.direction === 'LONG' ? 'BUY' : 'SELL',
    quantity: t.lots,
    entryPrice: t.entryPrice,
    currentPrice: t.currentPrice,
    exitPrice: null,
    entryTime: new Date(t.entryTime).toLocaleTimeString(),
    status: 'OPEN',
    pnl: t.floatingPnl,
    pnlPercent: (t.floatingPnl / (t.entryPrice * t.lots)) * 100
  }));

  const tradeHistory: Trade[] = allTrades.filter(t => !t.active).map(t => ({
    id: t.tradeId,
    symbol: t.index,
    type: t.optionType,
    strike: t.strikeLabel,
    side: t.direction === 'LONG' ? 'BUY' : 'SELL',
    quantity: t.lots,
    entryPrice: t.entryPrice,
    currentPrice: t.currentPrice,
    exitPrice: t.exitPrice ?? null,
    entryTime: new Date(t.entryTime).toLocaleTimeString(),
    status: 'CLOSED',
    pnl: t.realizedPnl,
    pnlPercent: (t.realizedPnl / (t.entryPrice * t.lots)) * 100
  }));

  const getCurrentTrades = () => {
    switch (activeTab) {
      case 'active': return activeTrades;
      case 'history': return tradeHistory;
      default: return [];
    }
  };

  const formatCurrency = (amount: number) => {
    return new Intl.NumberFormat('en-IN', {
      style: 'currency',
      currency: 'INR',
      minimumFractionDigits: 2
    }).format(amount);
  };

  const getTotalPnL = () => {
    return getCurrentTrades().reduce((sum, trade) => sum + trade.pnl, 0);
  };

  return (
    <MainLayout>
      <div className="min-h-screen bg-gray-900 text-white p-6">
        {/* Header */}
        <div className="mb-6">
          <h1 className="text-3xl font-bold text-white mb-2">My Trades</h1>
          <div className="flex items-center space-x-6 text-sm">
            {activeTab !== 'pine' && activeTab !== 'straddle' && (
              <span className="text-gray-400">
                Total P&L:
                <span className={`ml-1 font-bold ${getTotalPnL() >= 0 ? 'text-green-400' : 'text-red-400'}`}>
                  {formatCurrency(getTotalPnL())}
                </span>
              </span>
            )}
            <span className="text-gray-400">
              Active Trades: <span className="text-white font-semibold">{activeTrades.length}</span>
            </span>
          </div>
        </div>

        {/* Tabs */}
        <div className="mb-6">
          <div className="flex space-x-1 bg-gray-800 p-1 rounded-lg w-fit">
            {(['pine', 'active', 'history', 'full', 'straddle'] as const).map((tab) => (
              <button
                key={tab}
                onClick={() => setActiveTab(tab)}
                className={`px-6 py-2 rounded-md font-medium transition-colors capitalize ${
                  activeTab === tab
                    ? 'bg-blue-600 text-white'
                    : 'text-gray-300 hover:text-white hover:bg-gray-700'
                }`}
              >
                {tab === 'pine' ? 'Pine P&L' :
                 tab === 'active' ? `Active Ledger (${activeTrades.length})` :
                 tab === 'history' ? `History Ledger (${tradeHistory.length})` :
                 tab === 'straddle' ? 'Straddle Report' :
                 'Full History'}
              </button>
            ))}
          </div>
        </div>

        {/* Pine Script Table View */}
        {activeTab === 'pine' && (
          <div className="mb-6">
            <PinePnLTable />
          </div>
        )}

        {/* Full session history (moved from the dashboard History tab — Phase D,
            audit #19: /trades is the single trades surface) */}
        {activeTab === 'full' && (
          <TradingHistory />
        )}

        {/* Market-Open Straddle report — AI factor snapshot vs actual market
            reaction. Read-only ledger from /api/v1/backtest/straddle-report. */}
        {activeTab === 'straddle' && (
          <div className="mb-6">
            <MarketOpenStraddle />
          </div>
        )}

        {/* Ledger Trades Table — read-only view of backend trade truth */}
        {(activeTab === 'active' || activeTab === 'history') && (
        <div className="bg-gray-800 rounded-lg border border-gray-700 overflow-hidden">
          <div className="overflow-x-auto">
            <table className="w-full">
              <thead className="bg-gray-700">
                <tr>
                  <th className="p-3 text-left text-gray-300 font-semibold">Symbol</th>
                  <th className="p-3 text-left text-gray-300 font-semibold">Type</th>
                  <th className="p-3 text-left text-gray-300 font-semibold">Strike</th>
                  <th className="p-3 text-left text-gray-300 font-semibold">Side</th>
                  <th className="p-3 text-left text-gray-300 font-semibold">Qty</th>
                  <th className="p-3 text-left text-gray-300 font-semibold">Entry Price</th>
                  <th className="p-3 text-left text-gray-300 font-semibold">
                    {activeTab === 'history' ? 'Exit Price' : 'Current Price'}
                  </th>
                  <th className="p-3 text-left text-gray-300 font-semibold">P&L</th>
                  <th className="p-3 text-left text-gray-300 font-semibold">Time</th>
                  <th className="p-3 text-left text-gray-300 font-semibold">Status</th>
                </tr>
              </thead>
              <tbody>
                {getCurrentTrades().map((trade) => (
                  <tr key={trade.id} className="border-t border-gray-700 hover:bg-gray-750">
                    <td className="p-3 font-semibold text-yellow-400">{trade.symbol}</td>
                    <td className="p-3">
                      {/* Backend option_type verbatim — STR (straddle) gets its own
                          badge instead of being mislabeled as CE (Phase B honesty). */}
                      <span className={`px-2 py-1 rounded text-xs font-bold ${
                        trade.type === 'CE' ? 'bg-blue-600 text-white' :
                        trade.type === 'PE' ? 'bg-red-600 text-white' :
                        'bg-purple-600 text-white'
                      }`}>
                        {trade.type}
                      </span>
                    </td>
                    <td className="p-3 text-gray-300">{trade.strike}</td>
                    <td className="p-3">
                      <span className={`px-2 py-1 rounded text-xs font-bold ${
                        trade.side === 'BUY' ? 'bg-green-600 text-white' : 'bg-orange-600 text-white'
                      }`}>
                        {trade.side}
                      </span>
                    </td>
                    <td className="p-3 text-gray-300">{trade.quantity}</td>
                    <td className="p-3 text-gray-300">₹{trade.entryPrice.toFixed(2)}</td>
                    {/* Active rows: live currentPrice. Closed rows: authoritative
                        exitPrice (— if absent). Never entry price relabeled. */}
                    <td className="p-3 text-white font-semibold">
                      {trade.status === 'OPEN'
                        ? `₹${trade.currentPrice.toFixed(2)}`
                        : trade.exitPrice != null ? `₹${trade.exitPrice.toFixed(2)}` : '—'}
                    </td>
                    <td className="p-3">
                      <div className={`font-bold ${trade.pnl >= 0 ? 'text-green-400' : 'text-red-400'}`}>
                        ₹{trade.pnl.toFixed(2)}
                      </div>
                      <div className={`text-xs ${trade.pnlPercent >= 0 ? 'text-green-400' : 'text-red-400'}`}>
                        ({trade.pnlPercent > 0 ? '+' : ''}{trade.pnlPercent.toFixed(2)}%)
                      </div>
                    </td>
                    <td className="p-3 text-gray-300 text-sm">{trade.entryTime}</td>
                    <td className="p-3">
                      <span className={`px-2 py-1 rounded text-xs font-bold ${
                        trade.status === 'OPEN' ? 'bg-green-600 text-white' : 'bg-gray-600 text-white'
                      }`}>
                        {trade.status}
                      </span>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
        )}
      </div>
    </MainLayout>
  );
};

export default TradesPage;
