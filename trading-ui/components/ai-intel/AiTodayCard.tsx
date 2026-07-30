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

function bandColor(band: string): string {
  if (band === 'HIGH') return 'var(--bull)';
  if (band === 'MEDIUM') return 'var(--amber)';
  return 'var(--bear)'; // LOW
}

function riskBandColor(band: string): string {
  // Risk semantics invert: LOW risk is good.
  if (band === 'LOW') return 'var(--bull)';
  if (band === 'MEDIUM') return 'var(--amber)';
  return 'var(--bear)';
}

function outlookColor(outlook: string): string {
  if (outlook === 'EXPANSION') return 'var(--bull)';
  if (outlook === 'CONTRACTION') return 'var(--bear)';
  return 'var(--text-mid)';
}

export default function AiTodayCard({
  phaseLabel,
  prediction,
}: {
  phaseLabel: string;
  prediction: AiPrediction | null;
}) {
  const [expanded, setExpanded] = useState(false);
  const [auditOpen, setAuditOpen] = useState(false);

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

      {/* ── FINAL RECOMMENDATION (Decision Engine — deterministic, no LLM).
             The component breakdown is ALWAYS rendered (review output
             requirement): never only the final number. ─────────────────── */}
      {p.decision && (
        <div
          className="mb-3 p-3 rounded border"
          style={{ borderColor: 'var(--line)', background: 'var(--bg-1)' }}
        >
          <div className="flex items-center justify-between flex-wrap gap-2 mb-2">
            <span className="text-[9px] uppercase tracking-wider" style={{ color: 'var(--text-lo)' }}>
              Final Recommendation
            </span>
            <span className="tk-pill tk-pill-dim" title="Computed by the deterministic Decision Engine from Market Analysis + Premium Forecast. No LLM involvement — every number below traces to a calculation (open Audit).">
              DETERMINISTIC
            </span>
          </div>
          <div className="flex items-center gap-4 flex-wrap mb-2">
            <span className="text-lg font-bold" style={{ color: 'var(--text-hi)' }}>
              {p.decision.strategyDisplay}
            </span>
            <span className="text-[14px] font-mono font-semibold" style={{ color: bandColor(p.decision.confidenceBand) }}>
              {Math.round(p.decision.decisionConfidence * 100)}% ({p.decision.confidenceBand})
            </span>
          </div>
          {/* Derived-From — mandatory component breakdown */}
          <div className="grid grid-cols-2 sm:grid-cols-5 gap-x-4 gap-y-1 text-[11px] mb-2">
            <div>
              <span style={{ color: 'var(--text-lo)' }}>Market Analysis </span>
              <span className="font-mono" style={{ color: 'var(--text-hi)' }}>
                {Math.round(p.decision.derivedFrom.marketAnalysisConfidence * 100)}%
              </span>
            </div>
            <div>
              <span style={{ color: 'var(--text-lo)' }}>Premium Forecast </span>
              <span className="font-mono" style={{ color: 'var(--text-hi)' }}>
                {Math.round(p.decision.derivedFrom.premiumForecastConfidence * 100)}%
              </span>
            </div>
            <div>
              <span style={{ color: 'var(--text-lo)' }}>Agreement </span>
              <span style={{ color: bandColor(p.decision.derivedFrom.modelAgreement) }}>
                {p.decision.derivedFrom.modelAgreement}
              </span>
            </div>
            <div>
              <span style={{ color: 'var(--text-lo)' }}>Risk </span>
              <span style={{ color: riskBandColor(p.decision.derivedFrom.riskAssessment) }}>
                {p.decision.derivedFrom.riskAssessment}
              </span>
            </div>
            <div>
              <span style={{ color: 'var(--text-lo)' }}>Suitability </span>
              <span style={{ color: bandColor(p.decision.derivedFrom.strategySuitability) }}>
                {p.decision.derivedFrom.strategySuitability}
              </span>
            </div>
          </div>
          <div className="text-[11px] leading-snug mb-1" style={{ color: 'var(--text)' }}>
            {p.decision.reason}
          </div>
          {p.decision.riskFactors.length > 0 && (
            <div className="flex flex-wrap gap-1.5 mb-1">
              {p.decision.riskFactors.map((r, i) => (
                <span key={i} className="tk-pill tk-pill-warn" title={r.detail}>
                  {r.label}
                </span>
              ))}
            </div>
          )}
          <button
            onClick={() => setAuditOpen((v) => !v)}
            className="text-[11px] underline"
            style={{ color: 'var(--accent)' }}
          >
            {auditOpen ? 'Hide audit' : 'Audit'}
          </button>
          {auditOpen && (
            <div className="mt-2 text-[11px] font-mono">
              <table className="w-full text-left">
                <thead>
                  <tr style={{ color: 'var(--text-lo)' }}>
                    <th className="pr-2 font-normal">Strategy</th>
                    <th className="pr-2 font-normal">Total</th>
                    <th className="pr-2 font-normal">Dir</th>
                    <th className="pr-2 font-normal">Prem</th>
                    <th className="pr-2 font-normal">Agree</th>
                    <th className="pr-2 font-normal">Risk−</th>
                  </tr>
                </thead>
                <tbody style={{ color: 'var(--text)' }}>
                  {p.decision.scores.map((s) => (
                    <tr key={s.strategy} style={s.strategy === p.decision!.strategy ? { color: 'var(--text-hi)', fontWeight: 700 } : undefined}>
                      <td className="pr-2">{s.display}</td>
                      <td className="pr-2">{s.total.toFixed(3)}</td>
                      <td className="pr-2">{s.dirFit.toFixed(3)}</td>
                      <td className="pr-2">{s.premFit.toFixed(3)}</td>
                      <td className="pr-2">{s.agreementTerm.toFixed(3)}</td>
                      <td className="pr-2">{s.riskPenalty.toFixed(3)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
              <div className="mt-1" style={{ color: 'var(--text-lo)' }}>
                confidence = base {String((p.decision.audit as { confidenceComponents?: Record<string, unknown> }).confidenceComponents?.weightedBase ?? '—')}
                {' × agree '}{String((p.decision.audit as { confidenceComponents?: Record<string, unknown> }).confidenceComponents?.agreementMultiplier ?? '—')}
                {' × suit '}{String((p.decision.audit as { confidenceComponents?: Record<string, unknown> }).confidenceComponents?.suitabilityMultiplier ?? '—')}
                {' = '}{String((p.decision.audit as { confidenceComponents?: Record<string, unknown> }).confidenceComponents?.final ?? '—')}
                {' · params '}{p.decision.paramsVersion}
              </div>
            </div>
          )}
        </div>
      )}

      {/* ── Premium Forecast (analytical model — never recommends) ───────── */}
      {p.premiumForecast && (
        <div className="flex items-center gap-4 flex-wrap mb-3 text-[11px]">
          <span className="text-[9px] uppercase tracking-wider" style={{ color: 'var(--text-lo)' }}>
            Premium Forecast
          </span>
          <span style={{ color: outlookColor(p.premiumForecast.premiumOutlook) }} className="font-semibold">
            {p.premiumForecast.premiumOutlook}
          </span>
          <span className="font-mono" style={{ color: 'var(--text)' }}>
            CE {p.premiumForecast.expectedCePremium.toFixed(2)} + PE {p.premiumForecast.expectedPePremium.toFixed(2)} = {p.premiumForecast.expectedCombinedPremium.toFixed(2)}
          </span>
          {p.premiumForecast.premiumChangePct != null && (
            <span className="font-mono" style={{ color: outlookColor(p.premiumForecast.premiumOutlook) }}>
              {p.premiumForecast.premiumChangePct >= 0 ? '+' : ''}{p.premiumForecast.premiumChangePct.toFixed(2)}%
            </span>
          )}
          <span
            className="tk-pill tk-pill-dim"
            title={`Anchor ${p.premiumForecast.anchorStrike} (${p.premiumForecast.anchorSource}) · spot ${p.premiumForecast.expectedSpotOpen} (${p.premiumForecast.spotSource}) · confidence ${Math.round(p.premiumForecast.forecastConfidence * 100)}%${p.premiumForecast.dataFlags.length ? ' · ' + p.premiumForecast.dataFlags.join(', ') : ''}`}
          >
            ATM {p.premiumForecast.anchorStrike} · {Math.round(p.premiumForecast.forecastConfidence * 100)}%
          </span>
        </div>
      )}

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
