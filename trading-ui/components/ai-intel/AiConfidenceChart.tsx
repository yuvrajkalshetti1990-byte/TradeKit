'use client';

/**
 * AiConfidenceChart — calibrated confidence vs index price overlay (design
 * §4.6/§8.1-A3), with markers for phase runs, verdicts, and event triggers.
 * Pure renderer: every row comes from GET /api/v1/ai-intel/timeline (design
 * §12 safety invariant — "no timeline event may trigger any action"; this
 * component never writes anything).
 *
 * Follows TradingChart.tsx's own lightweight-charts usage pattern (dynamic
 * import, addLineSeries, UTCTimestamp conversion) rather than inventing a
 * new charting convention.
 */

import { useEffect, useRef } from 'react';
import type { AiTimelineRow } from '@/services/aiIntel';

const toUnixSec = (iso: string): number => Math.floor(new Date(iso).getTime() / 1000);

const KIND_MARKER_STYLE: Record<string, { color: string; shape: 'circle' | 'arrowUp' | 'arrowDown'; text: string }> = {
  READY: { color: '#22c55e', shape: 'circle', text: 'READY' },
  SUPERSEDED: { color: '#f59e0b', shape: 'circle', text: 'SUPERSEDED' },
  VERDICT: { color: '#3b82f6', shape: 'circle', text: 'VERDICT' },
  EVENT_TRIGGER: { color: '#ef4444', shape: 'arrowDown', text: 'EVENT' },
  RESCORE_15M: { color: '#94a3b8', shape: 'circle', text: '' },
};

export default function AiConfidenceChart({ timeline }: { timeline: AiTimelineRow[] }) {
  const containerRef = useRef<HTMLDivElement>(null);
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const chartRef = useRef<any>(null);

  useEffect(() => {
    if (!containerRef.current) return;
    let cancelled = false;

    const rows = timeline.filter((r) => r.confidenceCalibrated !== null || r.indexPrice !== null);

    const init = async () => {
      const { createChart, ColorType, LineStyle } = await import('lightweight-charts');
      if (cancelled || !containerRef.current) return;

      if (chartRef.current) {
        chartRef.current.remove();
        chartRef.current = null;
      }
      if (rows.length === 0) return;

      const container = containerRef.current;
      const chart = createChart(container, {
        layout: { background: { type: ColorType.Solid, color: 'transparent' }, textColor: '#94a3b8' },
        grid: { vertLines: { color: '#1e293b' }, horzLines: { color: '#1e293b' } },
        rightPriceScale: { borderColor: '#374151' },
        leftPriceScale: { visible: true, borderColor: '#374151' },
        timeScale: { borderColor: '#374151', timeVisible: true, secondsVisible: false },
        width: container.clientWidth,
        height: 220,
      });
      chartRef.current = chart;

      const priceSeries = chart.addLineSeries({
        color: '#e2e8f0', lineWidth: 1, priceScaleId: 'right', title: 'Index Price',
      });
      const priceData = rows
        .filter((r) => r.indexPrice !== null)
        .map((r) => ({ time: toUnixSec(r.ts) as unknown as import('lightweight-charts').UTCTimestamp, value: r.indexPrice as number }));
      if (priceData.length) priceSeries.setData(priceData);

      const confidenceSeries = chart.addLineSeries({
        color: '#3b82f6', lineWidth: 2, priceScaleId: 'left', lineStyle: LineStyle.Solid, title: 'Confidence',
      });
      const confidenceData = rows
        .filter((r) => r.confidenceCalibrated !== null)
        .map((r) => ({ time: toUnixSec(r.ts) as unknown as import('lightweight-charts').UTCTimestamp, value: r.confidenceCalibrated as number }));
      if (confidenceData.length) confidenceSeries.setData(confidenceData);

      type LWMarker = {
        time: import('lightweight-charts').UTCTimestamp;
        position: import('lightweight-charts').SeriesMarkerPosition;
        shape: import('lightweight-charts').SeriesMarkerShape;
        color: string;
        text: string;
      };
      const markers: LWMarker[] = timeline
        .filter((r) => r.kind !== 'RESCORE_15M')
        .map((r) => {
          const style = KIND_MARKER_STYLE[r.kind] ?? KIND_MARKER_STYLE.RESCORE_15M;
          return {
            time: toUnixSec(r.ts) as unknown as import('lightweight-charts').UTCTimestamp,
            position: 'aboveBar' as import('lightweight-charts').SeriesMarkerPosition,
            shape: style.shape as import('lightweight-charts').SeriesMarkerShape,
            color: style.color,
            text: style.text,
          };
        })
        .sort((a, b) => (a.time as number) - (b.time as number));
      if (markers.length) confidenceSeries.setMarkers(markers);

      const ro = new ResizeObserver(() => {
        if (chartRef.current && containerRef.current) {
          chartRef.current.applyOptions({ width: containerRef.current.clientWidth });
        }
      });
      ro.observe(container);
      (chart as unknown as { _ro?: ResizeObserver })._ro = ro;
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
  }, [timeline]);

  if (timeline.length === 0) {
    return (
      <div className="tk-table-wrap p-3 text-[12px]" style={{ color: 'var(--text-lo)' }}>
        No timeline events yet today.
      </div>
    );
  }

  return (
    <div className="tk-table-wrap p-2">
      <div className="tk-th !bg-transparent !border-0 !p-0 mb-1">Confidence vs Price</div>
      <div ref={containerRef} style={{ width: '100%', height: 220 }} />
    </div>
  );
}
