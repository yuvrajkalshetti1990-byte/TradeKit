'use client';

/**
 * AiTodayCard — the latest per-phase AI recommendation (design §8.1-A1).
 *
 * Props-only, no fetching, no polling — AiIntelView owns all AI-view state.
 * Renders every lifecycle/degraded state honestly: a null prediction shows
 * "no reading yet" (never a fabricated placeholder), degraded predictions
 * are visibly muted with a reason, and confidence always carries its
 * UNCALIBRATED/CALIBRATED basis (design §8.1: "calibrated confidence WITH
 * its basis").
 */

import { useState } from 'react';
import type { AiPrediction } from '@/services/aiIntel';

function directionArrow(direction: string): string {
  if (direction === 'UP') return '▲';
  if (direction === 'DOWN') return '▼';
  if (direction === 'FLAT') return '▬';
  return '—'; // NO_TRADE
}

function directionColor(direction: string): string {
  if (direction === 'UP') return 'var(--bull)';
  if (direction === 'DOWN') return 'var(--bear)';
  if (direction === 'FLAT') return 'var(--amber)';
  return 'var(--text-mid)'; // NO_TRADE
}

function directionLabel(direction: string): string {
  if (direction === 'NO_TRADE') return 'NO TRADE';
  return direction;
}

function factorIcon(agree: boolean | null): string {
  if (agree === true) return '✓';
  if (agree === false) return '✗';
  return 'ⓘ'; // NEUTRAL / informational-only (e.g. IV Rank) / no directional call to agree with
}

function factorColor(agree: boolean | null): string {
  if (agree === true) return 'var(--bull)';
  if (agree === false) return 'var(--bear)';
  return 'var(--text-lo)';
}

function factorVerdictLabel(verdict: string): string {
  // BULLISH/BEARISH/NEUTRAL/LOW/MID/HIGH -> Title Case for display.
  return verdict.charAt(0) + verdict.slice(1).toLowerCase();
}

