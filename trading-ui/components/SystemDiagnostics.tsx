'use client';

/**
 * System Diagnostics — single read-only status board.
 *
 * LIVE-18: consumes ONE endpoint — GET /api/v1/system/diagnostics — the unified
 * operational source of truth. That backend endpoint aggregates every authority
 * (strategy status, execution orchestrator, broker capability authority,
 * reconciliation state, live readiness) into one snapshot, so the UI can never
 * display two endpoints disagreeing. Presentation ONLY — no logic, no fabrication.
 * Rows come straight from the endpoint's `components[]`.
 */

import { useDiagnostics } from '@/providers/ValidationProvider';

type Tone = 'ok' | 'bad' | 'warn' | 'info' | 'neutral';

type DiagItem = {
  component: string;
  status: string; // OK | WARN | BLOCKED | WAITING | STOPPED | UNKNOWN
  reason: string;
  evidence: Record<string, unknown>;
  lastUpdated: string | null;
};

function toneFor(status: string): Tone {
  switch (status) {
    case 'OK':
      return 'ok';
    case 'BLOCKED':
      return 'bad';
    case 'WARN':
      return 'warn';
    case 'WAITING':
      return 'info'; // informational — not an error (e.g. market closed)
    default:
      return 'neutral'; // STOPPED / UNKNOWN
  }
}

const toneClass = (t: Tone) =>
  t === 'ok'
    ? 'text-green-300'
    : t === 'bad'
    ? 'text-red-300'
    : t === 'warn'
    ? 'text-yellow-300'
    : t === 'info'
    ? 'text-blue-300'
    : 'text-gray-300';

const statusGlyph = (status: string) =>
  status === 'OK'
    ? '✅'
    : status === 'BLOCKED'
    ? '✗'
    : status === 'WARN'
    ? '⚠'
    : status === 'WAITING'
    ? '⏳'
    : '•';

/** Compact one-line evidence summary — shows the operationally meaningful fields
 *  per component. Never fabricates: missing values render as "—". */
function evidenceLine(it: DiagItem): string {
  const e = it.evidence || {};
  const g = (k: string): string => {
    const v = e[k];
    if (v === null || v === undefined || v === '') return '—';
    if (typeof v === 'object') return JSON.stringify(v);
    return String(v);
  };
  const cap = (k: string): string => {
    const c = e[k] as { status?: string; httpCode?: number; error?: string } | undefined;
    if (!c) return '—';
    return `${c.status ?? '?'}${c.httpCode != null ? ` (HTTP ${c.httpCode})` : c.error ? ` (${c.error})` : ''}`;
  };
  switch (it.component) {
    case 'Engine':
      return `running=${g('engineRunning')} · since ${g('runningSince')} · breach=${g('invariantBreach')}`;
    case 'Market':
      return `tick ${g('lastTick')} · fresh=${g('marketDataFresh')} · dayOpen ${g('dayOpen')} (${g('dayOpenSource')})`;
    case 'Strategy':
      return `bar ${g('lastEvaluatedBar')} · sig ${g('lastSignal')} · rej ${g('lastRejection')} · regime ${g('regime')}`;
    case 'Execution':
      return `mode ${g('selectedMode')} · status ${g('executionStatus')} · eStop=${g('emergencyStop')}`;
    case 'Broker':
      return `login ${cap('loginSession')} · OB ${cap('orderBook')} · TB ${cap('tradeBook')} · POS ${cap('positions')} · acct ${g('clientId')}`;
    case 'Reconciliation': {
      const hist = e['historical'] === true ? ' · HISTORICAL (re-verified at LIVE startup)' : '';
      return `status ${g('status')} · blockers ${g('blockingReasons')} · checked ${fmtTs((e['checkedAt'] as string) ?? null)}${hist}`;
    }
    case 'Readiness': {
      const ip = e['staticIp'] as { detected?: string; expected?: string; match?: boolean } | undefined;
      const ipStr = ip ? `IP ${ip.detected ?? '—'}${ip.match === true ? ' ✓' : ip.match === false ? ' ✗' : ''}` : 'IP —';
      return `live=${g('liveReady')} · kill=${g('killSwitchEngaged')} · armed=${g('executionArmed')} · ${ipStr}`;
    }
    default:
      return it.reason || '—';
  }
}

function fmtTs(ts: string | null): string {
  if (!ts) return '—';
  const d = new Date(ts);
  return isNaN(d.getTime()) ? ts : d.toLocaleTimeString('en-GB');
}

// pollMs is gone: ValidationProvider owns the interval (UI_ARCHITECTURE §3).
export default function SystemDiagnostics({ indexName }: { indexName: string }) {
  // Phase 3/4: ValidationProvider owns the single /system/diagnostics poll (5s);
  // this component derives its view from the payload. Rows for a different index
  // are never shown (an index switch renders empty until the new payload lands).
  const { diagnostics, diagnosticsError } = useDiagnostics();
  const matchesIndex = !!diagnostics && (!diagnostics.index || diagnostics.index === indexName);
  const items: DiagItem[] = matchesIndex ? (diagnostics!.components as DiagItem[]) : [];
  const genAt: string = matchesIndex ? diagnostics!.generatedAt : '';
  const respIndex: string = matchesIndex ? diagnostics!.index : '';
  const err: string = diagnosticsError ?? '';

  return (
    <section className="bg-gray-800 border border-gray-700 rounded-md p-4">
      <div className="flex items-center justify-between mb-3">
        <div>
          <h3 className="text-sm font-semibold">
            System Diagnostics
            <span className="ml-2 text-[11px] font-medium text-blue-300">{respIndex || indexName}</span>
          </h3>
          <p className="text-[11px] text-gray-500">
            Single source of truth — GET /api/v1/system/diagnostics?index={indexName}. Read-only.
          </p>
        </div>
        <span className="text-[11px] text-gray-500">
          {err ? <span className="text-red-400">error: {err}</span> : genAt && `updated ${fmtTs(genAt)}`}
        </span>
      </div>
      <table className="w-full text-xs">
        <thead>
          <tr className="text-gray-500 text-left border-b border-gray-700">
            <th className="py-1 font-medium w-32">Component</th>
            <th className="py-1 font-medium w-40">Status / Reason</th>
            <th className="py-1 font-medium">Evidence</th>
            <th className="py-1 font-medium w-20 text-right">Updated</th>
          </tr>
        </thead>
        <tbody>
          {items.map((it) => {
            const tone = toneFor(it.status);
            return (
              <tr key={it.component} className="border-b border-gray-800/60 align-top">
                <td className="py-1.5 text-gray-300 font-medium">{it.component}</td>
                <td className={`py-1.5 font-medium ${toneClass(tone)}`}>
                  {statusGlyph(it.status)} {it.status}
                  <div className="text-[10px] text-gray-500 font-normal">{it.reason}</div>
                </td>
                <td className="py-1.5 text-gray-400 font-mono text-[10px] break-all">{evidenceLine(it)}</td>
                <td className="py-1.5 text-gray-500 text-right whitespace-nowrap">{fmtTs(it.lastUpdated)}</td>
              </tr>
            );
          })}
          {items.length === 0 && !err && (
            <tr>
              <td colSpan={4} className="py-2 text-gray-500">
                Loading…
              </td>
            </tr>
          )}
          {err && items.length === 0 && (
            <tr>
              <td colSpan={4} className="py-2 text-red-400">
                Diagnostics endpoint unreachable.
              </td>
            </tr>
          )}
        </tbody>
      </table>
    </section>
  );
}
