'use client'

import React, { useState, useEffect, useRef } from 'react';

// Manual Trade Popup Component
interface ManualTradePopupProps {
  isOpen: boolean;
  onClose: () => void;
  strike: string;
  label: string;       // "S1".."S5" — passed to POST /api/v1/manual-trades
  index: string;       // "NIFTY" etc.
  ceLTP: string;
  peLTP: string;
  spotPrice: string;
}

function getPopupStartPosition() {
  if (typeof window === 'undefined') {
    return { x: 0, y: 0 };
  }

  return {
    x: window.innerWidth / 2 - 180,
    y: window.innerHeight / 2 - 200,
  };
}

const ManualTradePopup: React.FC<ManualTradePopupProps> = ({
  isOpen,
  onClose,
  strike,
  label,
  index,
  ceLTP,
  peLTP,
  spotPrice
}) => {
  const [quantity, setQuantity] = useState('1');
  const [price, setPrice] = useState('');
  const [marketPrice, setMarketPrice] = useState(true);
  const [marketProtection, setMarketProtection] = useState(false);
  const [triggerEnabled, setTriggerEnabled] = useState(false);
  const [triggerPrice, setTriggerPrice] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [lastResult, setLastResult] = useState<string | null>(null);

  // Draggable state
  const [position, setPosition] = useState(getPopupStartPosition);
  const [isDragging, setIsDragging] = useState(false);
  const [dragOffset, setDragOffset] = useState({ x: 0, y: 0 });
  const popupRef = useRef<HTMLDivElement>(null);

  const executeEntry = async (direction: 'LONG' | 'SHORT') => {
    if (submitting) return;
    if (triggerEnabled) {
      setLastResult('❌ Trigger price PAPER simulation not implemented yet.');
      return;
    }
    const lotsVal = parseInt(quantity);
    if (!lotsVal || lotsVal <= 0) {
      setLastResult('❌ Lots must be a positive integer.');
      return;
    }
    setSubmitting(true);
    setLastResult(null);
    try {
      const body: Record<string, unknown> = {
        index, label, direction, source: 'ROW',
        price_mode: marketPrice ? 'MARKET' : 'LIMIT',
        market_protection: marketProtection,
        lots: lotsVal,
      };
      if (!marketPrice && price) body.price = parseFloat(price);
      const res = await fetch('/api/v1/manual-trades/entry', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      const data = await res.json();
      if (data.status === 'success') {
        setLastResult(`✅ PAPER ${direction} created for ${label} @ ₹${data.data.entry_price}`);
        setTimeout(onClose, 1200);
      } else {
        setLastResult(`❌ ${data.detail || data.message || 'Error creating trade'}`);
      }
    } catch {
      setLastResult('❌ Network error — backend unreachable');
    } finally {
      setSubmitting(false);
    }
  };

  const executeExit = async (direction: 'LONG' | 'SHORT') => {
    if (submitting) return;
    if (triggerEnabled) {
      setLastResult('❌ Trigger price PAPER simulation not implemented yet.');
      return;
    }
    setSubmitting(true);
    setLastResult(null);
    try {
      const body: Record<string, unknown> = {
        index, label, direction, source: 'ROW',
        price_mode: marketPrice ? 'MARKET' : 'LIMIT',
        market_protection: marketProtection,
      };
      if (!marketPrice && price) body.price = parseFloat(price);
      const res = await fetch('/api/v1/manual-trades/exit', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      const data = await res.json();
      if (data.status === 'success') {
        const ct = data.data.closed_trades;
        const ep = ct[0]?.exit_price ?? '--';
        const pnl = ct[0]?.realized_pnl ?? '--';
        setLastResult(`✅ PAPER ${direction === 'LONG' ? 'LX' : 'SX'} — ${label} @ ₹${ep} · P&L ₹${pnl}`);
        setTimeout(onClose, 1500);
      } else {
        setLastResult(`❌ ${data.detail || data.message || 'Error exiting trade'}`);
      }
    } catch {
      setLastResult('❌ Network error — backend unreachable');
    } finally {
      setSubmitting(false);
    }
  };

  // Draggable handlers
  const handleMouseDown = (e: React.MouseEvent) => {
    if (popupRef.current) {
      const rect = popupRef.current.getBoundingClientRect();
      setDragOffset({
        x: e.clientX - rect.left,
        y: e.clientY - rect.top
      });
      setIsDragging(true);
    }
  };

  useEffect(() => {
    const handleMouseMove = (e: MouseEvent) => {
      if (isDragging) {
        setPosition({
          x: e.clientX - dragOffset.x,
          y: e.clientY - dragOffset.y
        });
      }
    };

    const handleMouseUp = () => {
      setIsDragging(false);
    };

    if (isDragging) {
      document.addEventListener('mousemove', handleMouseMove);
      document.addEventListener('mouseup', handleMouseUp);
    }

    return () => {
      document.removeEventListener('mousemove', handleMouseMove);
      document.removeEventListener('mouseup', handleMouseUp);
    };
  }, [isDragging, dragOffset]);

  if (!isOpen) return null;

  return (
    <div className="fixed z-50" onClick={(e) => e.stopPropagation()}>
      <div
        ref={popupRef}
        className="bg-gray-800 border border-gray-600 rounded-lg shadow-xl w-80 text-white fixed"
        style={{
          left: position.x,
          top: position.y,
          cursor: isDragging ? 'grabbing' : 'default'
        }}
        onClick={(e) => e.stopPropagation()}
      >
        {/* Header - Draggable */}
        <div
          className="flex justify-between items-center px-4 py-3 border-b border-gray-600 cursor-grab active:cursor-grabbing bg-gray-700 rounded-t-lg"
          onMouseDown={handleMouseDown}
        >
          <h3 className="text-white font-bold text-sm">🎯 Manual Trade - {strike}</h3>
          <button
            onClick={onClose}
            className="text-gray-400 hover:text-white text-xl font-bold px-2 py-1 hover:bg-gray-600 rounded"
          >
            ✕
          </button>
        </div>

        {/* Content */}
        <div className="p-4 space-y-3">
          {/* Strike label info */}
          <div className="text-xs text-gray-400">
            Straddle: <span className="text-white font-bold">{label}</span> · Strike <span className="text-yellow-300">{strike}</span>
          </div>

          {/* Action Buttons Grid */}
          <p className="text-[10px] text-amber-400/80">
            PAPER entry — no broker order placed.
          </p>
          {lastResult && (
            <p className="text-[11px] font-semibold text-center py-1">{lastResult}</p>
          )}
          <div className="grid grid-cols-2 gap-2">
            <button
              onClick={() => executeEntry('LONG')}
              disabled={submitting}
              title="Creates a PAPER manual long entry. No broker order is placed."
              className="px-3 py-2 bg-green-600 hover:bg-green-700 disabled:opacity-50 disabled:cursor-not-allowed text-white text-sm font-bold rounded transition-colors"
            >
              🟢 LE (Long Entry)
            </button>
            <button
              onClick={() => executeExit('LONG')}
              disabled={submitting}
              title="Closes active PAPER long trade at current backend LTP. No broker order is placed."
              className="px-3 py-2 bg-green-700/60 hover:bg-green-700 disabled:opacity-50 disabled:cursor-not-allowed text-white text-sm font-bold rounded transition-colors"
            >
              🟢 LX (Long Exit)
            </button>
            <button
              onClick={() => executeEntry('SHORT')}
              disabled={submitting}
              title="Creates a PAPER manual short entry. No broker order is placed."
              className="px-3 py-2 bg-red-600 hover:bg-red-700 disabled:opacity-50 disabled:cursor-not-allowed text-white text-sm font-bold rounded transition-colors"
            >
              🔴 SE (Short Entry)
            </button>
            <button
              onClick={() => executeExit('SHORT')}
              disabled={submitting}
              title="Closes active PAPER short trade at current backend LTP. No broker order is placed."
              className="px-3 py-2 bg-red-700/60 hover:bg-red-700 disabled:opacity-50 disabled:cursor-not-allowed text-white text-sm font-bold rounded transition-colors"
            >
              🔴 SX (Short Exit)
            </button>
          </div>

          {/* Qty and Price Fields */}
          <div className="grid grid-cols-2 gap-3">
            <div>
              <label className="block text-xs text-gray-300 mb-1 font-bold">Lots</label>
              <input
                type="number"
                value={quantity}
                onChange={(e) => setQuantity(e.target.value)}
                min="1"
                className="w-full bg-gray-700 border border-gray-600 rounded px-3 py-2 text-white text-sm focus:outline-none focus:border-blue-400"
                placeholder="Lots"
              />
            </div>
            <div>
              <label className="block text-xs text-gray-300 mb-1 font-bold">Price</label>
              <input
                type="number"
                value={price}
                onChange={(e) => setPrice(e.target.value)}
                disabled={marketPrice}
                className={`w-full bg-gray-700 border border-gray-600 rounded px-3 py-2 text-white text-sm focus:outline-none focus:border-blue-400 ${marketPrice ? 'opacity-50 cursor-not-allowed' : ''}`}
                placeholder="Enter price"
              />
            </div>
          </div>

          {/* Market Price & Market Protection Checkboxes */}
          <div className="flex flex-col gap-2">
            <label className="flex items-center space-x-2 cursor-pointer">
              <input
                type="checkbox"
                checked={marketPrice}
                onChange={(e) => setMarketPrice(e.target.checked)}
                className="w-4 h-4 accent-blue-500"
              />
              <span className="text-sm text-gray-300">Market Price</span>
            </label>
            <label className="flex items-center space-x-2 cursor-pointer" title="Paper-only flag. Broker market protection applies only in future LIVE mode.">
              <input
                type="checkbox"
                checked={marketProtection}
                onChange={(e) => setMarketProtection(e.target.checked)}
                className="w-4 h-4 accent-blue-500"
              />
              <span className="text-sm text-gray-300">Market Protection</span>
            </label>
          </div>

          {/* Trigger Price Checkbox and Input */}
          <div>
            <label className="flex items-center space-x-2 cursor-pointer mb-2">
              <input
                type="checkbox"
                checked={triggerEnabled}
                onChange={(e) => setTriggerEnabled(e.target.checked)}
                className="w-4 h-4 accent-blue-500"
              />
              <span className="text-sm text-gray-300 font-bold">Trigger Price</span>
            </label>
            {triggerEnabled && (
              <input
                type="number"
                value={triggerPrice}
                onChange={(e) => setTriggerPrice(e.target.value)}
                className="w-full bg-gray-700 border border-gray-600 rounded px-3 py-2 text-white text-sm focus:outline-none focus:border-blue-400"
                placeholder="Enter trigger price"
              />
            )}
          </div>

          {/* Price Info */}
          <div className="bg-gray-700 rounded p-3 space-y-1 text-xs">
            <div className="flex justify-between">
              <span className="text-gray-400">Spot Price</span>
              <span className="text-yellow-400 font-semibold">{spotPrice}</span>
            </div>
            <div className="flex justify-between">
              <span className="text-gray-400">Strike</span>
              <span className="text-white font-semibold">{strike}</span>
            </div>
            <div className="flex justify-between">
              <span className="text-gray-400">CE LTP</span>
              <span className="text-blue-300 font-semibold">₹{ceLTP}</span>
            </div>
            <div className="flex justify-between">
              <span className="text-gray-400">PE LTP</span>
              <span className="text-red-300 font-semibold">₹{peLTP}</span>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
};

interface StrikeRow {
  label: string;   // "S1".."S5"
  strike: number;
  open: number;
  ltp: number;
  ce: number;
  pe: number;
  change: number;
  lead: string;
  regime: string;
  indReg: string;
  tMode: string;
  tType: string;
  isATM: boolean;
  indicators?: Indicators;
}

interface Indicators {
  rsi: number | null;
  roc: number | null;
  adx: number | null;
  plusDI: number | null;
  minusDI: number | null;
  chop: number | null;
  ema: number | null;
  vwap: number | null;
  vwma: number | null;
}



const EMPTY_INDICATORS: Indicators = {
  rsi: null,
  roc: null,
  adx: null,
  plusDI: null,
  minusDI: null,
  chop: null,
  ema: null,
  vwap: null,
  vwma: null,
};



function formatIndicatorValue(value: number | null, digits = 1) {
  if (value === null || Number.isNaN(value)) {
    return '--';
  }

  return Number.isInteger(value) ? String(value) : value.toFixed(digits);
}




function centerStrikeRows(rows: StrikeRow[], centerStrike: number | null, radius = 2) {
  if (rows.length <= (radius * 2) + 1 && centerStrike === null) {
    return rows;
  }

  const centerIndex = centerStrike !== null
    ? rows.findIndex((row) => Number(row.strike) === centerStrike)
    : rows.findIndex((row) => row.isATM);

  if (centerIndex < 0) {
    return rows.slice(0, (radius * 2) + 1);
  }

  const windowSize = (radius * 2) + 1;
  let start = centerIndex - radius;
  let end = centerIndex + radius + 1;

  if (start < 0) {
    end += -start;
    start = 0;
  }
  if (end > rows.length) {
    start = Math.max(0, start - (end - rows.length));
    end = rows.length;
  }

  return rows.slice(start, end).slice(0, windowSize);
}




const StrikePricesTable = ({ className = "" }: { className?: string }) => {
  const [mounted, setMounted] = useState(false);
  const [showManualPopup, setShowManualPopup] = useState(false);
  const [manualPopupData, setManualPopupData] = useState<{ label: string; index: string; strike: string; ce: string; pe: string; spot: string } | null>(null);

  const [engineRunning, setEngineRunning] = useState<boolean | null>(null);
  const [isWarmingUp, setIsWarmingUp] = useState<boolean>(false);
  const [isLastSession, setIsLastSession] = useState<boolean>(false);
  const [lastSessionDate, setLastSessionDate] = useState<string | null>(null);
  const [engineStrikes, setEngineStrikes] = useState<StrikeRow[]>([]);
  const [selectedStrike, setSelectedStrike] = useState<number | null>(null);
  const [debugInfo, setDebugInfo] = useState<{ snapshotTs: string | null; lastBarTs: string | null; dataFreshSec: number | null; barIndex: number | null; renderTs: string | null }>({
    snapshotTs: null, lastBarTs: null, dataFreshSec: null, barIndex: null, renderTs: null,
  });

  useEffect(() => {
    setMounted(true);
  }, []);

  useEffect(() => {
    const fetchEngineSnapshot = async () => {
      try {
        const res = await fetch('/api/v1/strategy/table-snapshot?index=NIFTY');
        const data = await res.json();

        if (!data || data.status === 'engine_down') {
          setEngineRunning(false);
          setIsLastSession(false);
          setLastSessionDate(null);
          setEngineStrikes([]);
          return;
        }

        if (data.status === 'last_session' && data.data) {
          setEngineRunning(false);
          setIsLastSession(true);
          setLastSessionDate(data.last_session_date ?? null);
          if (data.data.strikes?.length > 0) {
            const mapped: StrikeRow[] = data.data.strikes.map((s: any) => ({
              label: s.label ?? '',
              strike: s.strike,
              open: s.open,
              ltp: s.ltp,
              ce: s.ce,
              pe: s.pe,
              change: s.change,
              lead: s.lead,
              regime: s.regime,
              indReg: s.indReg,
              tMode: s.tMode,
              tType: s.tType,
              isATM: s.isATM,
              indicators: {
                rsi: s.indicators?.rsi ?? null,
                roc: s.indicators?.roc ?? null,
                adx: s.indicators?.adx ?? null,
                plusDI: s.indicators?.plusDI ?? null,
                minusDI: s.indicators?.minusDI ?? null,
                chop: s.indicators?.chop ?? null,
                ema: s.indicators?.ema ?? null,
                vwap: s.indicators?.vwap ?? null,
                vwma: s.indicators?.vwma ?? null,
              },
            }));
            setEngineStrikes(mapped);
          }
          return;
        }

        if (data.status === 'success' && data.data) {
          setDebugInfo({
            snapshotTs: data.data.snapshotTs ?? null,
            lastBarTs: data.data.lastBarTs ?? null,
            dataFreshSec: data.data.dataFreshSec ?? null,
            barIndex: data.data.barIndex ?? null,
            renderTs: new Date().toISOString(),
          });
          setEngineRunning(true);
          setIsLastSession(false);
          setIsWarmingUp(data.data.isWarmingUp ?? false);
          if (data.data.strikes?.length > 0) {
            const mapped: StrikeRow[] = data.data.strikes.map((s: any) => ({
              label: s.label ?? '',
              strike: s.strike,
              open: s.open,
              ltp: s.ltp,
              ce: s.ce,
              pe: s.pe,
              change: s.change,
              lead: s.lead,
              regime: s.regime,
              indReg: s.indReg,
              tMode: s.tMode,
              tType: s.tType,
              isATM: s.isATM,
              indicators: {
                rsi: s.indicators?.rsi ?? null,
                roc: s.indicators?.roc ?? null,
                adx: s.indicators?.adx ?? null,
                plusDI: s.indicators?.plusDI ?? null,
                minusDI: s.indicators?.minusDI ?? null,
                chop: s.indicators?.chop ?? null,
                ema: s.indicators?.ema ?? null,
                vwap: s.indicators?.vwap ?? null,
                vwma: s.indicators?.vwma ?? null,
              },
            }));
            setEngineStrikes(mapped);
          } else {
            setEngineStrikes([]);
          }
        }
      } catch (err) {
        // Preserve last known state on transient errors; stale banner catches data age
      }
    };
    fetchEngineSnapshot();
    const interval = setInterval(fetchEngineSnapshot, 3000);
    return () => clearInterval(interval);
  }, []);

  if (!mounted) {

    return (
      <div className={`bg-gray-800 text-white p-4 rounded-lg shadow-lg ${className}`}>
        <div className="animate-pulse">
          <div className="h-6 bg-gray-700 rounded mb-4 w-1/3"></div>
          <div className="space-y-3">
            {Array.from({ length: 5 }).map((_, i) => (
              <div key={i} className="flex space-x-4">
                <div className="h-4 bg-gray-700 rounded flex-1"></div>
                <div className="h-4 bg-gray-700 rounded flex-1"></div>
                <div className="h-4 bg-gray-700 rounded flex-1"></div>
              </div>
            ))}
          </div>
        </div>
      </div>
    );
  }


  if (engineRunning === false && !isLastSession) {
    return (
      <div className={`border border-gray-700 bg-[#020617] rounded-md overflow-hidden ${className} flex items-center justify-center p-12`}>
        <div className="text-gray-400 text-lg font-semibold flex flex-col items-center">
          <span className="text-4xl mb-3">💤</span>
          Engine offline
        </div>
      </div>
    );
  }

  const visibleStrikeData = centerStrikeRows(engineStrikes, selectedStrike);
  const selectedStrikeRow = selectedStrike !== null
    ? engineStrikes.find((row) => Number(row.strike) === selectedStrike)
    : engineStrikes.find((row) => row.isATM);

  const displayedIndicators = selectedStrikeRow?.indicators || EMPTY_INDICATORS;
  const indicatorLabel = 'ENGINE INDICATORS';

  const fresh = debugInfo.dataFreshSec;
  const isStale = fresh !== null && fresh > 120;
  const isDegraded = fresh !== null && fresh > 300;

  return (
    <div className={`border border-gray-700 bg-[#020617] rounded-md overflow-hidden ${className}`}>
      {isLastSession && lastSessionDate && (
        <div className="px-3 py-1.5 text-[10px] font-bold text-center bg-yellow-900/50 text-yellow-300">
          Showing last session: {lastSessionDate} — Engine offline
        </div>
      )}
      {isWarmingUp && (
        <div className="px-3 py-1.5 text-[10px] font-bold text-center bg-blue-900/40 text-blue-300">
          WARMING UP — loading historical bars, indicators not yet available
        </div>
      )}
      {isStale && (
        <div className={`px-3 py-1.5 text-[10px] font-bold text-center ${isDegraded ? 'bg-red-900/60 text-red-300' : 'bg-yellow-900/50 text-yellow-300'}`}>
          {isDegraded
            ? `DEGRADED — ENGINE DATA ${fresh}s OLD. NO FRESH CANDLES.`
            : `STALE ENGINE DATA — last bar received ${fresh}s ago`}
        </div>
      )}
      <div className={`overflow-x-auto ${isDegraded ? 'opacity-40' : ''}`}>
        <table className="w-full text-[10px] border-collapse">
          <thead className="bg-[#1d4ed8]">
            <tr>
              {["STRIKE", "OPEN", "LTP", "CE", "PE", "CHANGE", "LEAD", "REGIME", "IND.REG", "T.MODE", "T.TYPE", "MANUAL"].map(h => (
                <th key={h} className="px-1 py-1 text-left font-bold text-white border-r border-blue-900 whitespace-nowrap">
                  {h}
                </th>
              ))}
            </tr>
          </thead>

          <tbody>
            {visibleStrikeData.length === 0 ? (
              <tr>
                <td colSpan={12} className="px-4 py-8 text-center text-gray-500">
                  {engineRunning === null ? 'Loading strike data...' : 'No strike data available'}
                </td>
              </tr>
            ) : visibleStrikeData.map((row, i) => {
              const isSelectedCenter = selectedStrike !== null ? Number(row.strike) === selectedStrike : row.isATM;
              return (
                <tr
                  key={i}
                  onClick={() => setSelectedStrike(Number(row.strike))}
                  className={`cursor-pointer border-t border-gray-800 transition-colors ${isSelectedCenter ? 'bg-yellow-900/40 border-yellow-600' : 'hover:bg-gray-800/50'}`}
                >
                  <td className={`px-1 py-1 font-mono ${isSelectedCenter ? 'text-yellow-300 font-bold' : 'text-gray-400'}`}>{row.strike}</td>
                  <td className="px-1 py-1 text-gray-400">{row.open}</td>
                  <td className="px-1 py-1 font-bold text-white">{row.ltp}</td>
                  <td className="px-1 py-1 text-blue-300 font-semibold">{row.ce}</td>
                  <td className="px-1 py-1 text-red-300 font-semibold">{row.pe}</td>
                  <td className={`px-1 py-1 font-bold ${row.change >= 0 ? "text-green-400" : "text-red-400"}`}>
                    {row.change >= 0 ? '+' : ''}{row.change}
                  </td>
                  <td className="px-1 py-1 text-orange-400">
                    {row.lead}
                  </td>
                  <td className={`px-1 py-1 font-bold text-center ${row.regime === 'BEARISH' ? 'text-red-400' : row.regime === 'SHORT COV' ? 'text-orange-400' : row.regime === 'BULLISH' ? 'text-green-400' : 'text-gray-400'}`}>
                    {row.regime}
                  </td>
                  <td className={`px-1 py-1 font-semibold ${row.indReg === 'Bullish' ? 'text-green-400' : row.indReg === 'Bearish' ? 'text-red-400' : row.indReg === 'Neutral' ? 'text-yellow-400' : 'text-gray-400'}`}>{row.indReg}</td>
                  <td className="px-1 py-1 text-blue-400 font-semibold">{row.tMode}</td>
                  <td className="px-1 py-1 text-green-400 font-semibold">{row.tType}</td>

                  {/* MANUAL Column */}
                  <td className="px-1 py-1">
                    <button
                      onClick={(event) => {
                        event.stopPropagation();
                        setManualPopupData({
                          label: row.label,
                          index: 'NIFTY',
                          strike: String(row.strike),
                          ce: String(row.ce),
                          pe: String(row.pe),
                          spot: '--'
                        });
                        setShowManualPopup(true);
                      }}
                      className="px-2 py-0.5 bg-green-600 hover:bg-green-700 text-white text-[10px] font-bold rounded transition-colors"
                    >
                      Trade
                    </button>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>

        {/* Manual Trade Popup */}
        {showManualPopup && (
          <ManualTradePopup
            isOpen={showManualPopup}
            onClose={() => setShowManualPopup(false)}
            label={manualPopupData?.label || ''}
            index={manualPopupData?.index || 'NIFTY'}
            strike={manualPopupData?.strike || '--'}
            ceLTP={manualPopupData?.ce || '--'}
            peLTP={manualPopupData?.pe || '--'}
            spotPrice={manualPopupData?.spot || '--'}
          />
        )}

        {/* Indicators Footer */}
        <div className="border-t border-gray-700 bg-[#020617] text-[11px] px-3 py-2">
          <div className="mb-2 flex flex-wrap items-center gap-2 text-[10px]">
            <span className={`rounded px-2 py-0.5 font-semibold bg-emerald-900/40 text-emerald-300`}>
              {indicatorLabel}
            </span>
            {selectedStrike !== null ? (
              <span className="rounded bg-blue-950/60 px-2 py-0.5 font-semibold text-blue-300">
                CENTER {selectedStrike}
              </span>
            ) : null}

          </div>
          <div className="grid grid-cols-2 gap-2 sm:grid-cols-5 xl:grid-cols-10">
            <div className="rounded border border-slate-800 bg-slate-950/60 px-2 py-1.5">
              <div className="text-[9px] font-semibold tracking-wide text-slate-500">LTP</div>
              <div className="text-sm font-bold text-white">
                {Number.isFinite(selectedStrikeRow?.ltp) ? selectedStrikeRow!.ltp.toFixed(2) : '--'}
              </div>
            </div>
            <div className="rounded border border-slate-800 bg-slate-950/60 px-2 py-1.5">
              <div className="text-[9px] font-semibold tracking-wide text-slate-500">EMA</div>
              <div className="text-sm font-bold text-purple-400">
                {formatIndicatorValue(displayedIndicators.ema, 2)}
              </div>
            </div>
            <div className="rounded border border-slate-800 bg-slate-950/60 px-2 py-1.5">
              <div className="text-[9px] font-semibold tracking-wide text-slate-500">VWAP</div>
              <div className="text-sm font-bold text-yellow-400">
                {formatIndicatorValue(displayedIndicators.vwap, 2)}
              </div>
            </div>
            <div className="rounded border border-slate-800 bg-slate-950/60 px-2 py-1.5">
              <div className="text-[9px] font-semibold tracking-wide text-slate-500">VWMA</div>
              <div className="text-sm font-bold text-sky-400">
                {formatIndicatorValue(displayedIndicators.vwma, 2)}
              </div>
            </div>
            <div className="rounded border border-slate-800 bg-slate-950/60 px-2 py-1.5">
              <div className="text-[9px] font-semibold tracking-wide text-slate-500">ROC</div>
              <div className={`text-sm font-bold ${(displayedIndicators.roc ?? 0) < 0 ? 'text-red-400' : 'text-green-400'}`}>
                {formatIndicatorValue(displayedIndicators.roc)}
              </div>
            </div>
            <div className="rounded border border-slate-800 bg-slate-950/60 px-2 py-1.5">
              <div className="text-[9px] font-semibold tracking-wide text-slate-500">RSI</div>
              <div className="text-sm font-bold text-white">
                {formatIndicatorValue(displayedIndicators.rsi)}
              </div>
            </div>
            <div className="rounded border border-slate-800 bg-slate-950/60 px-2 py-1.5">
              <div className="text-[9px] font-semibold tracking-wide text-slate-500">-DI</div>
              <div className={`text-sm font-bold ${(displayedIndicators.minusDI ?? 0) > (displayedIndicators.plusDI ?? 0) ? 'text-red-400' : 'text-slate-300'}`}>
                {formatIndicatorValue(displayedIndicators.minusDI)}
              </div>
            </div>
            <div className="rounded border border-slate-800 bg-slate-950/60 px-2 py-1.5">
              <div className="text-[9px] font-semibold tracking-wide text-slate-500">+DI</div>
              <div className={`text-sm font-bold ${(displayedIndicators.plusDI ?? 0) > (displayedIndicators.minusDI ?? 0) ? 'text-green-400' : 'text-slate-300'}`}>
                {formatIndicatorValue(displayedIndicators.plusDI)}
              </div>
            </div>
            <div className="rounded border border-slate-800 bg-slate-950/60 px-2 py-1.5">
              <div className="text-[9px] font-semibold tracking-wide text-slate-500">ADX</div>
              <div className="text-sm font-bold text-cyan-400">
                {formatIndicatorValue(displayedIndicators.adx)}
              </div>
            </div>
            <div className="rounded border border-slate-800 bg-slate-950/60 px-2 py-1.5">
              <div className="text-[9px] font-semibold tracking-wide text-slate-500">CHOP</div>
              <div className={`text-sm font-bold ${(displayedIndicators.chop ?? 0) > 61.8 ? 'text-orange-400' : 'text-slate-300'}`}>
                {formatIndicatorValue(displayedIndicators.chop)}
              </div>
            </div>
          </div>

          {/* DEBUG: live data health strip */}
          <div className="mt-2 flex flex-wrap gap-x-4 gap-y-0.5 text-[9px] text-slate-500 font-mono border-t border-slate-800 pt-1">
            <span>BAR#{debugInfo.barIndex ?? '--'}</span>
            <span>FRESH: <span className={debugInfo.dataFreshSec !== null && debugInfo.dataFreshSec > 300 ? 'text-red-400' : debugInfo.dataFreshSec !== null && debugInfo.dataFreshSec > 120 ? 'text-yellow-400' : 'text-green-400'}>{debugInfo.dataFreshSec !== null ? `${debugInfo.dataFreshSec}s` : '--'}</span></span>
            <span>LAST BAR: {debugInfo.lastBarTs ? debugInfo.lastBarTs.slice(11, 19) : '--'}</span>
            <span>SNAP: {debugInfo.snapshotTs ? debugInfo.snapshotTs.slice(11, 19) : '--'}</span>
            <span>RENDER: {debugInfo.renderTs ? debugInfo.renderTs.slice(11, 19) : '--'}</span>
          </div>
        </div>
      </div>
    </div>
  );
};

export default StrikePricesTable;
