'use client'

import { usePolling } from '@/hooks/usePolling';
import React, { useState, useEffect, useRef, useCallback } from 'react';
import { getChartDataRaw } from '@/services/history';

interface ChartCandle {
  timestamp: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
}

interface ChartIndicator {
  timestamp: string;
  ema: number | null;
  vwap: number | null;
  vwma: number | null;
  supertrend: number | null;
  supertrendDir: number | null;
  rsi: number | null;
  roc: number | null;
  plusDI: number | null;
  minusDI: number | null;
  adx: number | null;
  chop: number | null;
}

interface VisualsConfig {
  showEma20: boolean;
  showVwap: boolean;
  showVwma: boolean;
  showSupertrend: boolean;
  showMomentumLabels: boolean;
  showDirectionalLabels: boolean;
  emaLength?: number;
  vwmaLength?: number;
}

interface ChartLabel {
  time: string;
  type: 'momentum' | 'directional';
  text: string;
  position: 'aboveBar' | 'belowBar';
  color: string;
  shape: 'arrowUp' | 'arrowDown' | 'circle';
}

interface SnapIndicators {
  ema?: number | null;
  vwap?: number | null;
  vwma?: number | null;
  rsi?: number | null;
  roc?: number | null;
  plusDI?: number | null;
  minusDI?: number | null;
  adx?: number | null;
  chop?: number | null;
  supertrend?: number | null;
  supertrendDir?: number | null;
}

interface SnapPrices {
  close?: number | null;
  ceClose?: number | null;
  peClose?: number | null;
  dayOpen?: number | null;
  ceDayOpen?: number | null;
  peDayOpen?: number | null;
}

interface EntrySnapshot {
  event: 'ENTRY';
  version: number;
  timestamp: string;
  direction: string;
  entryPrice: number;
  lots: number;
  lotSize: number;
  signalType?: string;
  trig?: string;
  prevRegime?: string;
  tMode?: string;
  tType?: string;
  calcMode?: string;
  prices?: SnapPrices;
  indicators?: SnapIndicators;
  gates?: Record<string, boolean>;
}

interface ExitSnapshot {
  event: 'EXIT';
  version: number;
  timestamp: string;
  direction: string;
  entryPrice: number;
  exitPrice: number;
  points: number;
  realizedPnl: number;
  exitReason: string;
  prices?: SnapPrices;
  indicators?: SnapIndicators;
}

interface TradeMarkerDetails {
  event: 'ENTRY' | 'EXIT';
  side: 'SHORT' | 'LONG';
  label: string;
  strike?: number;
  // Entry fields
  entryTime?: string;
  entryPrice?: number;
  signalType?: string;
  prevRegime?: string;
  lots?: number;
  lotSize?: number;
  source?: string;
  executionScore?: number;
  // Exit fields
  exitTime?: string;
  exitPrice?: number;
  exitReason?: string;
  realizedPnl?: number;
  points?: number;
  // Shared
  conditionSummary?: string;
  conditions: Array<{ name: string; passed: boolean; source?: string }>;
  // Phase 3 — backend snapshot
  snapshot?: EntrySnapshot | ExitSnapshot | null;
}

interface TradeMarker {
  time: string;
  type: 'SHORT_ENTRY' | 'SHORT_EXIT' | 'LONG_ENTRY' | 'LONG_EXIT';
  text: string;
  price: number;
  direction: 'SHORT' | 'LONG';
  reason?: string | null;
  tradeId?: string;
  details?: TradeMarkerDetails;
}

interface ChartData {
  index: string;
  label: string;
  strikePrice?: number;
  timeframeMins: number;
  totalBars: number;
  candles: ChartCandle[];
  indicators: ChartIndicator[];
  labels?: ChartLabel[];
  tradeMarkers?: TradeMarker[];
  visuals: VisualsConfig;
}

const TRADE_MARKER_STYLES: Record<TradeMarker['type'], {
  position: 'aboveBar' | 'belowBar';
  shape: 'arrowUp' | 'arrowDown' | 'circle';
  color: string;
}> = {
  SHORT_ENTRY: { position: 'aboveBar',  shape: 'arrowDown', color: '#ef4444' },
  SHORT_EXIT:  { position: 'belowBar',  shape: 'circle',    color: '#fb923c' },
  LONG_ENTRY:  { position: 'belowBar',  shape: 'arrowUp',   color: '#22c55e' },
  LONG_EXIT:   { position: 'aboveBar',  shape: 'circle',    color: '#fb923c' },
};

const toUnixSec = (iso: string): number => Math.floor(new Date(iso).getTime() / 1000);

