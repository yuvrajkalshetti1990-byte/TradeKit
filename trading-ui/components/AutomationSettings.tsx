'use client';

import React, { useEffect, useState } from 'react';

// Phase A — Automation settings UI. PAPER-only preferences. This panel persists
// user preferences for the (future) auto-start / auto-strike scheduler. It does
// NOT start the engine, fetch quotes, or select strikes (Phases B/C). Status
// fields below are placeholders until the scheduler/Strike-Selection-Master land.

interface AutomationSettingsState {
  autoStartPaperEngineEnabled: boolean;
  autoStartPaperEngineTimeIst: string;
  autoStrikeSelectionEnabled: boolean;
  autoStrikeSelectionTimeIst: string;
  autoStrikeSelectionSource: string;
  autoStrikeManualOverrideAllowed: boolean;
  defaultIndex: string;
}

const DEFAULTS: AutomationSettingsState = {
  autoStartPaperEngineEnabled: true,
  autoStartPaperEngineTimeIst: '09:01',
  autoStrikeSelectionEnabled: true,
  autoStrikeSelectionTimeIst: '09:08',
  autoStrikeSelectionSource: 'LIVE_QUOTE',
  autoStrikeManualOverrideAllowed: true,
  defaultIndex: 'NIFTY',
};

const HHMM = /^([01]\d|2[0-3]):([0-5]\d)$/;

