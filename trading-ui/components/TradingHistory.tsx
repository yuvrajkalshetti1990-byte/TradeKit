'use client'

import React, { useState, useEffect } from 'react';
import { getStrategyHistoryRaw } from '@/services/history';

interface HistoryTrade {
  trade_id: string;
  index_name: string;
  strike_label: string;
  strike_price: number;
  direction: string;
  option_type: string;
  entry_price: number;
  entry_time: string;
  exit_price: number | null;
  exit_time: string | null;
  exit_reason: string | null;
  realized_pnl: number | null;
  lots: number;
  lot_size: number | null;
  status: string;
  origin_type: string | null;
  resolution_type: string | null;
}

function fmtTime(iso: string | null): string {
  if (!iso) return '—';
  const d = new Date(iso);
  if (isNaN(d.getTime())) return '—';
  return d.toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit', hour12: false });
}

function fmtDate(iso: string | null): string {
  if (!iso) return '—';
  const d = new Date(iso);
  if (isNaN(d.getTime())) return '—';
  return d.toLocaleDateString('en-IN', { day: '2-digit', month: 'short', year: '2-digit', timeZone: 'Asia/Kolkata' });
}

function fmtPnl(val: number | null): string {
  if (val == null) return '—';
  const sign = val >= 0 ? '+' : '';
  return `${sign}₹${Math.round(val).toLocaleString('en-IN')}`;
}

function calcPoints(t: HistoryTrade): string {
  if (t.exit_price == null) return '—';
  const pts = t.direction === 'SHORT'
    ? t.entry_price - t.exit_price
    : t.exit_price - t.entry_price;
  return (pts >= 0 ? '+' : '') + pts.toFixed(2);
}

const STATUS_STYLE: Record<string, string> = {
  CLOSED: 'bg-green-900/40 text-green-400',
  CANCELLED: 'bg-gray-700/60 text-gray-400',
  ACTIVE: 'bg-yellow-900/40 text-yellow-400',
};

