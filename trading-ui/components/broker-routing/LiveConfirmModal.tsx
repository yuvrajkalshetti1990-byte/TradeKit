'use client'

import React from 'react';
import { type ReadinessRow } from './shared';

/**
 * Phase 2b — PAPER→LIVE confirmation modal. Pure presentational; the single mutable
 * mode control lives on the dashboard (StartupOrchestrator), which owns all state,
 * the one-shot readiness/system-info fetch, and the setExecutionMode mutation. This
 * component only renders the checklist + operator-identity gate and raises confirm/
 * cancel intent.
 *
 * Safety semantics (mirrors the retired Broker Routing modal, now the ONLY mutable
 * path): confirm is disabled without a configured operator identity; the mutation the
 * parent fires records that real identity (never the hardcoded 'OPERATOR'); switching
 * to LIVE never places an order and the mode is never silently reverted — post-switch
 * blockers/sync steps are shown so the operator resolves them.
 */

interface Props {
  open: boolean;
  rows: ReadinessRow[];
  /** Real operator identity from GET /api/v1/system/info. null → confirm disabled. */
  operatorIdentity: string | null;
  busy: boolean;
  /** Optional post-switch synchronization steps returned by the mutation (if any). */
  syncSteps: { step: string; ok: boolean; error?: string }[] | null;
  /** Rejection / error message from the mutation (e.g. backend 409), shown in place. */
  errorMsg: string | null;
  onConfirm: () => void;
  onCancel: () => void;
}

export default function LiveConfirmModal({
  open, rows, operatorIdentity, busy, syncSteps, errorMsg, onConfirm, onCancel,
}: Props) {
  if (!open) return null;
  const identityMissing = !operatorIdentity;
  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4">
      <div className="bg-gray-900 border border-red-700/50 rounded-lg p-5 max-w-lg w-full max-h-[90vh] overflow-y-auto">
        <h3 className="text-base font-bold text-red-300 mb-1">⚠ Enable LIVE Strategy Execution</h3>
        <p className="text-xs text-gray-400 mb-3">
          You are about to enable LIVE Strategy Execution. The backend will automatically
          enable authorization + arm this host, then evaluate readiness. The mode stays
          LIVE even if a prerequisite is not yet satisfied — you then resolve the blocker.
          No order is placed by this action.
        </p>

        <div className="grid grid-cols-1 gap-y-1 mb-3">
          {rows.map((r) => (
            <div key={r.label} className="flex items-center justify-between text-xs">
              <span className="text-gray-400">{r.label}</span>
              <span className={r.ok ? 'text-green-300' : 'text-red-300'}>{r.display}</span>
            </div>
          ))}
        </div>

        {/* Operator identity — the mutation records this exact value as selectedBy. */}
        <div className="text-[11px] mb-2">
          <span className="text-gray-500">Operator identity: </span>
          {identityMissing ? (
            <span className="text-red-300">not configured — LIVE change blocked</span>
          ) : (
            <span className="text-gray-300 font-mono">{operatorIdentity}</span>
          )}
        </div>

        {/* Post-switch synchronization result (only when the mutation returned steps). */}
        {syncSteps && (
          <div className="mb-2 text-[11px] space-y-0.5">
            <div className="text-gray-400">Automatic synchronization:</div>
            {syncSteps.map((s) => (
              <div key={s.step} className={s.ok ? 'text-green-300' : 'text-red-300'}>
                {s.ok ? '✓' : '✗'} {s.step}{s.error ? ` — ${s.error}` : ''}
              </div>
            ))}
          </div>
        )}

        {errorMsg && (
          <div className="mb-2 text-[11px] text-red-200 bg-red-500/10 border border-red-500/30 rounded px-2 py-1.5">
            {errorMsg}
          </div>
        )}

        <div className="flex justify-end gap-2">
          <button
            onClick={onCancel}
            className="px-3 py-1.5 text-xs rounded border border-gray-600 text-gray-300 hover:bg-gray-800"
          >
            Cancel
          </button>
          <button
            onClick={onConfirm}
            disabled={busy || identityMissing}
            title={identityMissing ? 'No operator identity configured' : 'Switch to LIVE (auto-synchronizes all gates)'}
            className="px-3 py-1.5 text-xs font-bold rounded border bg-red-600/30 text-red-200 border-red-600/50 hover:bg-red-600/40 disabled:opacity-40 disabled:cursor-not-allowed"
          >
            {busy ? 'Synchronizing…' : 'Confirm — Switch to LIVE'}
          </button>
        </div>
      </div>
    </div>
  );
}
