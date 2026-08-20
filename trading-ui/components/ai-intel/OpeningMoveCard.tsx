'use client';

/**
 * OpeningMoveCard — "Opening Move Strike" section of the AI tab (advisory-only,
 * props-only; AiIntelView owns the polling).
 *
 * Shows the pre-09:13 prediction of which S1–S5 leg is most likely to make
 * +10..+15 premium points in the first minute after open, under TWO independent
 * rankings (MAX MOVEMENT / RISK-ADJUSTED), plus the captured 1m/3m/5m actuals.
 *
 * Honesty rules: P10/P15 always carry the UNCALIBRATED label; the observation
 * pill shows how many outcome sessions exist; the scorecard strip presents both
 * methods symmetrically — no "winner" wording anywhere; missing data renders
 * as "—", never fabricated.
 */

import type {
  OpeningMoveCandidate,
  OpeningMoveMethodScore,
  OpeningMoveOutcome,
  OpeningMovePrediction,
} from '@/services/openingMove';

interface Props {
  prediction: OpeningMovePrediction | null;
  outcomes: OpeningMoveOutcome[];
  outcomeSessions: number;
  observationSessions: number;
  observationMode: boolean;
  methods: OpeningMoveMethodScore[] | null;
}

const fmt = (v: number | null | undefined, digits = 1, sign = false): string => {
  if (v === null || v === undefined || Number.isNaN(v)) return '—';
  const s = v.toFixed(digits);
  return sign && v > 0 ? `+${s}` : s;
};
const pct = (v: number | null | undefined): string =>
  v === null || v === undefined ? '—' : `${Math.round(v * 100)}%`;

function directionArrow(d: string | null): string {
  if (d === 'UP') return '▲';
  if (d === 'DOWN') return '▼';
  return '▬';
}
function directionColor(d: string | null): string {
  if (d === 'UP') return 'var(--bull)';
  if (d === 'DOWN') return 'var(--bear)';
  return 'var(--amber)';
}
function statusPill(status: string): { cls: string; text: string } {
  if (status === 'TRADE') return { cls: 'tk-pill-up', text: 'TRADE' };
  if (status === 'NO_TRADE') return { cls: 'tk-pill-dim', text: 'NO TRADE' };
  return { cls: 'tk-pill-warn', text: status.replace('_', ' ') };
}
function istTime(iso: string | undefined): string {
  if (!iso) return '—';
  try {
    return new Date(iso).toLocaleTimeString('en-IN', {
      timeZone: 'Asia/Kolkata', hour12: false,
      hour: '2-digit', minute: '2-digit', second: '2-digit',
    });
  } catch {
    return '—';
  }
}

function WinnerTile({ title, cand, side, showAdverse }: {
  title: string;
  cand: OpeningMoveCandidate | null;
  side: string | null;
  showAdverse: boolean;
}) {
  return (
    <div className="tk-table-wrap p-2 flex-1 min-w-[220px]">
      <div className="text-[10px] uppercase tracking-wide mb-1" style={{ color: 'var(--text-lo)' }}>
        {title}
      </div>
      {cand ? (
        <>
          <div className="text-[13px] font-mono font-semibold" style={{ color: 'var(--text-hi)' }}>
            {cand.label} — {cand.strike} {side ?? ''}
          </div>
          <div className="text-[11px] font-mono mt-1" style={{ color: 'var(--text)' }}>
            Expected 1-min: <span style={{ color: 'var(--bull)' }}>{fmt(cand.expMfePts, 1, true)} pts</span>
            {showAdverse && cand.expMaePts !== undefined && (
              <> · adverse <span style={{ color: 'var(--bear)' }}>−{fmt(cand.expMaePts)} pts</span></>
            )}
          </div>
          {showAdverse && cand.expMaePts !== undefined && (
            <div className="text-[11px] font-mono" style={{ color: 'var(--text)' }}>
              R/R {cand.expMfePts !== undefined
                ? fmt(cand.expMfePts / Math.max(cand.expMaePts + (cand.spreadPts ?? 0), 0.01), 2)
                : '—'} · spread {fmt(cand.spreadPts)}{cand.spreadSource === 'ESTIMATED' ? ' (est)' : ''}
            </div>
          )}
          <div className="text-[11px] font-mono" style={{ color: 'var(--text-mid)' }}>
            P(+10) {pct(cand.p10)}{!showAdverse && <> · P(+15) {pct(cand.p15)}</>}
          </div>
        </>
      ) : (
        <div className="text-[11px]" style={{ color: 'var(--text-lo)' }}>—</div>
      )}
    </div>
  );
}

