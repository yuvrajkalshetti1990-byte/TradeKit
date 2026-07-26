'use client';

/**
 * AiAgreementStrip — AI's own ladder read vs the Strike Selection Master's
 * ACTUAL S1-S5 selection, per-slot ✓/✗ (design §8.1-A2).
 *
 * The only actionable element in the whole AI view: "Use AI strikes" routes
 * through the EXISTING `POST /api/v1/automation/strike-master/manual`
 * endpoint (triggerStrikeMasterManual, services/automation.ts) — the SAME
 * human-manual pathway the QTP/settings UI already uses. This component
 * never calls a new or AI-owned mutation endpoint; it reuses the existing
 * one, unchanged, guarded behind an explicit confirm dialog.
 */

import { useState } from 'react';
import { triggerStrikeMasterManual } from '@/services/automation';
import type { AiAgreement } from '@/services/aiIntel';

export default function AiAgreementStrip({
  agreement,
  index,
  tradingDate,
  onApplied,
}: {
  agreement: AiAgreement;
  index: string;
  tradingDate: string;
  onApplied?: () => void;
}) {
  const [applying, setApplying] = useState(false);
  const [applyError, setApplyError] = useState<string | null>(null);
  const [applySuccess, setApplySuccess] = useState(false);

  if (!agreement.available) {
    return (
      <div className="tk-table-wrap p-3">
        <div className="tk-th !bg-transparent !border-0 !p-0 mb-1">Strike Agreement</div>
        <div className="text-[12px]" style={{ color: 'var(--text-lo)' }}>
          {agreement.reason === 'NO_MASTER_SELECTION'
            ? 'Strike Selection Master has not selected today yet.'
            : agreement.reason === 'NO_AI_LADDER'
              ? "Today's context pack is not available yet."
              : 'Agreement data unavailable.'}
        </div>
      </div>
    );
  }

  const allAgree = agreement.slots.every((s) => s.agrees);

  const handleUseAiStrikes = async () => {
    const confirmed = window.confirm(
      `Apply the AI's ${agreement.slots.length} strikes to the Strike Selection Master for ${index} ` +
      `(${tradingDate})? This posts through the existing MANUAL strike-selection endpoint — the same ` +
      `path a human typing strikes in already uses. It does not change engine execution mode.`,
    );
    if (!confirmed) return;

    setApplying(true);
    setApplyError(null);
    setApplySuccess(false);
    try {
      const res = await triggerStrikeMasterManual({
        index,
        date: tradingDate,
        strikes: agreement.slots.map((s) => ({ label: s.label, strike: s.aiStrike })),
      });
      const body = await res.json();
      if (res.ok && body?.data?.source) {
        setApplySuccess(true);
        onApplied?.();
      } else {
        setApplyError(body?.message ?? 'Failed to apply strikes.');
      }
    } catch {
      setApplyError('Network error applying strikes.');
    } finally {
      setApplying(false);
    }
  };

  return (
    <div className="tk-table-wrap p-3">
      <div className="flex items-center justify-between mb-2 flex-wrap gap-2">
        <div className="tk-th !bg-transparent !border-0 !p-0">
          Strike Agreement {agreement.masterSource && <span className="normal-case">({agreement.masterSource})</span>}
        </div>
        <button
          onClick={handleUseAiStrikes}
          disabled={applying}
          title="Applies the AI's ladder to the Strike Selection Master via the existing MANUAL endpoint — the same pathway a human typing strikes already uses. PAPER-agnostic; does not touch execution mode."
          className="btn-save disabled:opacity-50"
        >
          {applying ? '…' : 'Use AI strikes'}
        </button>
      </div>

      <div className="flex gap-2 flex-wrap">
        {agreement.slots.map((slot) => (
          <div
            key={slot.label}
            className="flex flex-col items-center px-2 py-1.5 rounded"
            style={{
              background: slot.agrees ? 'color-mix(in oklch, var(--bull) 10%, var(--bg-2))' : 'color-mix(in oklch, var(--bear) 10%, var(--bg-2))',
              border: `1px solid ${slot.agrees ? 'color-mix(in oklch, var(--bull) 35%, var(--line))' : 'color-mix(in oklch, var(--bear) 35%, var(--line))'}`,
            }}
          >
            <span className="text-[9px] uppercase tracking-wider" style={{ color: 'var(--text-lo)' }}>
              {slot.label} · {slot.role}
            </span>
            <span className="text-[13px] font-mono font-semibold" style={{ color: 'var(--text-hi)' }}>
              {slot.aiStrike.toLocaleString('en-IN')}
            </span>
            <span className="text-[11px]" style={{ color: slot.agrees ? 'var(--bull)' : 'var(--bear)' }}>
              {slot.agrees ? '✓' : `✗ ${slot.masterStrike?.toLocaleString('en-IN') ?? '—'}`}
            </span>
          </div>
        ))}
      </div>

      {allAgree && (
        <div className="text-[11px] mt-2" style={{ color: 'var(--bull)' }}>
          ✓ Fully agrees with the current Strike Selection Master.
        </div>
      )}
      {applySuccess && (
        <div className="text-[11px] mt-2" style={{ color: 'var(--bull)' }}>
          Applied — strikes saved as a MANUAL selection.
        </div>
      )}
      {applyError && (
        <div className="text-[11px] mt-2" style={{ color: 'var(--bear)' }}>
          {applyError}
        </div>
      )}
    </div>
  );
}
