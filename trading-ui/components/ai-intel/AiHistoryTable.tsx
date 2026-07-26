'use client';

/**
 * AiHistoryTable — one row per prediction with a lifecycle status chip
 * (design §6.5 / §8.1-A5). Props + a page-change callback; no fetching here
 * — AiIntelView owns the poll/fetch and page state.
 */

import type { AiPrediction } from '@/services/aiIntel';

function statusChipClass(status: string): string {
  if (status === 'READY') return 'tk-pill-up';
  if (status === 'EVALUATED') return 'tk-pill-dim';
  if (status === 'SUPERSEDED') return 'tk-pill-warn';
  if (status === 'FAILED') return 'tk-pill-down';
  return 'tk-pill-dim'; // CREATED | ARCHIVED
}

function directionCellColor(direction: string): string {
  if (direction === 'UP') return 'var(--bull)';
  if (direction === 'DOWN') return 'var(--bear)';
  if (direction === 'FLAT') return 'var(--amber)';
  return 'var(--text-mid)';
}

export default function AiHistoryTable({
  predictions,
  page,
  pageSize,
  total,
  onPageChange,
}: {
  predictions: AiPrediction[];
  page: number;
  pageSize: number;
  total: number;
  onPageChange: (page: number) => void;
}) {
  const totalPages = Math.max(1, Math.ceil(total / pageSize));

  return (
    <div className="tk-table-wrap">
      <div className="overflow-x-auto">
        <table className="w-full">
          <thead>
            <tr>
              <th className="tk-th text-left">Date</th>
              <th className="tk-th text-left">Phase</th>
              <th className="tk-th text-left">Status</th>
              <th className="tk-th text-left">Direction</th>
              <th className="tk-th text-left">Confidence</th>
              <th className="tk-th text-left">Strategy</th>
              <th className="tk-th text-left">Outcome</th>
            </tr>
          </thead>
          <tbody>
            {predictions.length === 0 ? (
              <tr>
                <td className="tk-td" colSpan={7} style={{ color: 'var(--text-lo)' }}>
                  No predictions yet.
                </td>
              </tr>
            ) : (
              predictions.map((p) => {
                const confidence = p.confidenceCalibrated ?? p.confidenceRaw;
                return (
                  <tr key={p.id} className="tk-tr">
                    <td className="tk-td">{p.tradingDate}</td>
                    <td className="tk-td">P{p.phase}</td>
                    <td className="tk-td">
                      <span className={`tk-pill ${statusChipClass(p.status)}`}>{p.status}</span>
                      {p.degraded && (
                        <span className="tk-pill tk-pill-warn ml-1" title="Rules-only publish this run">
                          DEG
                        </span>
                      )}
                    </td>
                    <td className="tk-td" style={{ color: directionCellColor(p.direction) }}>
                      {p.direction}
                    </td>
                    <td className="tk-td">
                      {confidence != null ? `${Math.round(confidence * 100)}%` : '—'}
                    </td>
                    <td className="tk-td">{p.strategyRec ?? '—'}</td>
                    <td className="tk-td">
                      {p.directionHit == null ? (
                        <span style={{ color: 'var(--text-lo)' }}>pending</span>
                      ) : p.directionHit === 1 ? (
                        <span style={{ color: 'var(--bull)' }}>✓ hit</span>
                      ) : (
                        <span style={{ color: 'var(--bear)' }}>✗ miss</span>
                      )}
                    </td>
                  </tr>
                );
              })
            )}
          </tbody>
        </table>
      </div>
      {total > pageSize && (
        <div className="flex items-center justify-between px-3 py-2 text-[11px]" style={{ color: 'var(--text-mid)' }}>
          <span>
            Page {page} of {totalPages} ({total} total)
          </span>
          <div className="flex gap-1">
            <button
              onClick={() => onPageChange(page - 1)}
              disabled={page <= 1}
              className="btn-reset disabled:opacity-50"
            >
              ← Prev
            </button>
            <button
              onClick={() => onPageChange(page + 1)}
              disabled={page >= totalPages}
              className="btn-reset disabled:opacity-50"
            >
              Next →
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
