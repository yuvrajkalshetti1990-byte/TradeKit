'use client';

/**
 * AiScoreboard — accuracy/calibration/adoption-gate report (design §8.1's
 * scoreboard surface, §4.0/§12.7/§4.5). Pure renderer over GET
 * /api/v1/ai-intel/scoreboard — computes nothing itself (Architecture Law
 * #1: the frontend never computes strategy/AI state).
 */

import type { AiScoreboardResponse } from '@/services/aiIntel';

function pct(v: number | null | undefined): string {
  return v === null || v === undefined ? '—' : `${(v * 100).toFixed(1)}%`;
}

function money(v: number | null | undefined): string {
  if (v === null || v === undefined) return '—';
  const color = v >= 0 ? 'var(--bull)' : 'var(--bear)';
  return `<span style="color:${color}">₹${v.toFixed(2)}</span>`;
}

export default function AiScoreboard({ scoreboard }: { scoreboard: AiScoreboardResponse['data'] | null }) {
  if (!scoreboard) {
    return (
      <div className="tk-table-wrap p-3 text-[12px]" style={{ color: 'var(--text-lo)' }}>
        Loading scoreboard…
      </div>
    );
  }

  const { calibration, hitRates, tradeLinkPnl, windowAdoptionGate } = scoreboard;
  const badgeColor = calibration.source === 'ISOTONIC' ? 'var(--bull)'
    : calibration.source === 'BINNED' ? 'var(--amber)' : 'var(--text-lo)';

  return (
    <div className="space-y-3">
      <div className="tk-table-wrap p-3">
        <div className="flex items-center justify-between mb-2">
          <div className="tk-th !bg-transparent !border-0 !p-0">Calibration</div>
          <span className="tk-pill" style={{ color: badgeColor, borderColor: badgeColor }}>
            {calibration.source} (n={calibration.n})
          </span>
        </div>
        <div className="text-[11px] mb-2" style={{ color: 'var(--text-lo)' }}>
          Brier score: {calibration.brier !== null ? calibration.brier.toFixed(3) : '—'} (lower is better)
        </div>
        <table className="w-full">
          <thead>
            <tr>
              <th className="tk-th text-left">Bin</th>
              <th className="tk-th text-left">n</th>
              <th className="tk-th text-left">Avg Predicted</th>
              <th className="tk-th text-left">Hit Rate</th>
            </tr>
          </thead>
          <tbody>
            {calibration.bins.map((b, i) => (
              <tr key={i} className="tk-tr">
                <td className="tk-td">[{b.binLo.toFixed(1)}, {b.binHi.toFixed(1)}]</td>
                <td className="tk-td">{b.n}</td>
                <td className="tk-td">{b.avgPredicted !== null ? b.avgPredicted.toFixed(2) : '—'}</td>
                <td className="tk-td">{pct(b.hitRate)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
        {(['7d', '30d', '90d'] as const).map((key) => (
          <div key={key} className="tk-table-wrap p-3 text-center">
            <div className="text-[10px] uppercase" style={{ color: 'var(--text-lo)' }}>{key} hit rate</div>
            <div className="text-lg font-semibold">{pct(hitRates[key].hitRate)}</div>
            <div className="text-[10px]" style={{ color: 'var(--text-lo)' }}>n={hitRates[key].n}</div>
          </div>
        ))}
      </div>

      <div className="tk-table-wrap p-3">
        <div className="tk-th !bg-transparent !border-0 !p-0 mb-2">Followed vs Diverged P&amp;L</div>
        <table className="w-full">
          <thead>
            <tr>
              <th className="tk-th text-left">Relation</th>
              <th className="tk-th text-left">Trades</th>
              <th className="tk-th text-left">Total P&amp;L</th>
            </tr>
          </thead>
          <tbody>
            {(['FOLLOWED', 'DIVERGED', 'UNRELATED'] as const).map((rel) => (
              <tr key={rel} className="tk-tr">
                <td className="tk-td">{rel}</td>
                <td className="tk-td">{tradeLinkPnl[rel].n}</td>
                <td className="tk-td" dangerouslySetInnerHTML={{ __html: money(tradeLinkPnl[rel].totalPnl) }} />
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      <div className="tk-table-wrap p-3">
        <div className="flex items-center justify-between mb-1">
          <div className="tk-th !bg-transparent !border-0 !p-0">Window Adoption Gate (Static vs Adaptive-EM)</div>
          <span className={`tk-pill ${windowAdoptionGate.eligible ? 'tk-pill-up' : 'tk-pill-dim'}`}>
            {windowAdoptionGate.eligible ? 'ELIGIBLE' : 'NOT YET'}
          </span>
        </div>
        <div className="text-[11px]" style={{ color: 'var(--text-lo)' }}>
          {windowAdoptionGate.sessionsAvailable}/{windowAdoptionGate.sessionsRequired} sessions
          {windowAdoptionGate.reason ? ` — ${windowAdoptionGate.reason}` : ''}
        </div>
      </div>
    </div>
  );
}