export default function OpeningMoveCard({
  prediction, outcomes, outcomeSessions, observationSessions, observationMode, methods,
}: Props) {
  const p = prediction;
  const winnerCand = (label: string | null): OpeningMoveCandidate | null =>
    (label && p?.candidates?.find((c) => c.label === label)) || null;

  const horizonLabel = (h: number) => (h === 60 ? '1m' : h === 180 ? '3m' : `${h / 60}m`);
  const winnerLabels = new Set([p?.maxMoveWinner, p?.riskAdjWinner].filter(Boolean) as string[]);
  const winnerOutcomes = outcomes.filter(
    (o) => winnerLabels.has(o.label) && o.optionType === p?.optionSide,
  );

  return (
    <div className="tk-table-wrap p-3">
      <div className="flex items-center justify-between mb-2 flex-wrap gap-2">
        <div className="tk-th !bg-transparent !border-0 !p-0">
          Opening Move Strike · first minute after 09:15
        </div>
        <div className="flex items-center gap-1 flex-wrap">
          {p && <span className={`tk-pill ${statusPill(p.status).cls}`}>{statusPill(p.status).text}</span>}
          {p?.flags?.includes('LATE_RUN') && <span className="tk-pill tk-pill-warn">LATE RUN</span>}
          {observationMode && (
            <span className="tk-pill tk-pill-dim" title="Observation-only window — no method is recommended until enough outcome sessions exist to compare them.">
              OBSERVATION {outcomeSessions}/{observationSessions}
            </span>
          )}
          <span className="tk-pill tk-pill-dim" title="P(+10)/P(+15) are model estimates, not verified probabilities. The scorecard compares them against realized hit rates.">
            UNCALIBRATED
          </span>
        </div>
      </div>

      {!p ? (
        <div className="text-[12px]" style={{ color: 'var(--text-lo)' }}>
          No prediction yet for today. The prediction is generated automatically
          between 09:11:30 and 09:13:00 IST on trading days.
        </div>
      ) : (
        <>
          <div className="text-[12px] font-mono flex flex-wrap gap-x-3 gap-y-1">
            <span style={{ color: directionColor(p.direction) }}>
              {directionArrow(p.direction)} {p.direction ?? '—'}
            </span>
            <span style={{ color: 'var(--text)' }}>Confidence {pct(p.confidence)}</span>
            <span style={{ color: 'var(--text)' }}>
              Expected NIFTY 1-min: {fmt(p.expectedMove1mPts, 1, true)} pts
            </span>
            <span style={{ color: 'var(--text-mid)' }}>σ(1m) {fmt(p.sigma1mPts)} pts</span>
          </div>
          <div className="text-[11px] font-mono mt-1 flex flex-wrap gap-x-3 gap-y-1" style={{ color: 'var(--text-mid)' }}>
            <span>Spot {fmt(p.spotRef, 1)}{p.spotSource ? ` (${p.spotSource})` : ''}</span>
            <span>Prev close {fmt(p.prevClose, 1)}</span>
            <span>Gap {fmt(p.gapPts, 1, true)}</span>
            <span>ATM IV {fmt(p.atmIvPct)}%{p.ivSource ? ` (${p.ivSource === 'FYERS_CHAIN_GREEKS' ? 'broker' : 'computed'})` : ''}</span>
            <span>predicted {istTime(p.updatedAt ?? p.createdAt)}</span>
          </div>

          {p.status === 'NO_TRADE' || p.status === 'SKIPPED_LATE' || p.status === 'ERROR' ? (
            <div className="text-[12px] mt-2" style={{ color: 'var(--amber)' }}>
              {p.status === 'ERROR' ? `Error: ${p.error ?? 'unknown'}` : `Reason: ${p.noTradeReason ?? '—'}`}
            </div>
          ) : null}

          {(p.maxMoveWinner || p.riskAdjWinner) && (
            <div className="flex gap-2 mt-2 flex-wrap">
              <WinnerTile title="Maximum Movement" cand={winnerCand(p.maxMoveWinner)}
                side={p.optionSide} showAdverse={false} />
              <WinnerTile title="Risk-Adjusted" cand={winnerCand(p.riskAdjWinner)}
                side={p.optionSide} showAdverse={true} />
            </div>
          )}

          <div className="text-[10px] mt-2" style={{ color: 'var(--text-lo)' }}>
            Target +10…+15 pts · window 1 min · P10/P15 are uncalibrated model
            estimates — not verified probabilities · rankings are independent,
            no method is recommended{p.paramsVersion ? ` · params ${p.paramsVersion}` : ''}
          </div>

          {p.candidates && p.candidates.length > 0 && (
            <details className="mt-2">
              <summary className="text-[11px] cursor-pointer select-none" style={{ color: 'var(--accent)' }}>
                All candidates ({p.candidates.length})
              </summary>
              <div className="overflow-x-auto mt-1">
                <table className="w-full text-[10px] font-mono">
                  <thead>
                    <tr>
                      {['Leg', 'Premium est', 'Δ', 'Γ', 'IV', 'Spread', 'OI', 'Vol',
                        'exp MFE', 'exp MAE', 'P+10', 'P+15', 'Rank Max', 'Rank Risk', 'Flags'].map((h) => (
                        <th key={h} className="tk-th text-left whitespace-nowrap">{h}</th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {p.candidates.map((c) => (
                      <tr key={c.label} className="tk-tr">
                        <td className="tk-td whitespace-nowrap">{c.label} {c.strike} {p.optionSide}</td>
                        <td className="tk-td">{fmt(c.premiumOpenEst, 2)}</td>
                        <td className="tk-td">{fmt(c.delta, 3)}</td>
                        <td className="tk-td">{c.gamma !== undefined ? c.gamma.toFixed(5) : '—'}</td>
                        <td className="tk-td">{fmt(c.iv)}</td>
                        <td className="tk-td">{fmt(c.spreadPts)}{c.spreadSource === 'ESTIMATED' ? '*' : ''}</td>
                        <td className="tk-td">{c.oi ?? '—'}</td>
                        <td className="tk-td">{c.volume ?? '—'}</td>
                        <td className="tk-td">{fmt(c.expMfePts)}</td>
                        <td className="tk-td">{fmt(c.expMaePts)}</td>
                        <td className="tk-td">{pct(c.p10)}</td>
                        <td className="tk-td">{pct(c.p15)}</td>
                        <td className="tk-td">{c.rankMax ?? '—'}</td>
                        <td className="tk-td">{c.rankRisk ?? '—'}</td>
                        <td className="tk-td whitespace-nowrap" style={{ color: 'var(--text-lo)' }}>
                          {(c.flags ?? []).join(', ') || '—'}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              <div className="text-[10px] mt-1" style={{ color: 'var(--text-lo)' }}>
                * spread estimated (no live pre-open quote)
              </div>
            </details>
          )}

          {winnerOutcomes.length > 0 && (
            <div className="mt-2">
              <div className="text-[10px] uppercase tracking-wide mb-1" style={{ color: 'var(--text-lo)' }}>
                Validation (captured after open — 1m is primary; 3m/5m validation-only)
              </div>
              <div className="overflow-x-auto">
                <table className="w-full text-[10px] font-mono">
                  <thead>
                    <tr>
                      {['Horizon', 'Leg', 'Move', 'MFE', 'MAE', '+10', '+15', 'Source'].map((h) => (
                        <th key={h} className="tk-th text-left whitespace-nowrap">{h}</th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {winnerOutcomes.map((o) => (
                      <tr key={`${o.label}-${o.horizonS}`} className="tk-tr"
                        style={o.horizonS !== 60 ? { opacity: 0.6 } : undefined}>
                        <td className="tk-td">{horizonLabel(o.horizonS)}{o.horizonS === 60 ? ' ●' : ''}</td>
                        <td className="tk-td whitespace-nowrap">{o.label} {o.optionType}</td>
                        <td className="tk-td" style={{ color: (o.movePts ?? 0) >= 0 ? 'var(--bull)' : 'var(--bear)' }}>
                          {fmt(o.movePts, 1, true)}
                        </td>
                        <td className="tk-td" style={{ color: 'var(--bull)' }}>{fmt(o.mfePts, 1, true)}</td>
                        <td className="tk-td" style={{ color: 'var(--bear)' }}>{fmt(o.maePts, 1)}</td>
                        <td className="tk-td">{o.hit10 ? `✓${o.tt10S !== null ? ` ${o.tt10S}s` : ''}` : '✗'}</td>
                        <td className="tk-td">{o.hit15 ? `✓${o.tt15S !== null ? ` ${o.tt15S}s` : ''}` : '✗'}</td>
                        <td className="tk-td" style={{ color: 'var(--text-lo)' }}>
                          {o.captureSource === 'SAMPLER_1S' ? '1s' : '1m bars'}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}
        </>
      )}

      {methods && methods.some((m) => m.sessions > 0) && (
        <div className="mt-2">
          <div className="text-[10px] uppercase tracking-wide mb-1" style={{ color: 'var(--text-lo)' }}>
            Method comparison — actual 1-min results (both shown; decision is yours, from data)
          </div>
          <div className="text-[11px] font-mono flex flex-wrap gap-x-4 gap-y-1" style={{ color: 'var(--text)' }}>
            {methods.map((m) => (
              <span key={m.method}>
                {m.method === 'MAX_MOVEMENT' ? 'MAX MOVEMENT' : 'RISK-ADJUSTED'}:{' '}
                +10 hit {pct(m.hit10Rate)} · +15 hit {pct(m.hit15Rate)} · avg move{' '}
                {fmt(m.avgMovePts, 1, true)} · n={m.sessions}
              </span>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}
