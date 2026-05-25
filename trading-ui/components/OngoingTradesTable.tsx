'use client'

import React, { useState, useEffect, useCallback, useRef } from 'react';

interface MtmManualData {
  realized: number;
  floating: number;
  total: number;
  activeCount: number;
  closedCount: number;
  priceReliable: boolean;
  protection: {
    enabled: boolean;
    highestMtm: number;
    activeStop: number | null;
    halted: boolean;
    haltReason: string | null;
    lastTriggerReason: string | null;
    lastTriggerTime: string | null;
    lastSquareoffStatus: string;
    lastSquareoffError: string | null;
  };
}

interface ManualTrade {
  manual_trade_id: string;
  index: string;
  label: string;
  strike_price: number;
  direction: string;
  source: string;
  lots: number;
  lot_size: number;
  qty: number;
  entry_price: number;
  current_price: number;
  unrealized_pnl: number;
  entry_time: string;
  status: string;
  execution_mode: string;
  // exit fields (CLOSED trades only)
  exit_price?: number;
  exit_time?: string;
  exit_reason?: string;
  realized_pnl?: number;
}

const OngoingTradesTable = ({
  className = "",
  engineRunning = false,
  index = "NIFTY",
  mtmManual = null,
  refreshMtmSummary,
}: {
  className?: string;
  trades?: unknown[];   // kept for interface compat — ignored; component self-polls
  engineRunning?: boolean;
  index?: string;
  mtmManual?: MtmManualData | null;
  refreshMtmSummary?: () => void;
}) => {
  const [mounted, setMounted] = useState(false);
  const [trades, setTrades] = useState<ManualTrade[]>([]);
  const [closedTrades, setClosedTrades] = useState<ManualTrade[]>([]);
  const [bookingId, setBookingId] = useState<string | null>(null);
  const [bookResult, setBookResult] = useState<string | null>(null);

  // MANUAL MTM protection config — editable in this section
  const [manualCfg, setManualCfg] = useState<{
    enabled: boolean;
    mtmTarget: number | null;
    trailTrigger: number | null;
    trailJump: number | null;
    mtmSl: number;
  }>({ enabled: false, mtmTarget: null, trailTrigger: null, trailJump: null, mtmSl: 0 });
  const [savingManual, setSavingManual] = useState(false);
  const [resettingManual, setResettingManual] = useState(false);
  const dirtyManualRef = useRef(false);

  useEffect(() => {
    setMounted(true);
  }, []);

  useEffect(() => {
    const fetchManualTrades = async () => {
      try {
        const res = await fetch(`/api/v1/manual-trades?index=${index}`);
        const data = await res.json();
        if (data.status === 'success') {
          setTrades(data.data.trades ?? []);
          setClosedTrades(data.data.closed_trades ?? []);
        }
      } catch {
        // preserve last known state on transient errors
      }
    };
    fetchManualTrades();
    const interval = setInterval(fetchManualTrades, 2000);
    return () => clearInterval(interval);
  }, [index]);

  // Sync manual enabled toggle from parent-provided mtmManual snapshot — skip if user has unsaved changes
  useEffect(() => {
    if (!mtmManual) return;
    if (dirtyManualRef.current) return;
    setManualCfg(c => ({ ...c, enabled: mtmManual.protection.enabled }));
  }, [mtmManual]);

  const saveManualMtm = async () => {
    setSavingManual(true);
    try {
      await fetch('/api/v1/mtm/config', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          index,
          scope: 'manual',
          enabled: manualCfg.enabled,
          mtm_target: manualCfg.mtmTarget,
          trail_trigger: manualCfg.trailTrigger,
          trail_jump: manualCfg.trailJump,
          mtm_sl: manualCfg.mtmSl,
        }),
      });
      dirtyManualRef.current = false;
      refreshMtmSummary?.();
    } finally {
      setSavingManual(false);
    }
  };

  const resetManualMtm = async () => {
    setResettingManual(true);
    try {
      await fetch(`/api/v1/mtm/reset?index=${index}&scope=manual`, { method: 'POST' });
      refreshMtmSummary?.();
    } finally {
      setResettingManual(false);
    }
  };

  const handleBook = useCallback(async (trade: ManualTrade) => {
    if (bookingId) return;
    setBookingId(trade.manual_trade_id);
    setBookResult(null);
    try {
      const res = await fetch('/api/v1/manual-trades/exit', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          index: trade.index,
          label: trade.label,
          direction: trade.direction,
          source: 'ROW',
          price_mode: 'MARKET',
        }),
      });
      const data = await res.json();
      if (data.status === 'success') {
        const ct = data.data.closed_trades;
        setBookResult(`✅ ${trade.label} ${trade.direction === 'LONG' ? 'LX' : 'SX'} @ ₹${ct[0]?.exit_price} · P&L ₹${ct[0]?.realized_pnl}`);
        refreshMtmSummary?.();
      } else {
        setBookResult(`❌ ${data.detail || data.message || 'Exit failed'}`);
      }
    } catch {
      setBookResult('❌ Network error — backend unreachable');
    } finally {
      setBookingId(null);
    }
  }, [bookingId]);

  if (!mounted) return <div className="h-40 bg-gray-900 animate-pulse rounded-md" />;

  const totalMTM = trades.reduce((sum, t) => sum + t.unrealized_pnl, 0);
  const totalRealizedPnl = closedTrades.reduce((sum, t) => sum + (t.realized_pnl ?? 0), 0);

  return (
    <div className={`border border-gray-700 bg-[#020617] rounded-md overflow-hidden ${className}`}>
      {/* Header */}
      <div className="bg-[#1f2937] p-3 border-b border-gray-700">
        <div className="flex items-center justify-between mb-3">
          <h3 className="text-sm font-bold text-white flex items-center gap-2">
            📊 Manual PAPER Trades
            <span className="text-[10px] font-normal text-gray-400">(QTP / row-level entries)</span>
          </h3>
          <div className="flex items-center gap-4 text-sm text-gray-300">
            <span>
              Live MTM:{' '}
              <span className={totalMTM >= 0 ? 'text-green-400 font-bold' : 'text-red-400 font-bold'}>
                ₹{totalMTM.toLocaleString('en-IN', { minimumFractionDigits: 2 })}
              </span>
            </span>
            {closedTrades.length > 0 && (
              <span>
                Session P&L:{' '}
                <span className={totalRealizedPnl >= 0 ? 'text-green-400 font-bold' : 'text-red-400 font-bold'}>
                  {totalRealizedPnl >= 0 ? '+' : ''}₹{totalRealizedPnl.toLocaleString('en-IN', { minimumFractionDigits: 2 })}
                </span>
              </span>
            )}
          </div>
        </div>

        {/* MANUAL/QTP MTM Protection — editable controls */}
        <div className="mb-2 bg-[#111827] border border-gray-700 rounded text-[10px]">
          {/* Sub-header */}
          <div className="flex items-center justify-between px-2 py-1 border-b border-gray-700">
            <div className="flex items-center gap-2">
              <span className="text-[9px] font-bold text-gray-400 tracking-wider">MANUAL/QTP MTM PROTECTION</span>
              <span className="text-[8px] text-gray-600">Manual/QTP only</span>
            </div>
            <span className={`px-1.5 py-0.5 rounded font-bold text-[9px] ${
              mtmManual?.protection?.enabled ? 'bg-green-900/50 text-green-400' : 'bg-gray-800 text-gray-500'
            }`}>
              {mtmManual?.protection?.enabled ? 'ON' : 'OFF'}
            </span>
          </div>
          {/* Halt / price warnings */}
          {mtmManual?.protection?.halted && (
            <div className="px-2 py-1 bg-orange-900/40 border-b border-orange-800 text-orange-300 text-[9px] font-bold">
              TRIGGERED — {mtmManual.protection.haltReason} — Manual position squared off
            </div>
          )}
          {(['PARTIAL_FAILED', 'FAILED'] as string[]).includes(mtmManual?.protection?.lastSquareoffStatus ?? '') && (
            <div className="px-2 py-1 bg-yellow-900/30 border-b border-yellow-800/50 text-yellow-300 text-[9px] font-bold">
              Manual/QTP MTM triggered — square-off partially failed: {mtmManual!.protection.lastSquareoffError}
            </div>
          )}
          {mtmManual && !mtmManual.priceReliable && (
            <div className="px-2 py-1 bg-yellow-900/20 border-b border-yellow-800/50 text-yellow-400 text-[9px]">
              PRICE UNRELIABLE — floating partial
            </div>
          )}
          {/* Data display row */}
          <div className="px-2 py-1.5 flex flex-wrap gap-x-3 gap-y-1 border-b border-gray-800">
            <span className="text-gray-500">Real: <span className={!mtmManual || mtmManual.realized >= 0 ? 'text-green-400' : 'text-red-400'}>
              {mtmManual ? (mtmManual.realized >= 0 ? '+' : '') + '₹' + Math.round(mtmManual.realized).toLocaleString('en-IN') : '—'}
            </span></span>
            <span className="text-gray-500">Float: <span className={!mtmManual || mtmManual.floating >= 0 ? 'text-green-400' : 'text-red-400'}>
              {mtmManual ? (mtmManual.floating >= 0 ? '+' : '') + '₹' + Math.round(mtmManual.floating).toLocaleString('en-IN') : '—'}
            </span></span>
            <span className="text-gray-500 font-bold">MTM: <span className={!mtmManual || mtmManual.total >= 0 ? 'text-green-300' : 'text-red-300'}>
              {mtmManual ? (mtmManual.total >= 0 ? '+' : '') + '₹' + Math.round(mtmManual.total).toLocaleString('en-IN') : '—'}
            </span></span>
            <span className="text-gray-500">Pk: <span className="text-blue-400">
              {mtmManual && mtmManual.protection.highestMtm > 0 ? '₹' + Math.round(mtmManual.protection.highestMtm).toLocaleString('en-IN') : '—'}
            </span></span>
            <span className="text-gray-500">Stop: <span className={mtmManual?.protection?.activeStop != null ? 'text-orange-400' : 'text-gray-600'}>
              {mtmManual?.protection?.activeStop != null ? '₹' + Math.round(mtmManual.protection.activeStop).toLocaleString('en-IN') : '—'}
            </span></span>
          </div>
          {/* Editable config controls */}
          <div className="px-2 py-1.5 flex flex-wrap items-center gap-x-2 gap-y-1">
            <button
              onClick={() => { dirtyManualRef.current = true; setManualCfg(c => ({ ...c, enabled: !c.enabled })); }}
              className={`text-[9px] px-1.5 py-0.5 rounded font-bold transition-colors ${
                manualCfg.enabled ? 'bg-green-700 text-green-200' : 'bg-gray-700 text-gray-500'
              }`}
            >
              {manualCfg.enabled ? '● ON' : '○ OFF'}
            </button>
            <div className="flex items-center gap-1">
              <span className="text-gray-500">Target</span>
              <input type="number" value={manualCfg.mtmTarget ?? ''} placeholder="—"
                onChange={e => { dirtyManualRef.current = true; setManualCfg(c => ({ ...c, mtmTarget: e.target.value === '' ? null : Number(e.target.value) })); }}
                className="w-14 bg-gray-800 border border-gray-600 rounded px-1 py-0.5 text-gray-100 text-[10px]" />
            </div>
            <div className="flex items-center gap-1">
              <span className="text-gray-500">Trigger</span>
              <input type="number" value={manualCfg.trailTrigger ?? ''} placeholder="—"
                onChange={e => { dirtyManualRef.current = true; setManualCfg(c => ({ ...c, trailTrigger: e.target.value === '' ? null : Number(e.target.value) })); }}
                className="w-14 bg-gray-800 border border-gray-600 rounded px-1 py-0.5 text-gray-100 text-[10px]" />
            </div>
            <div className="flex items-center gap-1">
              <span className="text-gray-500">Jump</span>
              <input type="number" value={manualCfg.trailJump ?? ''} placeholder="—"
                onChange={e => { dirtyManualRef.current = true; setManualCfg(c => ({ ...c, trailJump: e.target.value === '' ? null : Number(e.target.value) })); }}
                className="w-14 bg-gray-800 border border-gray-600 rounded px-1 py-0.5 text-gray-100 text-[10px]" />
            </div>
            <div className="flex items-center gap-1">
              <span className="text-gray-500">SL</span>
              <input type="number" value={manualCfg.mtmSl}
                onChange={e => { dirtyManualRef.current = true; setManualCfg(c => ({ ...c, mtmSl: Number(e.target.value) })); }}
                className="w-14 bg-gray-800 border border-gray-600 rounded px-1 py-0.5 text-gray-100 text-[10px]" />
            </div>
            <button
              onClick={saveManualMtm}
              disabled={savingManual}
              className="px-2 py-0.5 bg-blue-700 hover:bg-blue-600 text-white rounded text-[9px] font-bold disabled:opacity-50"
            >
              {savingManual ? '…' : 'SAVE'}
            </button>
            <button
              onClick={resetManualMtm}
              disabled={resettingManual}
              className="px-2 py-0.5 bg-gray-700 hover:bg-gray-600 text-gray-300 rounded text-[9px] disabled:opacity-50"
              title="Reset MANUAL MTM state (clears halt, peak, stop)"
            >
              {resettingManual ? '…' : 'RESET'}
            </button>
          </div>
        </div>

        <div className="flex items-center gap-3 flex-wrap">
          <span className={`text-xs px-2 py-1 rounded font-bold ${
            engineRunning ? 'bg-green-900 text-green-300' : 'bg-red-900 text-red-300'
          }`}>
            {engineRunning ? '🟢 RUNNING' : '🔴 STOPPED'}
          </span>
          <span className="text-xs px-2 py-1 rounded font-bold bg-purple-900/40 text-purple-300">
            PAPER
          </span>
        </div>
      </div>

      {/* Book result banner */}
      {bookResult && (
        <div className={`px-3 py-2 text-[11px] font-semibold border-b border-gray-700 ${
          bookResult.startsWith('✅') ? 'bg-green-900/30 text-green-300' : 'bg-red-900/30 text-red-300'
        }`}>
          {bookResult}
        </div>
      )}

      {/* Active Trades Table */}
      <div className="overflow-x-auto">
        <table className="w-full text-[11px] border-collapse min-w-[900px]">
          <thead className="bg-[#1d4ed8]">
            <tr>
              {["TIME", "INDEX", "STRIKE", "DIR", "LOTS", "ENTRY", "CURRENT", "PTS", "P&L", "SOURCE", "MODE", "BOOK"].map(h => (
                <th key={h} className="px-2 py-1 text-left font-bold text-white border-r border-blue-900 whitespace-nowrap">
                  {h}
                </th>
              ))}
            </tr>
          </thead>

          <tbody>
            {trades.length === 0 ? (
              <tr>
                <td colSpan={12} className="px-4 py-8 text-center">
                  <p className="text-gray-500 italic">No active manual PAPER trades.</p>
                  <p className="text-gray-600 text-[10px] mt-1">
                    Use QTP LE / SE or the row-level Trade button to create PAPER entries.
                  </p>
                </td>
              </tr>
            ) : (
              trades.map((trade) => {
                const pts = trade.direction === 'LONG'
                  ? trade.current_price - trade.entry_price
                  : trade.entry_price - trade.current_price;
                const isBooking = bookingId === trade.manual_trade_id;
                return (
                  <tr key={trade.manual_trade_id} className="border-t border-gray-800 hover:bg-gray-800/50 transition-colors">
                    <td className="px-2 py-1 text-gray-400 text-[10px]">
                      {new Date(trade.entry_time).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}
                    </td>
                    <td className="px-2 py-1 text-gray-300 font-mono">{trade.index}</td>
                    <td className="px-2 py-1 text-white font-mono font-semibold">
                      {trade.label}
                      {trade.strike_price > 0 && (
                        <span className="text-gray-400 ml-1 text-[9px]">{trade.strike_price}</span>
                      )}
                    </td>
                    <td className={`px-2 py-1 font-bold text-xs ${
                      trade.direction === 'LONG' ? 'text-green-400' : 'text-red-400'
                    }`}>
                      {trade.direction === 'LONG' ? 'LONG' : 'SHORT'}
                    </td>
                    <td className="px-2 py-1 text-gray-300 font-semibold">{trade.lots}</td>
                    <td className="px-2 py-1 text-blue-300">₹{trade.entry_price.toFixed(2)}</td>
                    <td className="px-2 py-1 text-yellow-300 font-semibold">₹{trade.current_price.toFixed(2)}</td>
                    <td className={`px-2 py-1 font-semibold ${pts >= 0 ? 'text-green-400' : 'text-red-400'}`}>
                      {pts >= 0 ? '+' : ''}{pts.toFixed(2)}
                    </td>
                    <td className={`px-2 py-1 font-bold ${
                      trade.unrealized_pnl >= 0 ? 'text-green-400' : 'text-red-400'
                    }`}>
                      {trade.unrealized_pnl >= 0 ? '+' : ''}₹{trade.unrealized_pnl.toFixed(2)}
                    </td>
                    <td className="px-2 py-1">
                      <span className="px-1.5 py-0.5 rounded-[2px] text-[9px] font-bold bg-purple-600/20 text-purple-400">
                        {trade.source}
                      </span>
                    </td>
                    <td className="px-2 py-1">
                      <span className="px-1.5 py-0.5 rounded-[2px] text-[9px] font-bold bg-amber-600/20 text-amber-400">
                        {trade.execution_mode}
                      </span>
                    </td>
                    <td className="px-2 py-1 text-center">
                      <button
                        onClick={() => handleBook(trade)}
                        disabled={!!bookingId}
                        title={`Exit this PAPER ${trade.direction} trade at current backend LTP. No broker order.`}
                        className={`px-2 py-0.5 text-white text-[10px] font-bold rounded transition-colors ${
                          isBooking
                            ? 'bg-gray-600 opacity-60 cursor-wait'
                            : 'bg-orange-600 hover:bg-orange-700 disabled:opacity-50 disabled:cursor-not-allowed'
                        }`}
                      >
                        {isBooking ? '...' : 'BOOK'}
                      </button>
                    </td>
                  </tr>
                );
              })
            )}
          </tbody>
        </table>
      </div>

      {/* Closed Trades Section */}
      {closedTrades.length > 0 && (
        <div className="border-t border-gray-700">
          <div className="bg-[#111827] px-3 py-1.5 text-[10px] font-bold text-gray-400 uppercase tracking-wide">
            Closed Trades (session)
          </div>
          <div className="overflow-x-auto">
            <table className="w-full text-[10px] border-collapse min-w-[900px]">
              <thead className="bg-gray-800">
                <tr>
                  {["ENTRY", "EXIT", "STRIKE", "DIR", "LOTS", "ENTRY PX", "EXIT PX", "PTS", "REALIZED P&L", "REASON", "SOURCE"].map(h => (
                    <th key={h} className="px-2 py-1 text-left font-bold text-gray-400 border-r border-gray-700 whitespace-nowrap">
                      {h}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {closedTrades.map((trade) => {
                  const pts = trade.direction === 'LONG'
                    ? (trade.exit_price ?? 0) - trade.entry_price
                    : trade.entry_price - (trade.exit_price ?? 0);
                  const pnl = trade.realized_pnl ?? 0;
                  return (
                    <tr key={trade.manual_trade_id} className="border-t border-gray-800/60 opacity-75">
                      <td className="px-2 py-1 text-gray-500 text-[9px]">
                        {new Date(trade.entry_time).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}
                      </td>
                      <td className="px-2 py-1 text-gray-500 text-[9px]">
                        {trade.exit_time
                          ? new Date(trade.exit_time).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
                          : '--'}
                      </td>
                      <td className="px-2 py-1 text-gray-400 font-mono">
                        {trade.label}
                        {trade.strike_price > 0 && (
                          <span className="text-gray-600 ml-1">{trade.strike_price}</span>
                        )}
                      </td>
                      <td className={`px-2 py-1 font-bold ${trade.direction === 'LONG' ? 'text-green-600' : 'text-red-600'}`}>
                        {trade.direction}
                      </td>
                      <td className="px-2 py-1 text-gray-500">{trade.lots}</td>
                      <td className="px-2 py-1 text-gray-500">₹{trade.entry_price.toFixed(2)}</td>
                      <td className="px-2 py-1 text-gray-400">₹{(trade.exit_price ?? 0).toFixed(2)}</td>
                      <td className={`px-2 py-1 font-semibold ${pts >= 0 ? 'text-green-600' : 'text-red-600'}`}>
                        {pts >= 0 ? '+' : ''}{pts.toFixed(2)}
                      </td>
                      <td className={`px-2 py-1 font-bold ${pnl >= 0 ? 'text-green-500' : 'text-red-500'}`}>
                        {pnl >= 0 ? '+' : ''}₹{pnl.toFixed(2)}
                      </td>
                      <td className="px-2 py-1">
                        <span className="px-1.5 py-0.5 rounded-[2px] text-[9px] font-bold bg-gray-700 text-gray-400">
                          {trade.exit_reason ?? '--'}
                        </span>
                      </td>
                      <td className="px-2 py-1 text-gray-500">{trade.source}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* Footer */}
      <div className="border-t border-gray-700 bg-[#020617] text-[11px] px-3 py-2">
        <div className="flex flex-wrap gap-4 items-center">
          <span className="text-white font-bold">Active: {trades.length}</span>
          <span className={`font-bold ${totalMTM >= 0 ? 'text-green-400' : 'text-red-400'}`}>
            Live MTM: ₹{totalMTM.toLocaleString('en-IN', { minimumFractionDigits: 2 })}
          </span>
          {closedTrades.length > 0 && (
            <span className={`font-bold ${totalRealizedPnl >= 0 ? 'text-green-400' : 'text-red-400'}`}>
              Closed: {closedTrades.length} · P&L ₹{totalRealizedPnl.toLocaleString('en-IN', { minimumFractionDigits: 2 })}
            </span>
          )}
          <span className="text-gray-500 text-[10px]">Auto strategy trades are in the P&amp;L table above.</span>
        </div>
      </div>
    </div>
  );
};

export default OngoingTradesTable;