const AutomationSettings = () => {
  const [s, setS] = useState<AutomationSettingsState>(DEFAULTS);
  const [statusSource, setStatusSource] = useState<string>('NOT_SELECTED');
  const [schedulerWired, setSchedulerWired] = useState<boolean>(false);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [msg, setMsg] = useState<{ kind: 'ok' | 'err'; text: string } | null>(null);

  // Manual strike selection (Phase A-followup): preview via the existing
  // read-only auto-strikes endpoint, then save into the Strike Selection Master
  // as MANUAL (overrides auto for today). No engine control, no broker order.
  interface PreviewStrike { label: string; strike: number; ceSymbol: string | null; peSymbol: string | null; validationStatus: string; }
  interface PreviewData { resolvedStrikes: PreviewStrike[]; expiry: string | null; referencePrice: number | null; referenceMode: string; validationStatus: string; }
  const [manualRefPrice, setManualRefPrice] = useState<string>('');
  const [previewing, setPreviewing] = useState(false);
  const [preview, setPreview] = useState<PreviewData | null>(null);
  const [savingManual, setSavingManual] = useState(false);
  const [manualMsg, setManualMsg] = useState<{ kind: 'ok' | 'err'; text: string } | null>(null);

  const refreshStatus = async () => {
    try {
      const st = await fetch('/api/v1/automation/status');
      if (st.ok) {
        const sd = (await st.json()).data;
        setStatusSource(sd.strikeSelectionSource ?? 'NOT_SELECTED');
        setSchedulerWired(Boolean(sd.schedulerWired));
      }
    } catch {
      /* ignore */
    }
  };

  useEffect(() => {
    (async () => {
      try {
        const r = await fetch('/api/v1/automation/settings');
        if (r.ok) {
          const d = (await r.json()).data;
          setS({ ...DEFAULTS, ...d });
        }
        await refreshStatus();
      } catch {
        /* keep defaults */
      } finally {
        setLoading(false);
      }
    })();
  }, []);

  const runPreview = async () => {
    setPreviewing(true);
    setManualMsg(null);
    setPreview(null);
    try {
      const ref = manualRefPrice.trim();
      const params = new URLSearchParams({ index: s.defaultIndex, expiryMode: 'CURRENT_WEEKLY' });
      if (ref) {
        params.set('referenceMode', 'MANUAL');
        params.set('manualReferencePrice', ref);
      } else {
        params.set('referenceMode', 'LIVE_QUOTE');
        params.set('referenceTime', s.autoStrikeSelectionTimeIst);
      }
      const r = await fetch(`/api/v1/strategy/auto-strikes/preview?${params.toString()}`);
      const body = await r.json();
      if (body.status !== 'success') {
        setManualMsg({ kind: 'err', text: body.message || body.code || 'Preview failed.' });
        return;
      }
      const d = body.data;
      setPreview({
        resolvedStrikes: d.resolvedStrikes ?? [],
        expiry: d.expiry ?? null,
        referencePrice: d.reference?.price ?? null,
        referenceMode: d.reference?.mode ?? 'UNKNOWN',
        validationStatus: d.validation?.status ?? 'FAIL',
      });
    } catch {
      setManualMsg({ kind: 'err', text: 'Network error during preview.' });
    } finally {
      setPreviewing(false);
    }
  };

  const saveManual = async () => {
    if (!preview || preview.validationStatus !== 'PASS') return;
    setSavingManual(true);
    setManualMsg(null);
    try {
      const r = await fetch('/api/v1/automation/strike-master/manual', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          index: s.defaultIndex,
          strikes: preview.resolvedStrikes,
          expiry: preview.expiry,
        }),
      });
      if (r.ok) {
        setManualMsg({ kind: 'ok', text: 'Saved as MANUAL selection for today (overrides auto).' });
        await refreshStatus();
      } else {
        const e = await r.json().catch(() => ({}));
        setManualMsg({ kind: 'err', text: e.message || 'Manual save failed.' });
      }
    } catch {
      setManualMsg({ kind: 'err', text: 'Network error during save.' });
    } finally {
      setSavingManual(false);
    }
  };

  const timesValid =
    HHMM.test(s.autoStartPaperEngineTimeIst) && HHMM.test(s.autoStrikeSelectionTimeIst);

  const save = async () => {
    if (!timesValid) {
      setMsg({ kind: 'err', text: 'Times must be HH:mm (24h IST).' });
      return;
    }
    setSaving(true);
    setMsg(null);
    try {
      const r = await fetch('/api/v1/automation/settings', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(s),
      });
      if (r.ok) {
        setS({ ...DEFAULTS, ...(await r.json()).data });
        setMsg({ kind: 'ok', text: 'Saved.' });
      } else {
        const e = await r.json().catch(() => ({}));
        setMsg({ kind: 'err', text: e.message || 'Save failed.' });
      }
    } catch {
      setMsg({ kind: 'err', text: 'Network error.' });
    } finally {
      setSaving(false);
    }
  };

  if (loading) return <div className="text-gray-400 text-sm">Loading automation settings…</div>;

  return (
    <div className="space-y-5">
      <div>
        <h3 className="text-white text-lg font-semibold">⏱️ Automation</h3>
        <p className="text-gray-400 text-xs mt-1">
          Server-side PAPER auto-start &amp; auto strike selection. All times are{' '}
          <span className="text-gray-200 font-medium">IST</span>.
        </p>
      </div>

      {/* Auto start engine */}
      <div className="bg-[#111827] border border-gray-700 rounded-lg p-4 space-y-3">
        <label className="flex items-center gap-3 cursor-pointer">
          <input
            type="checkbox"
            checked={s.autoStartPaperEngineEnabled}
            onChange={(e) => setS({ ...s, autoStartPaperEngineEnabled: e.target.checked })}
            className="h-4 w-4 accent-blue-600"
          />
          <span className="text-gray-200 text-sm">Auto start PAPER engine</span>
        </label>
        <div className="flex items-center gap-3">
          <label className="text-gray-400 text-sm w-44">Auto start time (IST)</label>
          <input
            type="time"
            value={s.autoStartPaperEngineTimeIst}
            onChange={(e) => setS({ ...s, autoStartPaperEngineTimeIst: e.target.value })}
            className="bg-gray-800 border border-gray-600 rounded px-2 py-1 text-sm text-white"
          />
          <span className="text-gray-500 text-xs">IST</span>
        </div>
      </div>

      {/* Auto strike */}
      <div className="bg-[#111827] border border-gray-700 rounded-lg p-4 space-y-3">
        <label className="flex items-center gap-3 cursor-pointer">
          <input
            type="checkbox"
            checked={s.autoStrikeSelectionEnabled}
            onChange={(e) => setS({ ...s, autoStrikeSelectionEnabled: e.target.checked })}
            className="h-4 w-4 accent-blue-600"
          />
          <span className="text-gray-200 text-sm">Auto select strikes from live quote</span>
        </label>
        <div className="flex items-center gap-3">
          <label className="text-gray-400 text-sm w-44">Auto strike time (IST)</label>
          <input
            type="time"
            value={s.autoStrikeSelectionTimeIst}
            onChange={(e) => setS({ ...s, autoStrikeSelectionTimeIst: e.target.value })}
            className="bg-gray-800 border border-gray-600 rounded px-2 py-1 text-sm text-white"
          />
          <span className="text-gray-500 text-xs">IST</span>
        </div>
        <p className="text-amber-400/80 text-xs">
          Manual selection will override the latest auto selection for today.
        </p>
      </div>

      {/* Manual strike selection — preview (live quote or manual ref) + save as MANUAL */}
      <div className="bg-[#111827] border border-gray-700 rounded-lg p-4 space-y-3">
        <div className="text-gray-200 text-sm font-medium">Manual strike selection</div>
        <p className="text-gray-500 text-xs">
          Preview today&apos;s strikes and save them as a <span className="text-amber-400">MANUAL</span> selection.
          MANUAL overrides the auto pick for today. Leave the reference price empty to use a live quote
          (market hours only), or enter a reference price to preview any time.
        </p>
        <div className="flex flex-wrap items-center gap-3">
          <label className="text-gray-400 text-sm">Reference price (optional)</label>
          <input
            type="number"
            value={manualRefPrice}
            onChange={(e) => setManualRefPrice(e.target.value)}
            placeholder="live quote"
            className="bg-gray-800 border border-gray-600 rounded px-2 py-1 text-sm text-white w-32"
          />
          <button
            onClick={runPreview}
            disabled={previewing}
            className="bg-gray-700 hover:bg-gray-600 disabled:opacity-50 text-white text-sm px-3 py-1.5 rounded-md"
          >
            {previewing ? 'Previewing…' : 'Preview strikes'}
          </button>
        </div>

        {preview && (
          <div className="mt-2 space-y-2">
            <div className="text-xs text-gray-400">
              Ref: <span className="text-gray-200">{preview.referencePrice ?? '—'}</span> ({preview.referenceMode})
              {' · '}Expiry: <span className="text-gray-200">{preview.expiry ?? '—'}</span>
              {' · '}Validation:{' '}
              <span className={preview.validationStatus === 'PASS' ? 'text-green-400' : 'text-red-400'}>
                {preview.validationStatus}
              </span>
            </div>
            <table className="w-full text-xs text-gray-300">
              <thead className="text-gray-500">
                <tr><th className="text-left">Slot</th><th className="text-left">Strike</th><th className="text-left">Valid</th></tr>
              </thead>
              <tbody>
                {preview.resolvedStrikes.map((r) => (
                  <tr key={r.label} className="border-t border-gray-800">
                    <td className="py-1">{r.label}</td>
                    <td>{r.strike}</td>
                    <td className={r.validationStatus === 'PASS' ? 'text-green-400' : 'text-red-400'}>{r.validationStatus}</td>
                  </tr>
                ))}
              </tbody>
            </table>
            <button
              onClick={saveManual}
              disabled={savingManual || preview.validationStatus !== 'PASS'}
              className="bg-amber-600 hover:bg-amber-500 disabled:opacity-50 text-white text-sm px-3 py-1.5 rounded-md"
            >
              {savingManual ? 'Saving…' : 'Save as MANUAL selection'}
            </button>
          </div>
        )}
        {manualMsg && (
          <div className={manualMsg.kind === 'ok' ? 'text-green-400 text-xs' : 'text-red-400 text-xs'}>
            {manualMsg.text}
          </div>
        )}
      </div>

      {/* Status (placeholders until scheduler/master land) */}
      <div className="bg-[#0b1220] border border-gray-800 rounded-lg p-4 text-xs text-gray-400 space-y-1">
        <div className="text-gray-300 font-medium mb-1">Status</div>
        <div>Current strike source: <span className="text-gray-200">{statusSource}</span></div>
        <div>Next scheduled auto-start: <span className="text-gray-500">{schedulerWired ? '—' : 'scheduler not active yet (Phase C)'}</span></div>
        <div>Last auto-start result: <span className="text-gray-500">—</span></div>
        <div>Last warmup status: <span className="text-gray-500">—</span></div>
        <div>Last auto-strike result: <span className="text-gray-500">—</span></div>
      </div>

      {!timesValid && (
        <div className="text-red-400 text-xs">Times must be HH:mm (24h IST).</div>
      )}
      {msg && (
        <div className={msg.kind === 'ok' ? 'text-green-400 text-xs' : 'text-red-400 text-xs'}>
          {msg.text}
        </div>
      )}

      <button
        onClick={save}
        disabled={saving || !timesValid}
        className="bg-blue-600 hover:bg-blue-500 disabled:opacity-50 text-white text-sm px-4 py-2 rounded-md"
      >
        {saving ? 'Saving…' : 'Save Automation Settings'}
      </button>
    </div>
  );
};

export default AutomationSettings;