const TradingHistory = ({ className = "" }: { className?: string }) => {
  const [mounted, setMounted] = useState(false);
  const [trades, setTrades] = useState<HistoryTrade[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => { setMounted(true); }, []);

  useEffect(() => {
    if (!mounted) return;

    const fetchHistory = async () => {
      setLoading(true);
      try {
        const res = await getStrategyHistoryRaw();
        const data = await res.json();
        if (data.status === 'success') {
          const signal = (data.data as HistoryTrade[]).filter(
            t => t.origin_type === 'SIGNAL'
          );
          setTrades(signal);
          setError(null);
        } else {
          setError('Backend returned error');
        }
      } catch {
        setError('Failed to load history');
      } finally {
        setLoading(false);
      }
    };

    fetchHistory();
  }, [mounted]);

  if (!mounted) return <div className="h-40 bg-gray-900 animate-pulse rounded-md" />;

  const closedPnl = trades
    .filter(t => t.status === 'CLOSED')
    .reduce((sum, t) => sum + (t.realized_pnl ?? 0), 0);

  return (
    <div className={`border border-gray-700 bg-[#020617] rounded-md overflow-hidden ${className}`}>
      {/* Header */}
      <div className="bg-[#1f2937] px-3 py-2 border-b border-gray-700 flex items-center justify-between">
        <h3 className="text-sm font-bold text-white">
          Strategy Trade History
          <span className="ml-2 text-[10px] font-normal text-gray-400">(SIGNAL trades only)</span>
        </h3>
        <div className="flex items-center gap-3 text-xs">
          {loading && <span className="text-blue-400 animate-pulse">Loading…</span>}
          {error && <span className="text-red-400">{error}</span>}
          {!loading && !error && trades.length > 0 && (
            <span className={`font-bold ${closedPnl >= 0 ? 'text-green-400' : 'text-red-400'}`}>
              Realized: {fmtPnl(closedPnl)}
            </span>
          )}
          <span className="text-gray-500">{trades.length} trade{trades.length !== 1 ? 's' : ''}</span>
        </div>
      </div>

      {/* Table */}
      <div className="overflow-x-auto">
        <table className="w-full text-[11px] border-collapse min-w-[900px]">
          <thead className="bg-[#111827]">
            <tr>
              {['DATE', 'INDEX', 'STRIKE', 'DIR', 'LOTS', 'ENTRY T', 'EXIT T', 'ENTRY PX', 'EXIT PX', 'PTS', 'P&L (₹)', 'STATUS', 'REASON'].map(h => (
                <th key={h} className="px-2 py-1.5 text-left font-bold text-gray-400 border-r border-gray-800 whitespace-nowrap text-[10px] uppercase tracking-wide">
                  {h}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {trades.length === 0 && !loading ? (
              <tr>
                <td colSpan={13} className="px-4 py-10 text-center text-gray-500 italic text-xs">
                  No strategy trade history found.
                </td>
              </tr>
            ) : (
              trades.map(t => {
                const isCancelled = t.status === 'CANCELLED';
                const pts = calcPoints(t);
                const ptsNum = t.exit_price != null
                  ? (t.direction === 'SHORT' ? t.entry_price - t.exit_price : t.exit_price - t.entry_price)
                  : null;
                const pnl = t.realized_pnl ?? 0;

                return (
                  <tr
                    key={t.trade_id}
                    className={`border-t border-gray-800 ${isCancelled ? 'opacity-50' : 'hover:bg-gray-800/40'}`}
                  >
                    <td className="px-2 py-1 text-gray-400">{fmtDate(t.entry_time)}</td>
                    <td className="px-2 py-1 text-gray-300 font-mono">{t.index_name}</td>
                    <td className="px-2 py-1 text-white font-mono font-semibold">
                      {t.strike_label}
                      <span className="text-gray-500 ml-1 text-[9px]">{t.strike_price}</span>
                    </td>
                    <td className={`px-2 py-1 font-bold ${t.direction === 'LONG' ? 'text-green-400' : 'text-red-400'}`}>
                      {t.direction}
                    </td>
                    <td className="px-2 py-1 text-gray-300">{t.lots}</td>
                    <td className="px-2 py-1 text-gray-400">{fmtTime(t.entry_time)}</td>
                    <td className="px-2 py-1 text-gray-400">{fmtTime(t.exit_time)}</td>
                    <td className="px-2 py-1 text-blue-300">{t.entry_price.toFixed(2)}</td>
                    <td className="px-2 py-1 text-gray-300">
                      {t.exit_price != null ? t.exit_price.toFixed(2) : '—'}
                    </td>
                    <td className={`px-2 py-1 font-semibold ${
                      ptsNum == null ? 'text-gray-500' : ptsNum >= 0 ? 'text-green-400' : 'text-red-400'
                    }`}>
                      {pts}
                    </td>
                    <td className={`px-2 py-1 font-bold ${
                      isCancelled ? 'text-gray-500' : pnl >= 0 ? 'text-green-400' : 'text-red-400'
                    }`}>
                      {isCancelled ? '—' : fmtPnl(t.realized_pnl)}
                    </td>
                    <td className="px-2 py-1">
                      <span className={`px-1.5 py-0.5 rounded text-[9px] font-bold ${STATUS_STYLE[t.status] ?? 'bg-gray-700 text-gray-400'}`}>
                        {t.status}
                      </span>
                    </td>
                    <td className="px-2 py-1 text-gray-400 text-[10px]">
                      {t.exit_reason ?? '—'}
                      {t.resolution_type && t.resolution_type !== t.status && (
                        <span className="text-gray-600 ml-1">({t.resolution_type})</span>
                      )}
                    </td>
                  </tr>
                );
              })
            )}
          </tbody>
        </table>
      </div>

      {/* Footer */}
      <div className="border-t border-gray-700 bg-[#020617] px-3 py-1.5 text-[10px] text-gray-500">
        Source: DB trades table · SIGNAL origin only · all dates · CANCELLED trades have realized P&L = ₹0
      </div>
    </div>
  );
};

export default TradingHistory;