/**
 * Chart height from container WIDTH (not viewport width) — the container is what
 * actually constrains the drawing, and it is already observed by a ResizeObserver,
 * so this needs no window listener and no extra state. Replaces a hardcoded 320px
 * that applied at every size: too tall for a phone, far too short for a desktop.
 */
const chartHeightFor = (width: number): number =>
  width < 640 ? 300 : width < 1024 ? 360 : 440;

/** Hoisted out of TradingChart so CandleCountdown can use it. Same formatting. */
const formatCountdown = (s: number) => {
  const m = Math.floor(s / 60);
  return `${m}:${(s % 60).toString().padStart(2, '0')}`;
};

/**
 * Countdown to the next 3-min candle close.
 *
 * PERFORMANCE: this owns its own 1s interval deliberately. It used to be
 * `countdown` state on TradingChart itself, which meant the parent re-rendered
 * ONCE PER SECOND — re-running the whole subtree including the executed-trade
 * log and every expanded detail block, all to repaint four characters. Isolating
 * the ticking state here means the second-by-second render is scoped to this
 * span, and nothing else in the chart re-renders between data fetches. That is
 * strictly better than memoising the children, which would still re-render the
 * parent and merely skip the subtrees.
 */
const CandleCountdown = React.memo(function CandleCountdown() {
  const [countdown, setCountdown] = useState(0);
  usePolling(() => {
    const now = new Date();
    const elapsed = (now.getMinutes() % 3) * 60 + now.getSeconds();
    setCountdown(180 - (elapsed % 180));
  }, 1000, { enabled: true });

  return (
    <div className="flex items-baseline gap-1.5 leading-none">
      <span className="text-[10px] uppercase tracking-wide text-gray-500">Next</span>
      <span className="text-sm font-bold text-cyan-400 font-mono">{formatCountdown(countdown)}</span>
    </div>
  );
});

