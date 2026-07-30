'use client';

/**
 * AiRunStatus — last job runs, degraded/circuit-breaker banners, and the
 * manual re-run buttons (design §8.1-A6). Only Phase 1 is implemented
 * (PR-9/PR-10) — the button is honest about that rather than pretending
 * Phase 0/2 buttons work (CLAUDE.md §10: never silently fake behavior).
 */

import { useState } from 'react';
import { triggerAiRun } from '@/services/aiIntel';
import type { AiStatusResponse } from '@/services/aiIntel';

export default function AiRunStatus({
  status,
  index,
  onRerun,
}: {
  status: AiStatusResponse['data'] | null;
  index: string;
  onRerun?: () => void;
}) {
  const [running, setRunning] = useState(false);
  const [runMessage, setRunMessage] = useState<string | null>(null);

  const handleManualRun = async () => {
    setRunning(true);
    setRunMessage(null);
    try {
      const res = await triggerAiRun('phase1', index);
      const body = await res.json();
      if (res.status === 429) {
        setRunMessage(body?.message ?? 'Rate-limited — try again shortly.');
      } else if (res.ok) {
        setRunMessage(`Result: ${body?.data?.status ?? 'unknown'}`);
        onRerun?.();
      } else {
        setRunMessage(body?.message ?? 'Manual re-run failed.');
      }
    } catch {
      setRunMessage('Network error triggering re-run.');
    } finally {
      setRunning(false);
    }
  };

  if (!status) {
    return (
      <div className="tk-table-wrap p-3 text-[12px]" style={{ color: 'var(--text-lo)' }}>
        Loading engine status…
      </div>
    );
  }

  const circuitOpen = status.circuitBreaker?.open;

  return (
    <div className="tk-table-wrap p-3">
      <div className="flex items-center justify-between mb-2 flex-wrap gap-2">
        <div className="tk-th !bg-transparent !border-0 !p-0">Run Status</div>
        <div className="flex items-center gap-2">
          <span className={`tk-pill ${status.masterEnabled ? 'tk-pill-up' : 'tk-pill-dim'}`}>
            {status.masterEnabled ? '● ENGINE ON' : '○ ENGINE OFF'}
          </span>
          <button onClick={handleManualRun} disabled={running || !status.masterEnabled} className="btn-save disabled:opacity-50"
            title="Manually re-run Phase 1 (pre-open) for the selected index. Rate-limited to once per minute.">
            {running ? '…' : 'Re-run Phase 1'}
          </button>
        </div>
      </div>

      {circuitOpen && (
        <div className="text-[11px] mb-2 px-2 py-1 rounded" style={{ color: 'var(--bear)', background: 'color-mix(in oklch, var(--bear) 12%, var(--bg-2))' }}>
          ⚠ LLM circuit breaker OPEN ({status.circuitBreaker.consecutiveFailures} consecutive failures, reason: {status.circuitBreaker.lastReason ?? 'unknown'}).
          The engine is publishing rules-only recommendations until manually reset.
        </div>
      )}

      {runMessage && (
        <div className="text-[11px] mb-2" style={{ color: 'var(--text)' }}>
          {runMessage}
        </div>
      )}

      <div className="text-[10px]" style={{ color: 'var(--text-lo)' }}>
        Rules {status.rulesVersion} · Prompts p1={status.promptVersions?.phase1 ?? '—'}
      </div>

      {status.recentRunLog?.length > 0 && (
        <div className="overflow-x-auto">
          <table className="w-full mt-2">
            <thead>
              <tr>
                <th className="tk-th text-left">Job</th>
                <th className="tk-th text-left">Status</th>
                <th className="tk-th text-left">Error</th>
              </tr>
            </thead>
            <tbody>
              {status.recentRunLog.slice(0, 8).map((row, i) => (
                <tr key={i} className="tk-tr">
                  <td className="tk-td">{row.job}</td>
                  <td className="tk-td">{row.status}</td>
                  <td
                    className="tk-td truncate max-w-[320px]"
                    title={row.error ?? undefined}
                    style={{ color: row.error ? 'var(--bear)' : 'var(--text-lo)' }}
                  >
                    {row.error ?? '—'}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
