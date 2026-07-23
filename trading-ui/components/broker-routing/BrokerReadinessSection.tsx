'use client'

import React from 'react';
import {
  chipCls, fmtCapIso, ReadinessChips,
  type ExecutionArm, type LiveReadinessVerdict, type Mode, type OperatorCapability,
  type PrepStep, type ReadinessRow, type Readiness, type Routing, type SystemInfo,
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
 * Phase F decomposition — the "Readiness" responsibility (Strategy Execution
 * mode orchestration + LIVE Authorization + Server Arm + Deployment Checklist
 * + Overall status + the PAPER→LIVE confirmation modal). Pure presentational;
 * `orchestrateMode`, the mount-scoped `usePolling(refreshLive, ...)`, and all
 * the readiness/capability/arm/sysInfo state stay owned by the parent
 * BrokerRoutingSettings — this component only renders what it's given and
 * raises the operator's mode-change intent via `onOrchestrateMode`.
 *
 * `buildChecklist()` is a pure derivation from the `liveRdy` prop and is only
 * ever rendered here, so it moved down with the section rather than staying
 * duplicated/exported from the parent.
 */

// Deployment checklist rows from backend evidence ONLY (no FE evaluation). Order
// matches the deployment-checklist spec; each row's OK condition is backend truth,
// the remediation label is a fixed UI hint.
function buildChecklist(liveRdy: LiveReadinessVerdict | null): ReadinessRow[] {
  const ev = (liveRdy?.evidence || {}) as Record<string, unknown>;
  const b = (k: string): boolean | null => {
    const v = ev[k];
    return v === true ? true : v === false ? false : null;
  };
  const yn = (v: boolean | null) => (v === true ? '✅ Ready' : '❌ Not Ready');
  const ksEngaged = liveRdy?.killSwitchEngaged === true;
  const techCap = liveRdy?.capabilityImplemented === true;
  const auth = liveRdy?.operatorCapabilityEnabled === true;
  return [
    { label: 'Operator Authorization', display: auth ? '✅ Ready' : '❌ Not Ready', ok: auth, remediation: 'Enable LIVE Authorization above' },
    { label: 'Technical Capability', display: techCap ? '✅ Ready' : '❌ Not Ready', ok: techCap, remediation: 'Execution pipeline unavailable — check backend health/build' },
    { label: 'Server Armed', display: yn(b('executionArmed')), ok: b('executionArmed') === true, remediation: 'Arm this host for LIVE execution (control below)' },
    { label: 'Kill Switch', display: ksEngaged ? '❌ Not Ready' : '✅ Ready', ok: !ksEngaged, remediation: 'Disengage the Kill Switch' },
    { label: 'Broker Session', display: yn(b('brokerSessionReady')), ok: b('brokerSessionReady') === true, remediation: 'Validate Zerodha account (Broker Accounts → Validate)' },
    { label: 'Instrument Master', display: yn(b('instrumentMasterReady')), ok: b('instrumentMasterReady') === true, remediation: 'Refresh instruments master (instruments.csv)' },
    { label: 'Static IP', display: yn(b('staticIpv4Ok')), ok: b('staticIpv4Ok') === true, remediation: 'Whitelist the current egress IP with the broker' },
    { label: 'Risk Configuration', display: yn(b('riskLimitsConfigured')), ok: b('riskLimitsConfigured') === true, remediation: 'Configure Risk Limits (Risk settings)' },
    { label: 'Market Data', display: yn(b('marketDataFresh')), ok: b('marketDataFresh') === true, remediation: 'Start the engine / wait for fresh ticks' },
    { label: 'Day Open', display: yn(b('dayOpenOk')), ok: b('dayOpenOk') === true, remediation: 'Wait for 09:15 day-open capture' },
    { label: 'Reconciliation', display: yn(b('reconLoopHealthyOrOff')), ok: b('reconLoopHealthyOrOff') === true, remediation: 'Resolve in-flight/UNKNOWN live orders; recon loop must be healthy' },
  ];
}

interface Props {
  routing: Routing;
  readiness: Readiness | null;
  capability: OperatorCapability | null;
  arm: ExecutionArm | null;
  liveRdy: LiveReadinessVerdict | null;
  sysInfo: SystemInfo | null;
  syncSteps: { step: string; ok: boolean; error?: string }[] | null;
  showLiveConfirm: boolean;
  /** Opens the PAPER→LIVE confirm modal. Also clears stale syncSteps from a
   *  prior switch, exactly like the original inline handler. */
  onOpenLiveConfirm: () => void;
  onCancelLiveConfirm: () => void;
  liveSwitchBusy: boolean;
  lastChecked: Date | null;
  refreshMs: number;
  onOrchestrateMode: (mode: Mode) => void;
  /** Preparation steps from /api/v1/live/execution-mode → preparation[] (Phase 2a).
   *  Display-only; moved here from the dashboard. null when no exec-mode data yet. */
  preparation: PrepStep[] | null;
}

export default function BrokerReadinessSection({
  routing, readiness, capability, arm, liveRdy, sysInfo, syncSteps,
  showLiveConfirm, onOpenLiveConfirm, onCancelLiveConfirm, liveSwitchBusy, lastChecked, refreshMs,
  onOrchestrateMode, preparation,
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
          {/* The SINGLE operator control (LIVE-12 revision). Selecting a mode
              orchestrates every software-controlled gate on the backend. */}
          <div className="flex gap-2 p-1 bg-gray-800 rounded-lg w-fit">
            <button
              type="button"
              onClick={() => routing.strategyExecutionMode !== 'PAPER' && !liveSwitchBusy && onOrchestrateMode('PAPER')}
              disabled={liveSwitchBusy}
              className={`px-4 py-1.5 text-sm font-medium rounded-md ${
                routing.strategyExecutionMode === 'PAPER' ? 'bg-blue-600 text-white' : 'text-gray-400 hover:text-white'
              }`}
            >
              📝 PAPER
            </button>
            <button
              type="button"
              onClick={() => { if (routing.strategyExecutionMode !== 'LIVE' && !liveSwitchBusy) { onOpenLiveConfirm(); } }}
              disabled={liveSwitchBusy || !sysInfo?.operatorIdentity}
              title={!sysInfo?.operatorIdentity ? 'No operator identity configured' : 'Switch to LIVE (auto-synchronizes all gates)'}
              className={`px-4 py-1.5 text-sm font-medium rounded-md ${
                routing.strategyExecutionMode === 'LIVE' ? 'bg-red-600 text-white' : 'text-gray-400 hover:text-white'
              } disabled:opacity-40 disabled:cursor-not-allowed`}
            >
              {liveSwitchBusy ? '⏳ Syncing…' : '🔴 LIVE'}
            </button>
          </div>
          {syncSteps && (
            <div className="mt-2 text-[11px] space-y-0.5">
              <div className="text-gray-400">Automatic synchronization:</div>
              {syncSteps.map((s) => (
                <div key={s.step} className={s.ok ? 'text-green-300' : 'text-red-300'}>
                  {s.ok ? '✓' : '✗'} {s.step}{s.error ? ` — ${s.error}` : ''}
                </div>
              ))}
            </div>
          )}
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
              </li>
            ))}
          </ul>
        </div>
      )}

      {/* Overall LIVE status + final PAPER→LIVE switch trigger */}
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

      {/* Final LIVE confirmation (triggered by the Execution Mode selector).
          Switching to LIVE auto-synchronizes capability + arm, then evaluates
          readiness. Mode stays LIVE even if not ready — blockers are shown, never
          silently reverted. Backend runtime gates are never bypassed. */}
      {showLiveConfirm && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4">
          <div className="bg-gray-900 border border-red-700/50 rounded-lg p-5 max-w-lg w-full max-h-[90vh] overflow-y-auto">
            <h3 className="text-base font-bold text-red-300 mb-1">⚠ Enable LIVE Strategy Execution</h3>
            <p className="text-xs text-gray-400 mb-3">You are about to enable LIVE Strategy Execution. The backend will automatically enable authorization + arm this host, then evaluate readiness. The mode stays LIVE even if a prerequisite is not yet satisfied — you then resolve the blocker. No order is placed by this action.</p>
            <div className="grid grid-cols-1 gap-y-1 mb-3">
              {rows.map((r) => (
                <div key={r.label} className="flex items-center justify-between text-xs">
                  <span className="text-gray-400">{r.label}</span>
                  <span className={r.ok ? 'text-green-300' : 'text-red-300'}>{r.display}</span>
                </div>
              ))}
            </div>
            <div className="flex justify-end gap-2">
              <button onClick={onCancelLiveConfirm}
                className="px-3 py-1.5 text-xs rounded border border-gray-600 text-gray-300 hover:bg-gray-800">
                Cancel
              </button>
              <button
                onClick={() => onOrchestrateMode('LIVE')}
                disabled={liveSwitchBusy}
                className="px-3 py-1.5 text-xs font-bold rounded border bg-red-600/30 text-red-200 border-red-600/50 hover:bg-red-600/40 disabled:opacity-40 disabled:cursor-not-allowed"
              >
                {liveSwitchBusy ? 'Synchronizing…' : 'Confirm — Switch to LIVE'}
              </button>
            </div>
          </div>
        </div>
      )}
    </section>
  );
}