const TradingChart = ({ className = "", style = {} }: { className?: string; style?: React.CSSProperties }) => {
  const [activeIndex, setActiveIndex] = useState<'NIFTY' | 'SENSEX' | 'BANKNIFTY'>('NIFTY');
  const [activeLabel, setActiveLabel] = useState<'S1' | 'S2' | 'S3' | 'S4' | 'S5'>('S3');
  const [chartData, setChartData] = useState<ChartData | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [mounted, setMounted] = useState(false);
  // `countdown` moved into <CandleCountdown/> — it ticked every second and took
  // the whole component's render with it. See the component's note above.
  const [selectedMarkerKey, setSelectedMarkerKey] = useState<string | null>(null);

  const chartContainerRef = useRef<HTMLDivElement>(null);
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const chartRef = useRef<any>(null);

  useEffect(() => { setMounted(true); }, []);

  const fetchChartData = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await getChartDataRaw(activeIndex, activeLabel, 125);
      if (res.status === 404) {
        setError('Engine not running');
        setChartData(null);
        return;
      }
      const json = await res.json();
      if (json.status === 'success') {
        setChartData(json.data);
      } else {
        setError(json.detail || 'Failed to fetch chart data');
      }
    } catch {
      setError('Cannot reach backend');
    } finally {
      setLoading(false);
    }
  }, [activeIndex, activeLabel]);

  useEffect(() => {
    if (mounted) fetchChartData();
  }, [mounted, fetchChartData]);

  // Build/rebuild chart when data changes
  useEffect(() => {
    if (!mounted || !chartContainerRef.current || !chartData || chartData.candles.length === 0) {
      return;
    }

    let cancelled = false;

    const init = async () => {
      const { createChart, ColorType, CrosshairMode, LineStyle } = await import('lightweight-charts');
      if (cancelled) return;

      // Tear down previous instance
      if (chartRef.current) {
        chartRef.current.remove();
        chartRef.current = null;
      }

      const container = chartContainerRef.current!;
      // eslint-disable-next-line @typescript-eslint/no-explicit-any
      const istFormatter = (time: any): string => {
        const date = new Date((time as number) * 1000);
        return date.toLocaleTimeString('en-IN', {
          timeZone: 'Asia/Kolkata',
          hour: '2-digit',
          minute: '2-digit',
          hour12: false,
        });
      };

      const chart = createChart(container, {
        layout: {
          background: { type: ColorType.Solid, color: '#0f172a' },
          textColor: '#94a3b8',
        },
        grid: {
          vertLines: { color: '#1e293b' },
          horzLines: { color: '#1e293b' },
        },
        crosshair: { mode: CrosshairMode.Normal },
        rightPriceScale: { borderColor: '#374151' },
        timeScale: {
          borderColor: '#374151',
          timeVisible: true,
          secondsVisible: false,
          tickMarkFormatter: istFormatter,
        },
        localization: {
          timeFormatter: istFormatter,
        },
        width: container.clientWidth,
        height: chartHeightFor(container.clientWidth),
      });

      chartRef.current = chart;

      // Candlestick series
      const candleSeries = chart.addCandlestickSeries({
        upColor: '#22c55e',
        downColor: '#ef4444',
        borderUpColor: '#22c55e',
        borderDownColor: '#ef4444',
        wickUpColor: '#22c55e',
        wickDownColor: '#ef4444',
      });
      candleSeries.setData(
        chartData.candles.map(c => ({
          // lightweight-charts requires UTCTimestamp (number)
          time: toUnixSec(c.timestamp) as unknown as import('lightweight-charts').UTCTimestamp,
          open: c.open ?? 0,
          high: c.high ?? 0,
          low: c.low ?? 0,
          close: c.close ?? 0,
        }))
      );

      // Merge backend annotation labels (Mom./Dir.) with executed trade markers.
      // Both sets are backend-owned. lightweight-charts requires ascending time order.
      type LWMarker = {
        time: import('lightweight-charts').UTCTimestamp;
        position: import('lightweight-charts').SeriesMarkerPosition;
        shape: import('lightweight-charts').SeriesMarkerShape;
        color: string;
        text: string;
      };
      const allMarkers: LWMarker[] = [];

      for (const l of (chartData.labels ?? [])) {
        allMarkers.push({
          time: toUnixSec(l.time) as unknown as import('lightweight-charts').UTCTimestamp,
          position: l.position as import('lightweight-charts').SeriesMarkerPosition,
          shape: l.shape as import('lightweight-charts').SeriesMarkerShape,
          color: l.color,
          text: l.text,
        });
      }

      for (const m of (chartData.tradeMarkers ?? [])) {
        const style = TRADE_MARKER_STYLES[m.type];
        allMarkers.push({
          time:     toUnixSec(m.time) as unknown as import('lightweight-charts').UTCTimestamp,
          position: style.position,
          shape:    style.shape,
          color:    style.color,
          text:     m.text,
        });
      }

      if (allMarkers.length > 0) {
        allMarkers.sort((a, b) => (a.time as number) - (b.time as number));
        candleSeries.setMarkers(allMarkers);
      }

      const v = chartData.visuals;
      const indMap = new Map(chartData.indicators.map(ind => [ind.timestamp, ind]));
      const aligned = chartData.candles.map(c => indMap.get(c.timestamp) ?? null);

      // EMA overlay
      if (v.showEma20) {
        const emaSeries = chart.addLineSeries({ color: '#3b82f6', lineWidth: 1, title: 'EMA' });
        emaSeries.setData(
          aligned
            .filter((ind): ind is ChartIndicator => ind !== null && ind.ema !== null)
            .map(ind => ({
              time: toUnixSec(ind.timestamp) as unknown as import('lightweight-charts').UTCTimestamp,
              value: ind.ema!,
            }))
        );
      }

      // VWAP overlay
      if (v.showVwap) {
        const vwapSeries = chart.addLineSeries({ color: '#a855f7', lineWidth: 1, title: 'VWAP' });
        vwapSeries.setData(
          aligned
            .filter((ind): ind is ChartIndicator => ind !== null && ind.vwap !== null)
            .map(ind => ({
              time: toUnixSec(ind.timestamp) as unknown as import('lightweight-charts').UTCTimestamp,
              value: ind.vwap!,
            }))
        );
      }

      // VWMA overlay
      if (v.showVwma) {
        const vwmaSeries = chart.addLineSeries({ color: '#f59e0b', lineWidth: 1, title: 'VWMA' });
        vwmaSeries.setData(
          aligned
            .filter((ind): ind is ChartIndicator => ind !== null && ind.vwma !== null)
            .map(ind => ({
              time: toUnixSec(ind.timestamp) as unknown as import('lightweight-charts').UTCTimestamp,
              value: ind.vwma!,
            }))
        );
      }

      // SuperTrend overlay
      if (v.showSupertrend) {
        const stSeries = chart.addLineSeries({
          color: '#ec4899',
          lineWidth: 2,
          lineStyle: LineStyle.Dashed,
          title: 'ST',
        });
        stSeries.setData(
          aligned
            .filter((ind): ind is ChartIndicator => ind !== null && ind.supertrend !== null)
            .map(ind => ({
              time: toUnixSec(ind.timestamp) as unknown as import('lightweight-charts').UTCTimestamp,
              value: ind.supertrend!,
            }))
        );
      }

      // Responsive resize. Height now tracks width too (chartHeightFor) — without
      // this, dragging a window across a breakpoint would keep the height chosen
      // at mount, e.g. a 440px desktop chart left towering over a 500px viewport.
      const ro = new ResizeObserver(entries => {
        if (!cancelled && entries.length > 0) {
          const w = entries[0].contentRect.width;
          chart.applyOptions({ width: w, height: chartHeightFor(w) });
        }
      });
      ro.observe(container);

      // Store cleanup handle on the chart object so the outer cleanup can call it
      (chart as unknown as { _ro: ResizeObserver })._ro = ro;
    };

    init();

    return () => {
      cancelled = true;
      if (chartRef.current) {
        const ro = (chartRef.current as unknown as { _ro?: ResizeObserver })._ro;
        ro?.disconnect();
        chartRef.current.remove();
        chartRef.current = null;
      }
    };
  }, [mounted, chartData]);

  const latest = chartData?.indicators[chartData.indicators.length - 1] ?? null;
  const latestClose = chartData?.candles[chartData.candles.length - 1]?.close ?? null;

  if (!mounted) {
    return (
      <div className={`${className} bg-[#0f172a] border border-gray-700 rounded-lg`} style={style}>
        <div className="p-4 text-center text-gray-400">Loading chart...</div>
      </div>
    );
  }

  return (
    <div className={`bg-[#0f172a] border border-gray-700 rounded-lg overflow-hidden ${className}`} style={style}>
      {/* Header.

          Layout only — every control below keeps the exact state and handler it
          had before. Previously all three groups sat in one
          `justify-between flex-wrap` row, so at mid widths the selectors and the
          status cluster wrapped unpredictably and the price/countdown could jump
          to a second line. Now: an identity line (what am I looking at + the live
          number) and a controls line (what do I want to look at + refresh), each
          with a fixed reading order. */}
      <div className="bg-[#1e293b] px-3 py-2.5 border-b border-gray-700 space-y-2.5">

        {/* Identity + live readout */}
        <div className="flex items-baseline justify-between gap-3 flex-wrap">
          <div className="flex items-baseline gap-2 min-w-0">
            <span className="text-sm font-semibold text-white truncate">
              {activeIndex} {activeLabel}{activeLabel === 'S3' ? ' ATM' : ''} Straddle
            </span>
            {chartData?.strikePrice && (
              <span className="text-xs text-gray-400 shrink-0">₹{chartData.strikePrice.toLocaleString()}</span>
            )}
          </div>

          <div className="flex items-center gap-3 shrink-0">
            {!loading && !error && latestClose !== null && (
              <span className="text-base font-bold text-white font-mono leading-none">
                {latestClose.toLocaleString()}
              </span>
            )}
            <CandleCountdown />
          </div>
        </div>

        {/* Controls */}
        <div className="flex items-center justify-between gap-3 flex-wrap">
          <div className="flex items-center gap-3 flex-wrap">

            {/* Index selector */}
            <div className="flex gap-1">
              {(['NIFTY', 'SENSEX', 'BANKNIFTY'] as const).map(idx => (
                <button
                  key={idx}
                  onClick={() => setActiveIndex(idx)}
                  className={`px-2.5 py-1 text-[11px] font-semibold rounded transition-colors ${
                    activeIndex === idx ? 'bg-blue-600 text-white' : 'bg-gray-700 text-gray-300 hover:bg-gray-600'
                  }`}
                >
                  {idx}
                </button>
              ))}
            </div>

            <span className="w-px h-4 bg-gray-600 hidden sm:block" />

            {/* Strike selector — S3 is ATM by definition (never inferred from spot) */}
            <div className="flex gap-1">
              {(['S1', 'S2', 'S3', 'S4', 'S5'] as const).map(lbl => (
                <button
                  key={lbl}
                  onClick={() => setActiveLabel(lbl)}
                  title={lbl === 'S3' ? 'S3 is always ATM' : `Strike ${lbl}`}
                  className={`px-2 py-1 text-[11px] font-semibold rounded transition-colors ${
                    activeLabel === lbl
                      ? lbl === 'S3' ? 'bg-orange-600 text-white' : 'bg-green-700 text-white'
                      : 'bg-gray-700 text-gray-300 hover:bg-gray-600'
                  }`}
                >
                  {lbl}{lbl === 'S3' ? ' ATM' : ''}
                </button>
              ))}
            </div>
          </div>

          {/* Status + refresh */}
          <div className="flex items-center gap-2.5 shrink-0">
            {loading && <span className="text-[11px] text-yellow-400 animate-pulse">Loading…</span>}
            {!loading && error && <span className="text-[11px] text-red-400">{error}</span>}
            {!loading && !error && chartData && (
              <span className="text-[11px] text-gray-400 font-mono">
                {chartData.totalBars} bars · {chartData.timeframeMins}m
              </span>
            )}
            <button
              onClick={fetchChartData}
              disabled={loading}
              className="px-2.5 py-1 text-[11px] bg-gray-700 hover:bg-gray-600 disabled:opacity-50 text-white rounded transition-colors"
            >
              Refresh
            </button>
          </div>
        </div>
      </div>

      {/* ── Modular body ────────────────────────────────────────────────────
          At xl+ the chart takes the left column and its metadata (indicator
          readout + executed trades) moves into a fixed 320px right column.
          Below xl everything stacks exactly as before.

          Why: the readout and trade log used to sit UNDER the chart at full
          width, so on a desktop they consumed the vertical space the candles
          needed, and a long trade log pushed the chart off-screen entirely.
          Side-by-side, the chart keeps its height and the log scrolls in its
          own column.

          `min-w-0` on the chart column is load-bearing: without it the grid
          track resolves to the canvas's intrinsic width and overflows instead
          of shrinking. The existing ResizeObserver re-fits width AND height
          (chartHeightFor) when the column width changes, so no extra wiring. */}
      <div className="xl:grid xl:grid-cols-[minmax(0,1fr)_320px]">
        <div className="min-w-0 xl:border-r xl:border-gray-700">

      {/* Chart area */}
      {error ? (
        <div className="h-80 flex flex-col items-center justify-center text-gray-400 gap-2">
          <span className="text-sm">
            {error === 'Engine not running'
              ? 'Start the engine to view straddle chart data.'
              : error}
          </span>
          <button
            onClick={fetchChartData}
            className="px-3 py-1 text-xs bg-gray-700 hover:bg-gray-600 text-white rounded"
          >
            Retry
          </button>
        </div>
      ) : (
        <div ref={chartContainerRef} className="w-full" />
      )}

        </div>

        {/* Right column at xl+, stacked below the chart under it. Scrolls
            independently so a long trade log never dictates the card height. */}
        <aside className="min-w-0 xl:max-h-[560px] xl:overflow-y-auto">

      {/* Indicator summary panel */}
      {latest && !error && (
        <div className="bg-[#1e293b] border-t border-gray-700 xl:border-t-0 p-3">
          {/* Overlay legend with current values */}
          {chartData?.visuals && (
            <div className="flex gap-4 text-xs mb-2 flex-wrap">
              {chartData.visuals.showEma20 && (
                <span className="flex items-center gap-1">
                  <span className="inline-block w-3 h-0.5 bg-blue-500" />
                  <span className="text-gray-400">EMA{chartData.visuals.emaLength ? `(${chartData.visuals.emaLength})` : ''}</span>
                  <span className="text-blue-400 font-semibold">{latest?.ema?.toFixed(1) ?? '--'}</span>
                </span>
              )}
              {chartData.visuals.showVwap && (
                <span className="flex items-center gap-1">
                  <span className="inline-block w-3 h-0.5 bg-purple-500" />
                  <span className="text-gray-400">VWAP</span>
                  <span className="text-purple-400 font-semibold">{latest?.vwap?.toFixed(1) ?? '--'}</span>
                </span>
              )}
              {chartData.visuals.showVwma && (
                <span className="flex items-center gap-1">
                  <span className="inline-block w-3 h-0.5 bg-yellow-500" />
                  <span className="text-gray-400">VWMA{chartData.visuals.vwmaLength ? `(${chartData.visuals.vwmaLength})` : ''}</span>
                  <span className="text-yellow-400 font-semibold">{latest?.vwma?.toFixed(1) ?? '--'}</span>
                </span>
              )}
              {chartData.visuals.showSupertrend && (
                <span className="flex items-center gap-1">
                  <span className="inline-block w-3 h-0.5 bg-pink-500" />
                  <span className="text-gray-400">ST</span>
                  <span className="text-pink-400 font-semibold">{latest?.supertrend?.toFixed(1) ?? '--'}</span>
                </span>
              )}
            </div>
          )}

          {/* 4 columns while full-width (lg, stacked); back to 2 at xl+ where
              this block lives in the 320px right column and 4 would crush. */}
          <div className="grid grid-cols-2 lg:grid-cols-4 xl:grid-cols-2 gap-x-4 gap-y-1 text-xs">
            <div className="space-y-1">
              <div className="flex justify-between">
                <span className="text-gray-400">EMA:</span>
                <span className="text-blue-400 font-semibold">{latest.ema?.toFixed(1) ?? '--'}</span>
              </div>
              <div className="flex justify-between">
                <span className="text-gray-400">RSI:</span>
                <span className={`font-semibold ${
                  latest.rsi === null ? 'text-gray-500'
                  : latest.rsi > 70 ? 'text-red-400'
                  : latest.rsi < 30 ? 'text-green-400'
                  : 'text-yellow-400'
                }`}>
                  {latest.rsi?.toFixed(1) ?? '--'}
                </span>
              </div>
            </div>

            <div className="space-y-1">
              <div className="flex justify-between">
                <span className="text-gray-400">ADX:</span>
                <span className="text-cyan-400 font-semibold">{latest.adx?.toFixed(1) ?? '--'}</span>
              </div>
              <div className="flex justify-between">
                <span className="text-gray-400">+DI:</span>
                <span className="text-green-400 font-semibold">{latest.plusDI?.toFixed(1) ?? '--'}</span>
              </div>
            </div>

            <div className="space-y-1">
              <div className="flex justify-between">
                <span className="text-gray-400">-DI:</span>
                <span className="text-red-400 font-semibold">{latest.minusDI?.toFixed(1) ?? '--'}</span>
              </div>
              <div className="flex justify-between">
                <span className="text-gray-400">ROC:</span>
                <span className={`font-semibold ${
                  latest.roc === null ? 'text-gray-500' : latest.roc >= 0 ? 'text-green-400' : 'text-red-400'
                }`}>
                  {latest.roc?.toFixed(2) ?? '--'}
                </span>
              </div>
            </div>

            <div className="space-y-1">
              <div className="flex justify-between">
                <span className="text-gray-400">VWAP:</span>
                <span className="text-purple-400 font-semibold">{latest.vwap?.toFixed(1) ?? '--'}</span>
              </div>
              <div className="flex justify-between">
                <span className="text-gray-400">VWMA:</span>
                <span className="text-yellow-400 font-semibold">{latest.vwma?.toFixed(1) ?? '--'}</span>
              </div>
              <div className="flex justify-between">
                <span className="text-gray-400">CHOP:</span>
                <span className={`font-semibold ${
                  latest.chop === null ? 'text-gray-500'
                  : latest.chop > 61.8 ? 'text-gray-400'
                  : 'text-orange-400'
                }`}>
                  {latest.chop?.toFixed(1) ?? '--'}
                </span>
              </div>
            </div>
          </div>
        </div>
      )}

      {/* Executed Trade Log — backend-owned, reason-only (no reconstructed conditions).
          Header is sticky so the "Executed Trades" label stays visible while the
          right column scrolls at xl+. */}
      {chartData?.tradeMarkers && chartData.tradeMarkers.length > 0 && (
        <div className="border-t border-gray-700">
          <div className="bg-[#1e293b] px-3 py-2 flex items-center justify-between xl:sticky xl:top-0 xl:z-10">
            <span className="text-xs font-semibold text-gray-300">
              Executed Trades — {chartData.label}
            </span>
            <span className="text-xs text-gray-500">{chartData.tradeMarkers.length} event{chartData.tradeMarkers.length !== 1 ? 's' : ''}</span>
          </div>
          <div className="divide-y divide-gray-800">
            {chartData.tradeMarkers.map((m, i) => {
              const key = `${m.tradeId ?? i}-${m.type}`;
              const isOpen = selectedMarkerKey === key;
              const style = TRADE_MARKER_STYLES[m.type];
              const istTime = new Date(m.time).toLocaleTimeString('en-IN', {
                timeZone: 'Asia/Kolkata', hour: '2-digit', minute: '2-digit', hour12: false,
              });
              const d = m.details;

              return (
                <div key={key} className="bg-[#0f172a]">
                  {/* Summary row */}
                  <button
                    className="w-full text-left px-3 py-2 flex items-center gap-3 hover:bg-[#1e293b] transition-colors"
                    onClick={() => setSelectedMarkerKey(isOpen ? null : key)}
                  >
                    <span
                      className="text-xs font-bold px-1.5 py-0.5 rounded"
                      style={{ backgroundColor: style.color + '33', color: style.color }}
                    >
                      {m.text}
                    </span>
                    <span className="text-xs text-gray-400 font-mono">{istTime}</span>
                    <span className="text-xs text-white font-semibold">₹{m.price.toLocaleString('en-IN')}</span>
                    {m.reason && (
                      <span className="text-xs text-gray-500">{m.reason}</span>
                    )}
                    {d?.event === 'EXIT' && d.realizedPnl !== undefined && d.realizedPnl !== null && (
                      <span className={`text-xs font-semibold ml-auto ${d.realizedPnl >= 0 ? 'text-green-400' : 'text-red-400'}`}>
                        {d.realizedPnl >= 0 ? '+' : ''}₹{Math.round(Math.abs(d.realizedPnl)).toLocaleString('en-IN')}
                      </span>
                    )}
                    <span className="text-gray-600 text-xs ml-auto">{isOpen ? '▲' : '▼'}</span>
                  </button>

                  {/* Expanded detail panel */}
                  {isOpen && d && (
                    <div className="px-3 pb-3 bg-[#0c1525] text-xs border-t border-gray-800 space-y-3">

                      {/* Section 1 — Trade */}
                      <div className="pt-2 space-y-1">
                        <div className="text-gray-500 uppercase tracking-wide text-[10px] font-semibold mb-1">Trade</div>
                        <Row label="Trade ID" value={m.tradeId ?? '—'} mono />
                        {d.event === 'ENTRY' && (
                          <>
                            <Row label="Time" value={fmtIst(d.entryTime)} />
                            <Row label="Price" value={`₹${d.entryPrice?.toLocaleString('en-IN') ?? '—'}`} />
                            {d.lots !== undefined && d.lotSize !== undefined && (
                              <Row label="Qty" value={`${d.lots} lots × ${d.lotSize} = ${(d.lots * d.lotSize).toLocaleString('en-IN')}`} />
                            )}
                            {d.source && <Row label="Source" value={d.source} />}
                            {d.executionScore !== undefined && d.executionScore !== null && (
                              <Row label="Exec. score" value={String(d.executionScore)} />
                            )}
                          </>
                        )}
                        {d.event === 'EXIT' && (
                          <>
                            <Row label="Time" value={fmtIst(d.exitTime)} />
                            <Row label="Price" value={`₹${d.exitPrice?.toLocaleString('en-IN') ?? '—'}`} />
                            <Row label="Exit reason" value={d.exitReason ?? '—'} />
                            {d.points !== undefined && (
                              <Row label="Points" value={`${d.points >= 0 ? '+' : ''}${d.points}`}
                                valueClass={d.points >= 0 ? 'text-green-400' : 'text-red-400'} />
                            )}
                            {d.realizedPnl !== undefined && d.realizedPnl !== null && (
                              <Row label="Realized P&L"
                                value={`${d.realizedPnl >= 0 ? '+' : ''}₹${Math.round(Math.abs(d.realizedPnl)).toLocaleString('en-IN')}`}
                                valueClass={d.realizedPnl >= 0 ? 'text-green-400' : 'text-red-400'} />
                            )}
                          </>
                        )}
                      </div>

                      {/* Section 2 — Reason (from snapshot if available) */}
                      <div className="border-t border-gray-800 pt-2 space-y-1">
                        <div className="text-gray-500 uppercase tracking-wide text-[10px] font-semibold mb-1">Reason</div>
                        {d.snapshot ? (
                          <>
                            {d.event === 'ENTRY' && (() => {
                              const s = d.snapshot as EntrySnapshot;
                              return (
                                <>
                                  {s.signalType && s.signalType !== 'NONE' && <Row label="Signal type" value={s.signalType} />}
                                  {s.trig && s.trig !== '—' && <Row label="Trigger" value={s.trig} />}
                                  {s.prevRegime && <Row label="Regime at entry" value={s.prevRegime} />}
                                  {s.tMode && <Row label="T.Mode" value={s.tMode} />}
                                  {s.tType && <Row label="T.Type" value={s.tType} />}
                                  {s.calcMode && <Row label="Calc mode" value={s.calcMode} />}
                                </>
                              );
                            })()}
                            {d.event === 'EXIT' && (() => {
                              const s = d.snapshot as ExitSnapshot;
                              return <Row label="Exit reason" value={s.exitReason ?? d.exitReason ?? '—'} />;
                            })()}
                          </>
                        ) : (
                          <>
                            {d.signalType && d.signalType !== 'NONE' && <Row label="Signal type" value={d.signalType} />}
                            {d.prevRegime && <Row label="Regime at entry" value={d.prevRegime} />}
                          </>
                        )}
                        {d.conditionSummary && (
                          <div className="text-gray-500 italic leading-relaxed mt-1">{d.conditionSummary}</div>
                        )}
                      </div>

                      {/* Section 3 — Snapshot values (indicators + prices) */}
                      {d.snapshot?.indicators && (
                        <div className="border-t border-gray-800 pt-2">
                          <div className="text-gray-500 uppercase tracking-wide text-[10px] font-semibold mb-1">
                            Snapshot values · {d.event === 'ENTRY' ? fmtIst((d.snapshot as EntrySnapshot).timestamp) : fmtIst((d.snapshot as ExitSnapshot).timestamp)}
                          </div>
                          <div className="grid grid-cols-2 gap-x-4 gap-y-0.5">
                            {([ ['EMA',   d.snapshot.indicators.ema],
                                ['VWAP',  d.snapshot.indicators.vwap],
                                ['VWMA',  d.snapshot.indicators.vwma],
                                ['RSI',   d.snapshot.indicators.rsi],
                                ['ROC',   d.snapshot.indicators.roc],
                                ['+DI',   d.snapshot.indicators.plusDI],
                                ['-DI',   d.snapshot.indicators.minusDI],
                                ['ADX',   d.snapshot.indicators.adx],
                                ['CHOP',  d.snapshot.indicators.chop],
                            ] as [string, number | null | undefined][]).map(([name, val]) =>
                              val != null ? (
                                <div key={name} className="flex justify-between gap-2">
                                  <span className="text-gray-500">{name}</span>
                                  <span className="text-gray-300 font-mono">{val.toFixed(2)}</span>
                                </div>
                              ) : null
                            )}
                          </div>
                          {d.snapshot.prices && (
                            <div className="mt-1.5 grid grid-cols-2 gap-x-4 gap-y-0.5">
                              {([ ['CE close',   d.snapshot.prices.ceClose],
                                  ['PE close',   d.snapshot.prices.peClose],
                                  ['Day open',   d.snapshot.prices.dayOpen],
                              ] as [string, number | null | undefined][]).map(([name, val]) =>
                                val != null ? (
                                  <div key={name} className="flex justify-between gap-2">
                                    <span className="text-gray-500">{name}</span>
                                    <span className="text-gray-300 font-mono">₹{val.toFixed(2)}</span>
                                  </div>
                                ) : null
                              )}
                            </div>
                          )}
                        </div>
                      )}

                      {/* Section 4 — Gates / Conditions */}
                      {d.conditions.length > 0 && (
                        <div className="border-t border-gray-800 pt-2">
                          <div className="text-gray-500 uppercase tracking-wide text-[10px] font-semibold mb-1">Gates</div>
                          <div className="space-y-0.5">
                            {d.conditions.map((c, ci) => (
                              <div key={ci} className="flex items-center gap-2">
                                <span className={c.passed ? 'text-green-400' : 'text-red-400'}>
                                  {c.passed ? '✓' : '✗'}
                                </span>
                                <span className="text-gray-400">{c.name}</span>
                              </div>
                            ))}
                          </div>
                        </div>
                      )}
                      {d.snapshot?.event === 'ENTRY' && (d.snapshot as EntrySnapshot).gates && d.conditions.length === 0 && (
                        <div className="border-t border-gray-800 pt-2">
                          <div className="text-gray-500 uppercase tracking-wide text-[10px] font-semibold mb-1">Gates</div>
                          <div className="space-y-0.5">
                            {Object.entries((d.snapshot as EntrySnapshot).gates!).map(([k, v]) => (
                              <div key={k} className="flex items-center gap-2">
                                <span className={v ? 'text-green-400' : 'text-red-400'}>{v ? '✓' : '✗'}</span>
                                <span className="text-gray-400">{k}</span>
                              </div>
                            ))}
                          </div>
                        </div>
                      )}

                    </div>
                  )}
                </div>
              );
            })}
          </div>
        </div>
      )}

        </aside>
      </div>
    </div>
  );
};

// Small helpers used only inside TradingChart
const Row = ({
  label, value, mono = false, valueClass = 'text-white',
}: { label: string; value: string; mono?: boolean; valueClass?: string }) => (
  <div className="flex justify-between gap-4">
    <span className="text-gray-500">{label}</span>
    <span className={`${valueClass} ${mono ? 'font-mono' : ''} text-right break-all`}>{value}</span>
  </div>
);

const fmtIst = (iso?: string) => {
  if (!iso) return '—';
  return new Date(iso).toLocaleTimeString('en-IN', {
    timeZone: 'Asia/Kolkata', hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false,
  });
};

export default TradingChart;
