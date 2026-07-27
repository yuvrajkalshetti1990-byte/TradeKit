'use client';

/**
 * AiSettingsPanel — Settings ▸ AI tab (design §8.1-B, execution plan PR-11).
 *
 * Dirty-guard pattern matches hooks/useMtmProtection.ts exactly (the
 * reference cited by the plan): a periodic settings re-poll hydrates the
 * form ONLY while dirtyRef is false — an in-flight edit is never clobbered
 * by a poll tick. Save clears dirty on success and keeps it true on failure
 * (so the user's edit + retry is never silently lost); Reset re-applies the
 * server-side DEFAULTS (no separate reset endpoint exists — PUTting the
 * known defaults is the same round-trip the SAVE button already uses).
 *
 * The kill switch (masterEnabled) is deliberately the FIRST, largest control
 * — design calls it out as needing to be "prominent".
 */

import { useEffect, useRef, useState } from 'react';
import { usePolling } from '@/hooks/usePolling';
import { getJson, putJson } from '@/services/http';
import AiApiKeysSection from './AiApiKeysSection';

interface AiSettings {
  masterEnabled: boolean;
  phase1Enabled: boolean;
  phase2Enabled: boolean;
  storeHistoryEnabled: boolean;
  retentionDays: number;
  compareVsActualEnabled: boolean;
  compareVsExecutedEnabled: boolean;
  atmWindowMode: 'STATIC' | 'ADAPTIVE_EM';
  windowK: number;
  windowMin: number;
  windowMax: number;
  phase2BaselineTime: '09:18' | '09:21';
  phase2EventRerunsEnabled: boolean;
  phase2MaxRerunsPerDay: number;
  timelineRescoresEnabled: boolean;
  modelTier: 'ECONOMY' | 'BALANCED';
  llmProvider: 'ANTHROPIC' | 'OPENAI' | 'GEMINI' | 'OLLAMA';
  llmModelPhase1: string | null;
  llmModelPhase2: string | null;
  indices: string[];
  confidenceDisplayFloor: number;
}

const DEFAULTS: AiSettings = {
  masterEnabled: false,
  phase1Enabled: true,
  phase2Enabled: true,
  storeHistoryEnabled: true,
  retentionDays: 180,
  compareVsActualEnabled: true,
  compareVsExecutedEnabled: true,
  atmWindowMode: 'STATIC',
  windowK: 1.5,
  windowMin: 8,
  windowMax: 25,
  phase2BaselineTime: '09:18',
  phase2EventRerunsEnabled: true,
  phase2MaxRerunsPerDay: 3,
  timelineRescoresEnabled: true,
  modelTier: 'BALANCED',
  llmProvider: 'ANTHROPIC',
  llmModelPhase1: null,
  llmModelPhase2: null,
  indices: ['NIFTY'],
  confidenceDisplayFloor: 0,
};

const POLL_MS = 10000;
const ALL_INDICES = ['NIFTY', 'BANKNIFTY', 'SENSEX'];
const LLM_PROVIDERS = ['ANTHROPIC', 'OPENAI', 'GEMINI', 'OLLAMA'] as const;

interface AiSettingsResponse {
  status: string;
  data: AiSettings;
}