export default function AiTodayCard({
  phaseLabel,
  prediction,
}: {
  phaseLabel: string;
  prediction: AiPrediction | null;
}) {
  const [expanded, setExpanded] = useState(false);

  if (!prediction) {
    return (
      <div className="tk-table-wrap p-4">
        <div className="flex items-center justify-between mb-2">
          <span className="tk-th !bg-transparent !border-0 !p-0">{phaseLabel}</span>
          <span
            className="tk-pill tk-pill-dim"
            title="This engine only ever advises — the only action pathway is a human clicking 'Use AI strikes' below, which posts through the EXISTING manual strike-selection endpoint."
          >
            ADVISORY
          </span>
        </div>
        <div className="text-[13px]" style={{ color: 'var(--text-lo)' }}>
          No reading yet for {phaseLabel.toLowerCase()} today.
        </div>
      </div>
    );
  }

  const p = prediction;
  const confidence = p.confidenceCalibrated ?? p.confidenceRaw;

  return (
    <div className={`tk-table-wrap p-4 ${p.degraded ? 'opacity-80' : ''}`}>
      <div className="flex items-center justify-between mb-3 flex-wrap gap-2">
        <div className="flex items-center gap-2">
          <span className="tk-th !bg-transparent !border-0 !p-0">{phaseLabel}</span>
          <span
            className="tk-pill tk-pill-dim"
            title="This engine only ever advises — the only action pathway is a human clicking 'Use AI strikes' below, which posts through the EXISTING manual strike-selection endpoint."
          >
            ADVISORY
          </span>
          {p.status !== 'READY' && (
            <span className="tk-pill tk-pill-warn" title={`Lifecycle status: ${p.status}`}>
              {p.status}
            </span>
          )}
        </div>
        {p.degraded && (
          <span
            className="tk-pill tk-pill-warn"
            title="The LLM review step was unavailable or its edit was rejected this run — this is the rules engine's OWN complete recommendation, published as-is."
          >
            ⚠ DEGRADED
          </span>
        )}
        {p.lateOpenMode && (
          <span className="tk-pill tk-pill-warn" title="Pre-open sources were unavailable; this used the first live tick instead.">
            LATE OPEN
          </span>
        )}
      </div>

      <div className="flex items-center gap-4 mb-3 flex-wrap">
        <div className="flex items-center gap-2">
          <span className="text-2xl font-bold" style={{ color: directionColor(p.direction) }}>
            {directionArrow(p.direction)}
          </span>
          <span className="text-lg font-bold" style={{ color: directionColor(p.direction) }}>
            {directionLabel(p.direction)}
          </span>
        </div>
        <div className="flex flex-col">
          <span className="text-[9px] uppercase tracking-wider" style={{ color: 'var(--text-lo)' }}>
            Confidence
          </span>
          <div className="flex items-center gap-1.5">
            <span className="text-[13px] font-mono font-semibold" style={{ color: 'var(--text-hi)' }}>
              {confidence != null ? `${Math.round(confidence * 100)}%` : '—'}
            </span>
            <span
              className="tk-pill tk-pill-dim"
              title="Calibration activates once >= 30 scored sessions accumulate (design §12.7). Until then every confidence value is an honest raw/passthrough number, never a false precision claim."
            >
              {p.calibrationSource ?? 'UNCALIBRATED'}
            </span>
          </div>
        </div>
        {p.strategyRec && (
          <div className="flex flex-col">
            <span className="text-[9px] uppercase tracking-wider" style={{ color: 'var(--text-lo)' }}>
              Strategy
            </span>
            <span className="text-[13px] font-semibold" style={{ color: 'var(--text-hi)' }}>
              {p.strategyRec}
            </span>
          </div>
        )}
        {p.entryWindow && p.entryWindow !== 'NONE' && (
          <div className="flex flex-col">
            <span className="text-[9px] uppercase tracking-wider" style={{ color: 'var(--text-lo)' }}>
              Entry Window
            </span>
            <span className="text-[12px]" style={{ color: 'var(--text)' }}>
              {p.entryWindow}
            </span>
          </div>
        )}
      </div>

      {p.riskJson && Object.keys(p.riskJson).length > 0 && (
        <div className="text-[11px] mb-2" style={{ color: 'var(--amber)' }}>
          {typeof p.riskJson.invalidationLevel === 'number' && (
            <span>⚠ Invalidation: {p.riskJson.invalidationLevel.toLocaleString('en-IN')} </span>
          )}
          {typeof p.riskJson.narrative === 'string' && <span>{p.riskJson.narrative}</span>}
        </div>
      )}

      {p.factorsJson && p.factorsJson.length > 0 && (
        <div className="mb-2">
          <span className="text-[9px] uppercase tracking-wider" style={{ color: 'var(--text-lo)' }}>
            Factors
          </span>
          <div className="flex flex-wrap gap-x-3 gap-y-1 mt-0.5">
            {p.factorsJson.map((f, i) => (
              <span
                key={i}
                className="text-[12px]"
                style={{ color: 'var(--text)' }}
                title={
                  f.agree === true
                    ? `${f.label} agrees with the ${directionLabel(p.direction)} call`
                    : f.agree === false
                      ? `${f.label} conflicts with the ${directionLabel(p.direction)} call`
                      : `${f.label} is informational — it doesn't have a direction to agree or disagree with`
                }
              >
                <span style={{ color: factorColor(f.agree) }}>{factorIcon(f.agree)}</span>{' '}
                {f.label}
                {f.displayValue ? ` ${f.displayValue}` : ''} — {factorVerdictLabel(f.verdict)}
              </span>
            ))}
          </div>
        </div>
      )}

      {p.reasoning && (
        <div>
          <button
            onClick={() => setExpanded((v) => !v)}
            className="text-[11px] underline"
            style={{ color: 'var(--accent)' }}
          >
            {expanded ? 'Hide reasoning' : 'Show reasoning'}
          </button>
          {expanded && (
            <div className="mt-2 text-[12px] leading-relaxed" style={{ color: 'var(--text)' }}>
              <p>{p.reasoning}</p>
              {p.evidenceJson && p.evidenceJson.length > 0 && (
                <div className="flex flex-wrap gap-1.5 mt-2">
                  {p.evidenceJson.map((claim, i) => (
                    <span
                      key={i}
                      className="tk-pill tk-pill-dim"
                      title="Cross-checked against the actual context-pack value before display — a claim that didn't match was silently dropped, not shown."
                    >
                      {claim.metric} {claim.claimedValue != null ? String(claim.claimedValue) : ''}
                    </span>
                  ))}
                </div>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
