'use client'

import React, { useState, useEffect, useRef } from 'react';
import { usePolling } from '@/hooks/usePolling';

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
  open: number | null;
  openReliable?: boolean;
  dayOpenSource?: string;
  dayOpenConfirmed?: boolean;
  dayOpenMismatch?: boolean;
  ltp: number;
  ce: number;
  pe: number;
  // LIVE-15 Task 1 — per-leg 09:15 day-open (ce_day_open/pe_day_open); null → "--"
  ceOp: number | null;
  peOp: number | null;
  change: number | null;
  lead: string;
  regime: string;
  indReg: string;
  tMode: string;
  tType: string;
  isATM: boolean;
  // Phase 1 tick-freshness gate: true when this strike's CE/PE ticks are stale →
  // LTP/CE/PE/change are NOT tick-fresh and must render as a pending/STALE state.
  tickStale?: boolean;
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




// Candle freshness is timeframe-aware. The current strategy table is 3-minute candle
// authority, so the last COMPLETED bar naturally ages up to ~one full interval (180s)
// before the next bar closes — a 120–180s-old candle is NORMAL, not stale.
//   <= CANDLE_STALE_SEC (240s)         : healthy, no banner
//   CANDLE_STALE_SEC..CANDLE_DEGRADED  : candle DELAYED banner (warn)
//   > CANDLE_DEGRADED_SEC (360s)       : candle STALE banner (degraded + dim)
const CANDLE_INTERVAL_SEC = 180;   // 3-min bar (NIFTY/BANKNIFTY/SENSEX all 3-min)
const CANDLE_GRACE_SEC = 60;
const CANDLE_STALE_SEC = CANDLE_INTERVAL_SEC + CANDLE_GRACE_SEC;   // 240
const CANDLE_DEGRADED_SEC = CANDLE_INTERVAL_SEC * 2;              // 360

// Tick-feed health — sourced from /api/v1/market-data/health (separate from candle age).
// Fields are optional: a backend that has not yet been restarted with the honest health
// fields simply omits tickFeed, in which case no tick-feed banner is shown.
interface TickFeedHealth {
  usable?: boolean;
  worstTickAgeSec?: number | null;
  allSymbolsStale?: boolean;
  subscribedStaleSymbols?: string[];
}
interface MarketDataHealth {
  tickFeed?: TickFeedHealth;
  ws?: { usable?: boolean; reconnectCount?: number; lastReconnectAt?: string | null; lastReconnectReason?: string | null };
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
  const [marketClosed, setMarketClosed] = useState<boolean>(false);
  const [tickHealth, setTickHealth] = useState<MarketDataHealth | null>(null);

  useEffect(() => {
    setMounted(true);
  }, []);

