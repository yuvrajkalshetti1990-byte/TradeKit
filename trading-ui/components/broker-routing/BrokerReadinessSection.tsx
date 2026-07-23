'use client'

import React from 'react';
import {
  buildChecklist, chipCls, fmtCapIso, ReadinessChips,
  type ExecutionArm, type LiveReadinessVerdict, type Mode, type OperatorCapability,
  type PrepStep, type Readiness, type SystemInfo,
} from './shared';

// Preparation-step glyph/colour helpers (Phase 2a). Mirrors the semantics the
// dashboard ExecutionModePanel used before the display moved here: ✓ ready,
// ⏳ recoverable-pending, ✗ hard-blocked, ○ unknown. Display-only.
const prepGlyph = (s: PrepStep): string =>
  s.ok === true ? '✓' : s.ok === false && s.recoverable ? '⏳' : s.ok === false ? '✗' : '○';
const prepGlyphColor = (s: PrepStep): string =>
  s.ok === true ? 'text-green-400' : s.ok === false && s.recoverable ? 'text-amber-400'
    : s.ok === false ? 'text-red-400' : 'text-gray-500';

/**
 * The "Readiness" responsibility — LIVE Authorization + Server Arm + Deployment
 * Checklist + Preparation steps + Overall status. Pure presentational; all
 * readiness/capability/arm/sysInfo state stays owned by the parent
 * BrokerRoutingSettings.
 *
 * Phase 2b: this section NO LONGER mutates execution mode. The single mutable
 * PAPER/LIVE control (with its confirmation modal + operator-identity gate) lives
 * on the dashboard. Here the mode is shown READ-ONLY, with a pointer to the
 * dashboard control. `buildChecklist()` is shared (broker-routing/shared) so the
 * dashboard confirm modal and this gate render the identical 11 rows.
 */

interface Props {
  /** Current execution-orchestrator selected mode (GET /api/v1/live/execution-mode →
   *  selectedMode) — the SAME authority the dashboard mutates. Read-only here; updates
   *  within one poll tick after a dashboard mode change. */
  currentMode: Mode;
  readiness: Readiness | null;
  capability: OperatorCapability | null;
  arm: ExecutionArm | null;
  liveRdy: LiveReadinessVerdict | null;
  sysInfo: SystemInfo | null;
  lastChecked: Date | null;
  refreshMs: number;
  /** Preparation steps from /api/v1/live/execution-mode → preparation[] (Phase 2a).
   *  Display-only; moved here from the dashboard. null when no exec-mode data yet. */
  preparation: PrepStep[] | null;
}