export default function AiSettingsPanel() {
  const [s, setS] = useState<AiSettings>(DEFAULTS);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [resetting, setResetting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);
  const dirtyRef = useRef(false);

  const refresh = async (isCancelled: () => boolean) => {
    const res = await getJson<AiSettingsResponse>('/api/v1/ai-intel/settings');
    if (isCancelled()) return;
    if (res?.data && !dirtyRef.current) {
      setS({ ...DEFAULTS, ...res.data });
    }
    setLoading(false);
  };

  usePolling(refresh, POLL_MS);

  const markDirty = <K extends keyof AiSettings>(key: K, value: AiSettings[K]) => {
    dirtyRef.current = true;
    setSaved(false);
    setS((cur) => ({ ...cur, [key]: value }));
  };

  const persist = async (payload: AiSettings) => {
    setError(null);
    try {
      const res = await putJson('/api/v1/ai-intel/settings', payload);
      const body = await res.json().catch(() => ({}));
      if (!res.ok) {
        setError(body?.message ?? `Save failed (${res.status})`);
        return false; // dirty stays true — the user's edit is not lost
      }
      setS({ ...DEFAULTS, ...body.data });
      dirtyRef.current = false;
      setSaved(true);
      return true;
    } catch {
      setError('Network error — backend unreachable');
      return false;
    }
  };

  const handleSave = async () => {
    setSaving(true);
    await persist(s);
    setSaving(false);
  };

  const handleReset = async () => {
    setResetting(true);
    const ok = await persist(DEFAULTS);
    if (ok) setError(null);
    setResetting(false);
  };

  const toggleIndex = (idx: string) => {
    const next = s.indices.includes(idx)
      ? s.indices.filter((i) => i !== idx)
      : [...s.indices, idx];
    if (next.length === 0) return; // at least one index required
    markDirty('indices', next);
  };

  useEffect(() => {
    return () => {
      dirtyRef.current = false; // don't leak dirty state across mount/unmount
    };
  }, []);

  if (loading) return <div className="text-gray-400 text-sm">Loading AI settings…</div>;

  return (
    <div className="space-y-5">
      <div>
        <h3 className="text-white text-lg font-semibold">🤖 AI Market Intelligence</h3>
        <p className="text-gray-400 text-xs mt-1">
          Advisory-only. The engine never places orders or changes execution mode — the only
          action pathway is a human clicking &quot;Use AI strikes&quot; in the AI tab, which
          posts through the existing manual strike-selection endpoint.
        </p>
      </div>

      {/* Kill switch — prominent, first, largest (design: "kill switch prominent"). */}
      <div
        className="border rounded-lg p-4 flex items-center justify-between"
        style={{
          background: s.masterEnabled ? 'color-mix(in oklch, var(--bull) 10%, var(--bg-2))' : 'var(--bg-2)',
          borderColor: s.masterEnabled ? 'color-mix(in oklch, var(--bull) 40%, var(--line))' : 'var(--line)',
        }}
      >
        <div>
          <div className="text-white text-base font-semibold">Engine Master Switch</div>
          <p className="text-gray-400 text-xs mt-0.5">
            OFF stops all scheduled AI jobs within one scheduler tick (~20s). Existing predictions
            remain visible. Defaults OFF on a fresh deploy.
          </p>
        </div>
        <button
          onClick={() => markDirty('masterEnabled', !s.masterEnabled)}
          className={`text-sm px-4 py-2 rounded-md font-bold transition-colors ${
            s.masterEnabled ? 'bg-green-700 text-green-100' : 'bg-gray-600 text-gray-300'
          }`}
        >
          {s.masterEnabled ? '● ENGINE ON' : '○ ENGINE OFF'}
        </button>
      </div>

      {/* Phase toggles */}
      <div className="bg-[#111827] border border-gray-700 rounded-lg p-4 space-y-3">
        <div className="text-gray-200 text-sm font-medium">Phases</div>
        <label className="flex items-center gap-3 cursor-pointer">
          <input type="checkbox" checked={s.phase1Enabled}
            onChange={(e) => markDirty('phase1Enabled', e.target.checked)}
            className="h-4 w-4 accent-blue-600" />
          <span className="text-gray-200 text-sm">Phase 1 — Pre-Open Intelligence (09:08:15)</span>
        </label>
        <label className="flex items-center gap-3 cursor-pointer">
          <input type="checkbox" checked={s.phase2Enabled}
            onChange={(e) => markDirty('phase2Enabled', e.target.checked)}
            className="h-4 w-4 accent-blue-600" />
          <span className="text-gray-200 text-sm">Phase 2 — Early-Session Intelligence</span>
        </label>
        <div className="flex items-center gap-3">
          <label className="text-gray-400 text-sm w-44">Phase 2 baseline time</label>
          <div className="seg-dark">
            {(['09:18', '09:21'] as const).map((t) => (
              <button key={t} onClick={() => markDirty('phase2BaselineTime', t)}
                className={s.phase2BaselineTime === t ? 'on' : ''}>
                {t}
              </button>
            ))}
          </div>
        </div>
        <label className="flex items-center gap-3 cursor-pointer">
          <input type="checkbox" checked={s.phase2EventRerunsEnabled}
            onChange={(e) => markDirty('phase2EventRerunsEnabled', e.target.checked)}
            className="h-4 w-4 accent-blue-600" />
          <span className="text-gray-200 text-sm">Event-triggered re-runs (debounced)</span>
        </label>
        <div className="flex items-center gap-3">
          <label className="text-gray-400 text-sm w-44">Max re-runs / day</label>
          <input type="number" min={1} max={3} value={s.phase2MaxRerunsPerDay}
            onChange={(e) => markDirty('phase2MaxRerunsPerDay', Math.min(3, Math.max(1, Number(e.target.value))))}
            className="bg-gray-800 border border-gray-600 rounded px-2 py-1 text-sm text-white w-20" />
          <span className="text-gray-500 text-xs">hard cap: 3</span>
        </div>
        <label className="flex items-center gap-3 cursor-pointer">
          <input type="checkbox" checked={s.timelineRescoresEnabled}
            onChange={(e) => markDirty('timelineRescoresEnabled', e.target.checked)}
            className="h-4 w-4 accent-blue-600" />
          <span className="text-gray-200 text-sm">15-min timeline re-scores (no LLM cost)</span>
        </label>
      </div>

      {/* ATM window */}
      <div className="bg-[#111827] border border-gray-700 rounded-lg p-4 space-y-3">
        <div className="text-gray-200 text-sm font-medium">ATM Window</div>
        <div className="flex items-center gap-3">
          <label className="text-gray-400 text-sm w-44">Mode</label>
          <div className="seg-dark">
            {(['STATIC', 'ADAPTIVE_EM'] as const).map((m) => (
              <button key={m} onClick={() => markDirty('atmWindowMode', m)}
                className={s.atmWindowMode === m ? 'on' : ''}>
                {m === 'ADAPTIVE_EM' ? 'ADAPTIVE (EXPERIMENTAL)' : m}
              </button>
            ))}
          </div>
        </div>
        {s.atmWindowMode === 'ADAPTIVE_EM' && (
          <div className="flex flex-wrap items-center gap-4">
            <div className="flex items-center gap-2">
              <label className="text-gray-400 text-sm">k</label>
              <input type="number" step={0.1} min={0.1} max={10} value={s.windowK}
                onChange={(e) => markDirty('windowK', Number(e.target.value))}
                className="bg-gray-800 border border-gray-600 rounded px-2 py-1 text-sm text-white w-20" />
            </div>
            <div className="flex items-center gap-2">
              <label className="text-gray-400 text-sm">min</label>
              <input type="number" min={1} max={100} value={s.windowMin}
                onChange={(e) => markDirty('windowMin', Number(e.target.value))}
                className="bg-gray-800 border border-gray-600 rounded px-2 py-1 text-sm text-white w-20" />
            </div>
            <div className="flex items-center gap-2">
              <label className="text-gray-400 text-sm">max</label>
              <input type="number" min={1} max={100} value={s.windowMax}
                onChange={(e) => markDirty('windowMax', Number(e.target.value))}
                className="bg-gray-800 border border-gray-600 rounded px-2 py-1 text-sm text-white w-20" />
            </div>
            {s.windowMin > s.windowMax && (
              <span className="text-red-400 text-xs">min must be ≤ max</span>
            )}
          </div>
        )}
      </div>

      {/* Model + indices */}
      <div className="bg-[#111827] border border-gray-700 rounded-lg p-4 space-y-3">
        <div className="text-gray-200 text-sm font-medium">Model &amp; Indices</div>
        <div className="flex items-center gap-3 flex-wrap">
          <label className="text-gray-400 text-sm w-44">LLM provider</label>
          <div className="seg-dark">
            {LLM_PROVIDERS.map((prov) => (
              <button key={prov} onClick={() => markDirty('llmProvider', prov)}
                className={s.llmProvider === prov ? 'on' : ''}>
                {prov}
              </button>
            ))}
          </div>
        </div>
        <p className="text-[11px] text-gray-500 -mt-1">
          Set the matching API key in the backend <code>.env</code>
          (<code>ANTHROPIC_API_KEY</code> / <code>OPENAI_API_KEY</code> /
          <code>GEMINI_API_KEY</code>); Ollama is self-hosted and needs only
          <code>OLLAMA_BASE_URL</code>. If the selected provider has no
          credential, the engine publishes rules-only recommendations instead
          of failing.
        </p>
        <div className="flex items-center gap-3">
          <label className="text-gray-400 text-sm w-44">Phase 1 model</label>
          <input type="text" value={s.llmModelPhase1 ?? ''}
            placeholder="provider default"
            onChange={(e) => markDirty('llmModelPhase1', e.target.value || null)}
            className="bg-[#0f172a] border border-gray-700 rounded px-2 py-1 text-sm text-gray-200 w-64" />
        </div>
        <div className="flex items-center gap-3">
          <label className="text-gray-400 text-sm w-44">Phase 2 model</label>
          <input type="text" value={s.llmModelPhase2 ?? ''}
            placeholder="provider default"
            onChange={(e) => markDirty('llmModelPhase2', e.target.value || null)}
            className="bg-[#0f172a] border border-gray-700 rounded px-2 py-1 text-sm text-gray-200 w-64" />
        </div>
        <div className="flex items-center gap-3">
          <label className="text-gray-400 text-sm w-44">Model tier</label>
          <div className="seg-dark">
            {(['ECONOMY', 'BALANCED'] as const).map((tier) => (
              <button key={tier} onClick={() => markDirty('modelTier', tier)}
                className={s.modelTier === tier ? 'on' : ''}>
                {tier}
              </button>
            ))}
          </div>
        </div>
        <div className="flex items-center gap-3 flex-wrap">
          <label className="text-gray-400 text-sm w-44">Indices</label>
          {ALL_INDICES.map((idx) => (
            <label key={idx} className="flex items-center gap-1.5 cursor-pointer">
              <input type="checkbox" checked={s.indices.includes(idx)}
                onChange={() => toggleIndex(idx)}
                disabled={idx !== 'NIFTY'}
                className="h-4 w-4 accent-blue-600" />
              <span className={`text-sm ${idx !== 'NIFTY' ? 'text-gray-600' : 'text-gray-200'}`}>
                {idx}{idx !== 'NIFTY' && ' (M5)'}
              </span>
            </label>
          ))}
        </div>
        <div className="flex items-center gap-3">
          <label className="text-gray-400 text-sm w-44">Confidence display floor</label>
          <input type="number" step={0.05} min={0} max={1} value={s.confidenceDisplayFloor}
            onChange={(e) => markDirty('confidenceDisplayFloor', Number(e.target.value))}
            className="bg-gray-800 border border-gray-600 rounded px-2 py-1 text-sm text-white w-24" />
          <span className="text-gray-500 text-xs">hide recommendations below this confidence</span>
        </div>
      </div>

      {/* API Keys — sits directly under the provider selector so the choice and
          its credential are managed together. Owns its own fetch/save cycle:
          secrets must never pass through this panel's settings payload. */}
      <AiApiKeysSection />

      {/* History + comparisons */}
      <div className="bg-[#111827] border border-gray-700 rounded-lg p-4 space-y-3">
        <div className="text-gray-200 text-sm font-medium">History &amp; Evaluation</div>
        <label className="flex items-center gap-3 cursor-pointer">
          <input type="checkbox" checked={s.storeHistoryEnabled}
            onChange={(e) => markDirty('storeHistoryEnabled', e.target.checked)}
            className="h-4 w-4 accent-blue-600" />
          <span className="text-gray-200 text-sm">Store prediction history</span>
        </label>
        <div className="flex items-center gap-3">
          <label className="text-gray-400 text-sm w-44">Retention (days)</label>
          <input type="number" min={1} max={3650} value={s.retentionDays}
            onChange={(e) => markDirty('retentionDays', Number(e.target.value))}
            className="bg-gray-800 border border-gray-600 rounded px-2 py-1 text-sm text-white w-24" />
        </div>
        <label className="flex items-center gap-3 cursor-pointer">
          <input type="checkbox" checked={s.compareVsActualEnabled}
            onChange={(e) => markDirty('compareVsActualEnabled', e.target.checked)}
            className="h-4 w-4 accent-blue-600" />
          <span className="text-gray-200 text-sm">Compare AI vs Actual market outcome</span>
        </label>
        <label className="flex items-center gap-3 cursor-pointer">
          <input type="checkbox" checked={s.compareVsExecutedEnabled}
            onChange={(e) => markDirty('compareVsExecutedEnabled', e.target.checked)}
            className="h-4 w-4 accent-blue-600" />
          <span className="text-gray-200 text-sm">Compare AI vs Executed trades</span>
        </label>
      </div>

      {error && <div className="text-red-400 text-xs">{error}</div>}
      {saved && !error && <div className="text-green-400 text-xs">Saved.</div>}

      <div className="flex items-center gap-3">
        <button onClick={handleSave} disabled={saving || (s.windowMin > s.windowMax)}
          className="btn-save disabled:opacity-50">
          {saving ? 'Saving…' : 'SAVE'}
        </button>
        <button onClick={handleReset} disabled={resetting} className="btn-reset disabled:opacity-50"
          title="Restores every AI setting to its shipped default, including the master switch (OFF).">
          {resetting ? 'Resetting…' : 'RESET TO DEFAULTS'}
        </button>
      </div>
    </div>
  );
}