  usePolling(async () => {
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
              openReliable: s.openReliable,
              dayOpenSource: s.dayOpenSource,
              dayOpenConfirmed: s.dayOpenConfirmed,
              dayOpenMismatch: s.dayOpenMismatch,
              ltp: s.ltp,
              ce: s.ce,
              pe: s.pe,
              ceOp: s.ceOp ?? null,
              peOp: s.peOp ?? null,
              change: s.change,
              lead: s.lead,
              regime: s.regime,
              indReg: s.indReg,
              tMode: s.tMode,
              tType: s.tType,
              isATM: s.isATM,
              tickStale: s.tickStale ?? false,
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
          setMarketClosed(data.data.marketClosed ?? false);
          if (data.data.strikes?.length > 0) {
            const mapped: StrikeRow[] = data.data.strikes.map((s: any) => ({
              label: s.label ?? '',
              strike: s.strike,
              open: s.open,
              openReliable: s.openReliable,
              dayOpenSource: s.dayOpenSource,
              dayOpenConfirmed: s.dayOpenConfirmed,
              dayOpenMismatch: s.dayOpenMismatch,
              ltp: s.ltp,
              ce: s.ce,
              pe: s.pe,
              ceOp: s.ceOp ?? null,
              peOp: s.peOp ?? null,
              change: s.change,
              lead: s.lead,
              regime: s.regime,
              indReg: s.indReg,
              tMode: s.tMode,
              tType: s.tType,
              isATM: s.isATM,
              tickStale: s.tickStale ?? false,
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
  }, 3000);

  // Narrow read-only poll of backend market-data health for tick-feed status only.
  // Separate from candle freshness; never blocks table rendering and tolerates the
  // pre-honest-fields backend shape (tickFeed simply absent → no tick-feed banner).
  usePolling(async (isCancelled) => {
    try {
      const res = await fetch('/api/v1/market-data/health?index=NIFTY');
      const data = await res.json();
      if (!isCancelled() && data && data.data) {
        setTickHealth({ tickFeed: data.data.tickFeed, ws: data.data.ws });
      }
    } catch {
      // ignore — keep last known tick-feed state; table rendering is unaffected
    }
  }, 5000);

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
  // Timeframe-aware candle freshness (3-min bars). 120–180s old is NORMAL — no banner.
  const isCandleDelayed = fresh !== null && fresh > CANDLE_STALE_SEC && fresh <= CANDLE_DEGRADED_SEC;
  const isCandleStale = fresh !== null && fresh > CANDLE_DEGRADED_SEC;

  // Tick-feed health — independent of candle age. Only warn during an open session when
  // the backend honestly reports the feed unusable / all subscribed symbols stale.
  const tf = tickHealth?.tickFeed;
  const tickFeedUnusable = (
    engineRunning === true && !marketClosed && tf !== undefined
    && (tf.usable === false || tf.allSymbolsStale === true)
  );
  const tickWorstAge = tf?.worstTickAgeSec ?? null;
  const tickStaleCount = tf?.subscribedStaleSymbols?.length ?? null;
  const tickReconnects = tickHealth?.ws?.reconnectCount ?? null;
  const tickReconnectReason = tickHealth?.ws?.lastReconnectReason ?? null;
  const tickDetail = [
    tickWorstAge !== null ? `worst tick ${Math.round(tickWorstAge)}s` : null,
    tickStaleCount !== null ? `${tickStaleCount} stale symbols` : null,
    tickReconnects ? `reconnects ${tickReconnects}` : null,
    tickReconnectReason ? `last: ${tickReconnectReason}` : null,
  ].filter(Boolean).join(' · ');

  return (
    <div className={`tk-table-wrap overflow-hidden ${className}`}>

      {/* Session / warming / stale banners */}
      {isLastSession && lastSessionDate && (
        <div className="px-3 py-1.5 text-[10px] font-bold text-center border-b"
          style={{ background: 'var(--tk-warn-soft)', color: 'var(--tk-warn)', borderColor: 'var(--tk-warn-border)' }}>
          Showing last session: {lastSessionDate} — Engine offline
        </div>
      )}
      {isWarmingUp && (
        <div className="px-3 py-1.5 text-[10px] font-bold text-center border-b"
          style={{ background: 'var(--tk-accent-soft)', color: 'var(--tk-accent)', borderColor: 'var(--tk-accent-ring)' }}>
          WARMING UP — loading historical bars, indicators not yet available
        </div>
      )}
      {/* Candle freshness — timeframe-aware; separate from tick-feed health */}
      {(isCandleDelayed || isCandleStale) && (
        <div className="px-3 py-1.5 text-[10px] font-bold text-center border-b"
          style={isCandleStale
            ? { background: 'var(--tk-down-soft)', color: 'var(--tk-down)', borderColor: 'var(--tk-down-border)' }
            : { background: 'var(--tk-warn-soft)', color: 'var(--tk-warn)', borderColor: 'var(--tk-warn-border)' }}>
          {isCandleStale
            ? `CANDLE DATA STALE — last completed bar ${fresh}s ago`
            : `CANDLE DATA DELAYED — last completed bar ${fresh}s ago`}
        </div>
      )}

      {/* Tick-feed health — live LTP/P&L/fill-price freshness (independent of candle age) */}
      {tickFeedUnusable && (
        <div className="px-3 py-1.5 text-[10px] font-bold text-center border-b"
          style={{ background: 'var(--tk-down-soft)', color: 'var(--tk-down)', borderColor: 'var(--tk-down-border)' }}>
          TICK FEED STALE — live LTP/P&amp;L/fill prices may be stale
          {tickDetail ? ` (${tickDetail})` : ''}
        </div>
      )}

      <div className={`overflow-x-auto${isCandleStale ? ' opacity-40' : ''}`}>
        <table className="w-full border-collapse">
          <thead>
            <tr>
              {['STRIKE','OPEN','LTP','CE','PE','CE OP','PE OP','CHG','LEAD','REGIME','IND','T.MODE','T.TYPE','MANUAL'].map(h => (
                <th key={h} className="tk-th">{h}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {visibleStrikeData.length === 0 ? (
              <tr>
                <td colSpan={14} className="px-4 py-8 text-center text-sm"
                  style={{ color: 'var(--tk-fg-3)', fontFamily: 'var(--tk-font-sans)' }}>
                  {engineRunning === null ? 'Loading strike data…' : 'No strike data available'}
                </td>
              </tr>
            ) : visibleStrikeData.map((row, i) => {
              const isSelectedCenter = selectedStrike !== null ? Number(row.strike) === selectedStrike : row.isATM;
              const isAtm = row.isATM;
              const rowBg = isSelectedCenter
                ? { background: 'rgba(245,158,11,0.10)', boxShadow: 'inset 3px 0 0 var(--amber)' }
                : {};

              const regimeColor = row.regime === 'BEARISH' ? 'var(--tk-down)'
                : row.regime === 'SHORT COV' ? 'var(--tk-warn)'
                : row.regime === 'BULLISH' ? 'var(--tk-up)'
                : 'var(--tk-fg-3)';
              const indRegColor = row.indReg === 'Bullish' ? 'var(--tk-up)'
                : row.indReg === 'Bearish' ? 'var(--tk-down)'
                : row.indReg === 'Neutral' ? 'var(--tk-warn)'
                : 'var(--tk-fg-3)';

              // Phase 1: when this strike's ticks are stale, do NOT show stale numeric
              // LTP/CE/PE/change as trusted — render a pending/STALE state instead.
              const stale = row.tickStale === true;

              return (
                <tr key={i} onClick={() => setSelectedStrike(Number(row.strike))}
                  className={`cursor-pointer ${isAtm ? 'tk-tr-atm' : ''}`}
                  style={rowBg}>
                  <td className="tk-td" style={{ fontFamily: 'var(--tk-font-sans)' }}>
                    <span className="font-semibold" style={{ color: isSelectedCenter ? 'var(--tk-warn)' : 'var(--tk-fg-1)' }}>
                      {row.strike}
                    </span>
                    {isAtm && (
                      <span className="ml-1.5 tk-pill tk-pill-warn" style={{ fontSize: 8, verticalAlign: 'middle' }}>ATM</span>
                    )}
                  </td>
                  <td className="tk-td" style={{ color: 'var(--tk-fg-3)' }}>
                    {row.open == null ? '—' : row.open}
                  </td>
                  <td className="tk-td font-semibold" style={{ color: stale ? 'var(--tk-warn)' : 'var(--tk-fg-1)' }}>
                    {stale ? (
                      <span className="tk-pill tk-pill-warn" style={{ fontSize: 8 }} title="Live tick feed stale — value not trusted">STALE</span>
                    ) : row.ltp}
                  </td>
                  <td className="tk-td" style={{ color: stale ? 'var(--tk-fg-4)' : 'var(--tk-accent)' }}>{stale ? '—' : row.ce}</td>
                  <td className="tk-td" style={{ color: stale ? 'var(--tk-fg-4)' : 'var(--tk-down)' }}>{stale ? '—' : row.pe}</td>
                  {/* LIVE-15 Task 1 — per-leg 09:15 day-open (ce_day_open/pe_day_open).
                      Observability only, NOT tick-stale gated (fixed session value). */}
                  <td className="tk-td" style={{ color: 'var(--tk-fg-3)' }}>{row.ceOp == null ? '--' : row.ceOp}</td>
                  <td className="tk-td" style={{ color: 'var(--tk-fg-3)' }}>{row.peOp == null ? '--' : row.peOp}</td>
                  <td className="tk-td font-semibold"
                    style={{ color: stale ? 'var(--tk-fg-4)' : row.change == null ? 'var(--tk-fg-4)' : row.change >= 0 ? 'var(--tk-up)' : 'var(--tk-down)' }}>
                    {stale ? '—' : row.change == null ? '—' : `${row.change >= 0 ? '+' : ''}${row.change}`}
                  </td>
                  <td className="tk-td" style={{ color: 'var(--tk-warn)' }}>{row.lead}</td>
                  <td className="tk-td">
                    <span className="tk-pill" style={{ fontSize: 9,
                      background: row.regime === 'BEARISH' ? 'var(--tk-down-soft)' : row.regime === 'BULLISH' ? 'var(--tk-up-soft)' : 'var(--tk-warn-soft)',
                      borderColor: row.regime === 'BEARISH' ? 'var(--tk-down-border)' : row.regime === 'BULLISH' ? 'var(--tk-up-border)' : 'var(--tk-warn-border)',
                      color: regimeColor }}>
                      {row.regime}
                    </span>
                  </td>
                  <td className="tk-td font-semibold" style={{ color: indRegColor }}>{row.indReg}</td>
                  <td className="tk-td" style={{ color: 'var(--tk-accent)' }}>{row.tMode}</td>
                  <td className="tk-td" style={{ color: 'var(--tk-up)' }}>{row.tType}</td>
                  <td className="tk-td">
                    <button
                      onClick={(event) => {
                        event.stopPropagation();
                        setManualPopupData({
                          label: row.label, index: 'NIFTY',
                          strike: String(row.strike), ce: String(row.ce), pe: String(row.pe), spot: '--'
                        });
                        setShowManualPopup(true);
                      }}
                      className="trade-btn">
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
        <div className="border-t" style={{ borderColor: 'var(--tk-border-1)', background: 'var(--tk-bg-1)' }}>
          <div className="strike-foot-head">
            <span className="badge-en">{indicatorLabel}</span>
            {selectedStrike !== null && (
              <span className="badge-ctr">CTR {selectedStrike}</span>
            )}
          </div>
          <div className="strike-foot-grid">
            {([
              { k: 'LTP',  v: Number.isFinite(selectedStrikeRow?.ltp) ? selectedStrikeRow!.ltp.toFixed(2) : '--', tone: '' },
              { k: 'EMA',  v: formatIndicatorValue(displayedIndicators.ema, 2), tone: 'violet' },
              { k: 'VWAP', v: formatIndicatorValue(displayedIndicators.vwap, 2), tone: 'amber' },
              { k: 'VWMA', v: formatIndicatorValue(displayedIndicators.vwma, 2), tone: 'accent' },
              { k: 'ROC',  v: formatIndicatorValue(displayedIndicators.roc), tone: (displayedIndicators.roc ?? 0) < 0 ? 'bear' : 'bull' },
              { k: 'RSI',  v: formatIndicatorValue(displayedIndicators.rsi), tone: '' },
              { k: '-DI',  v: formatIndicatorValue(displayedIndicators.minusDI), tone: (displayedIndicators.minusDI ?? 0) > (displayedIndicators.plusDI ?? 0) ? 'bear' : 'muted' },
              { k: '+DI',  v: formatIndicatorValue(displayedIndicators.plusDI), tone: (displayedIndicators.plusDI ?? 0) > (displayedIndicators.minusDI ?? 0) ? 'bull' : 'muted' },
              { k: 'ADX',  v: formatIndicatorValue(displayedIndicators.adx), tone: 'accent' },
              { k: 'CHOP', v: formatIndicatorValue(displayedIndicators.chop), tone: (displayedIndicators.chop ?? 0) > 61.8 ? 'amber' : 'muted' },
            ] as const).map(item => (
              <div key={item.k} className="strike-foot-cell">
                <div className="k">{item.k}</div>
                <div className={`v${item.tone ? ` ${item.tone}` : ''}`}>{item.v}</div>
              </div>
            ))}
          </div>

          {/* Diagnostic strip */}
          <div className="strike-foot-diag">
            <span>BAR#{debugInfo.barIndex ?? '--'}</span>
            <span>FRESH: <span style={{
              color: debugInfo.dataFreshSec !== null && debugInfo.dataFreshSec > CANDLE_DEGRADED_SEC ? 'var(--bear)'
                : debugInfo.dataFreshSec !== null && debugInfo.dataFreshSec > CANDLE_STALE_SEC ? 'var(--amber)'
                : 'var(--bull)'
            }}>{debugInfo.dataFreshSec !== null ? `${debugInfo.dataFreshSec}s` : '--'}</span></span>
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