export default function BrokerReadinessSection({
  currentMode, readiness, capability, arm, liveRdy, sysInfo, lastChecked, refreshMs, preparation,
}: Props) {
  const rows = buildChecklist(liveRdy);
  const liveReady = liveRdy?.liveReady === true;
  const blocked = rows.filter((r) => !r.ok);

  return (
    <section className="space-y-4">
      <h4 className="text-sm font-semibold text-blue-300 uppercase tracking-wide">2. Strategy Execution</h4>
      <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
        <div>
          <label className="block text-sm text-gray-400 mb-1">Broker</label>
          <select className={`w-full px-3 py-2 bg-gray-800 border border-gray-700 rounded-md text-white focus:outline-none focus:border-blue-500 opacity-70 cursor-not-allowed`} value="ZERODHA" disabled>
            <option value="ZERODHA">ZERODHA</option>
          </select>
          <p className="text-xs text-gray-500 mt-1">Strategy execution is fixed to Zerodha.</p>
        </div>
        <div>
          <label className="block text-sm text-gray-400 mb-1">Execution Mode</label>
          {/* Phase 2b: READ-ONLY here. The single mutable PAPER/LIVE control (with its
              confirmation modal + operator-identity gate) lives on the dashboard. This
              shows the current routing mode and points there. */}
          <div className="flex items-center gap-2">
            {currentMode === 'LIVE' ? (
              <span className={`${chipCls} bg-red-900/40 text-red-300 border-red-700`}>🔴 LIVE</span>
            ) : (
              <span className={`${chipCls} bg-amber-900/40 text-amber-300 border-amber-700`}>📝 PAPER</span>
            )}
            <span className="text-xs text-gray-500">read-only</span>
          </div>
          <p className="text-[11px] text-gray-500 mt-1">
            Change the mode from the dashboard <span className="text-gray-300">Execution Mode</span> control.
          </p>
        </div>
      </div>
      <ReadinessChips r={readiness?.roles?.strategyExecution} isExec={true} />
      {(() => {
        const zp = readiness?.roles?.strategyExecution?.zerodhaProfile;
        if (!zp) return null;
        const cap = (ok: boolean | undefined, label: string) => (
          <span
            className={`${chipCls} ${ok ? 'bg-green-900/30 text-green-300 border-green-800' : 'bg-gray-800 text-gray-500 border-gray-700'}`}
          >
            {ok ? '✓' : '✗'} {label}
          </span>
        );
        return (
          <div className="flex flex-wrap items-center gap-1.5 mt-1">
            <span className="text-xs text-gray-400">Zerodha profile:</span>
            <span className={`${chipCls} bg-gray-800 text-gray-300 border-gray-600`}>
              token {zp.tokenStatus || 'UNKNOWN'}
            </span>
            {zp.profileValidated && cap(zp.nfoAvailable, 'NFO')}
            {zp.profileValidated && cap(zp.capabilities?.mis || zp.capabilities?.nrml, 'MIS/NRML')}
            {zp.profileValidated && cap(zp.orderTypesAvailable, 'MARKET/LIMIT')}
            {!zp.profileValidated && (
              <span className="text-xs text-gray-500">not validated — click Validate on the Zerodha account</span>
            )}
          </div>
        );
      })()}

      {/* ── LIVE Authorization (status indicator) — auto-synced by Execution Mode.
          No manual control: the Execution Mode selector orchestrates this. */}
      <div className="mt-2 p-3 bg-[#111827] border border-gray-700 rounded-md space-y-3">
        <div className="flex items-center justify-between gap-2">
          <span className="text-sm font-medium text-white">LIVE Authorization</span>
          {capability?.enabled ? (
            <span className={`${chipCls} bg-red-900/40 text-red-300 border-red-700`}>● ENABLED</span>
          ) : (
            <span className={`${chipCls} bg-green-900/40 text-green-300 border-green-700`}>○ DISABLED</span>
          )}
        </div>
        <p className="text-[11px] text-gray-500">
          Auto-synchronized when Execution Mode changes — shown for diagnostics only.
        </p>
        <div className="grid grid-cols-2 sm:grid-cols-3 gap-x-4 gap-y-1 text-xs">
          <div><span className="text-gray-500">Authorized By: </span><span className="text-gray-300">{capability?.enabledBy || '—'}</span></div>
          <div><span className="text-gray-500">Authorized At: </span><span className="text-gray-300">{fmtCapIso(capability?.enabledAt)}</span></div>
          <div><span className="text-gray-500">Disabled By: </span><span className="text-gray-300">{capability?.disabledBy || '—'}</span></div>
          <div><span className="text-gray-500">Disabled At: </span><span className="text-gray-300">{fmtCapIso(capability?.disabledAt)}</span></div>
          <div className="col-span-2 sm:col-span-3"><span className="text-gray-500">Reason: </span><span className="text-gray-300">{capability?.reason || '—'}</span></div>
        </div>
      </div>

      {/* ── Server Arm (status indicator) — auto-synced by Execution Mode. */}
      <div className="mt-2 p-3 bg-[#111827] border border-gray-700 rounded-md space-y-3">
        <div className="flex items-center justify-between gap-2">
          <span className="text-sm font-medium text-white">Server Arm (this host)</span>
          {arm?.armed ? (
            <span className={`${chipCls} bg-red-900/40 text-red-300 border-red-700`}>● ARMED</span>
          ) : (
            <span className={`${chipCls} bg-green-900/40 text-green-300 border-green-700`}>○ DISARMED</span>
          )}
        </div>
        <p className="text-[11px] text-gray-500">
          Auto-synchronized when Execution Mode changes — shown for diagnostics only.
        </p>
        <div className="grid grid-cols-2 sm:grid-cols-3 gap-x-4 gap-y-1 text-xs">
          <div><span className="text-gray-500">Armed By: </span><span className="text-gray-300">{arm?.armedBy || '—'}</span></div>
          <div><span className="text-gray-500">Armed At: </span><span className="text-gray-300">{fmtCapIso(arm?.armedAt)}</span></div>
          <div><span className="text-gray-500">Disarmed By: </span><span className="text-gray-300">{arm?.disarmedBy || '—'}</span></div>
          <div><span className="text-gray-500">Disarmed At: </span><span className="text-gray-300">{fmtCapIso(arm?.disarmedAt)}</span></div>
          <div className="col-span-2 sm:col-span-3"><span className="text-gray-500">Reason: </span><span className="text-gray-300">{arm?.reason || '—'}</span></div>
        </div>
      </div>

      {/* ── Deployment Checklist + Overall LIVE Status — LIVE-11E ───────
          Every value is sourced from GET /api/v1/live/readiness. No frontend
          readiness logic; the remediation hint per row is a fixed label. */}
      <div className="mt-2 p-3 bg-[#111827] border border-gray-700 rounded-md">
        <div className="text-sm font-medium text-white mb-2">Deployment Checklist</div>
        {liveRdy === null ? (
          <div className="text-xs text-gray-500">No readiness data.</div>
        ) : (
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-x-6 gap-y-1">
            {rows.map((r) => (
              <div key={r.label} className="flex items-center justify-between text-xs py-0.5">
                <span className="text-gray-400">{r.label}</span>
                <span className={r.ok ? 'text-green-300' : 'text-red-300'}>{r.display}</span>
              </div>
            ))}
          </div>
        )}
        {/* Last refresh / interval / backend time */}
        <div className="mt-3 pt-2 border-t border-gray-700/60 grid grid-cols-2 sm:grid-cols-3 gap-x-4 gap-y-1 text-[11px] text-gray-500">
          <div>Last Checked: <span className="text-gray-300">{lastChecked ? lastChecked.toLocaleString() : '—'}</span></div>
          <div>Auto Refresh: <span className="text-gray-300">Every {Math.round(refreshMs / 1000)} seconds</span></div>
          <div>Backend Time: <span className="text-gray-300">{fmtCapIso(sysInfo?.backendTime)}</span></div>
        </div>
      </div>

      {/* Backend build information */}
      <div className="mt-2 p-3 bg-[#111827] border border-gray-700 rounded-md grid grid-cols-2 sm:grid-cols-3 gap-x-4 gap-y-1 text-xs">
        <div className="col-span-2 sm:col-span-3 text-sm font-medium text-white mb-1">Backend Build</div>
        <div><span className="text-gray-500">Version: </span><span className="text-gray-300">{sysInfo?.version || '—'}</span></div>
        <div><span className="text-gray-500">Git Commit: </span><span className="text-gray-300 font-mono">{sysInfo?.gitCommit || '—'}</span></div>
        <div><span className="text-gray-500">Started At: </span><span className="text-gray-300">{fmtCapIso(sysInfo?.startedAt)}</span></div>
      </div>

      {/* Preparation steps (Phase 2a) — moved from the dashboard ExecutionModePanel.
          Backend-owned diagnostic detail (execution-mode preparation[]); the dashboard
          now shows only a one-line blocker count that points here. Display-only. */}
      {preparation && preparation.length > 0 && (
        <div className="mt-2 p-3 bg-[#111827] border border-gray-700 rounded-md">
          <div className="text-sm font-medium text-white mb-2">Preparation Steps</div>
          <div className="flex flex-col gap-1">
            {preparation.map((s, i) => (
              <div key={i} className="flex items-start gap-2 text-xs">
                <span className={`font-bold w-3 shrink-0 ${prepGlyphColor(s)}`}>{prepGlyph(s)}</span>
                <span className="text-gray-300">{s.message}</span>
              </div>
            ))}
          </div>
        </div>
      )}

      {/* Blocking reason + remediation (only when not READY) */}
      {liveRdy !== null && !liveReady && blocked.length > 0 && (
        <div className="mt-2 p-3 bg-red-950/20 border border-red-800/60 rounded-md">
          <div className="text-sm font-medium text-red-200 mb-2">LIVE cannot start because</div>
          <ul className="space-y-1.5">
            {blocked.map((r) => (
              <li key={r.label} className="text-xs">
                <span className="text-red-300">• {r.label}</span>
                <span className="text-gray-400"> — {r.remediation}</span>
                {/* Phase 3: the Reconciliation blocker's recovery action lives on the
                    Validation tab (Reconcile & Recover). Link there — desktop only, since
                    the Validation tab is not rendered on mobile. */}
                {r.label === 'Reconciliation' && (
                  <button
                    type="button"
                    onClick={() => window.dispatchEvent(new CustomEvent('tk:open-validation'))}
                    className="hidden sm:inline ml-1 text-blue-300 hover:text-blue-200 underline underline-offset-2"
                  >
                    Open recovery →
                  </button>
                )}
              </li>
            ))}
          </ul>
        </div>
      )}

      {/* Overall LIVE status (read-only verdict) */}
      <div className="mt-2 flex items-center justify-between gap-2 p-3 bg-[#111827] border border-gray-700 rounded-md">
        <span className="text-sm font-medium text-white">Overall</span>
        {liveRdy === null ? (
          <span className={`${chipCls} bg-gray-800 text-gray-400 border-gray-600`}>UNKNOWN</span>
        ) : liveReady ? (
          <span className={`${chipCls} bg-green-900/40 text-green-300 border-green-700`}>🟢 LIVE READY</span>
        ) : (
          <span className={`${chipCls} bg-red-900/40 text-red-300 border-red-700`}>🔴 LIVE BLOCKED</span>
        )}
      </div>

    </section>
  );
}
