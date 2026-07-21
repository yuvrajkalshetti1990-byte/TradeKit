'use client';

import React, { useEffect, useState } from 'react';
import { autoStrikesPreviewRaw, getBrokerExpiriesRaw } from '@/services/strategy';
import type { StrikeRow } from './StrikeSelectionSection';
import type { ExpiryDateValue } from './SetupIndexTimeSection';

/**
 * Phase F decomposition (StrategySettingsModal §2b AUTO STRIKE PREVIEW — S3,
 * preview only). Unlike the other extracted sections, this component owns its
 * OWN local state (strikeSelectionMode, expiryMode, preview results, etc.)
 * instead of receiving it from the parent.
 *
 * This is deliberately safe to do (unlike the rest of the modal, where the
 * parent stays the single state owner): none of this state ever appears in
 * handleSave's payload — it is a self-contained preview widget whose ONLY
 * effect on saved config is via `setStrikes` / `setExpiryDate`, both passed
 * down verbatim as the parent's own setState functions. Moving it here cuts
 * the prop surface from ~24 values to 4 and matches "responsibility-owned
 * subcomponent" without touching save/config ownership.
 */

// Mirrors the S1/S2 backend resolver. PREVIEW ONLY — never applied to config/engine.
type StrikeSelectionMode = 'MANUAL' | 'AUTO_PREVIEW';
type ExpiryMode = 'CURRENT_WEEKLY' | 'NEXT_WEEKLY' | 'MONTHLY' | 'CUSTOM';
type ReferenceMode = 'MANUAL' | 'LIVE_QUOTE';

interface ExpiriesData {
  index: string;
  source: string;
  masterStatus: string;
  rowCount: number | null;
  defaultExpiryMode: string;
  availableExpiries: string[];
  currentWeekly: string | null;
  nextWeekly: string | null;
  monthly: string | null;
  warnings: string[];
}

interface ResolvedStrikeRow {
  label: string;
  role: string;
  strike: number;
  ceSymbol: string | null;
  peSymbol: string | null;
  ceFound: boolean;
  peFound: boolean;
  lotSize: number | null;
  tickSize: number | null;
  expiryInMaster: string | null;
  validationStatus: 'PASS' | 'FAIL';
}

// MC3 — read-only session/holiday eligibility attached to preview responses.
interface SessionEligibility {
  index: string;
  exchange: string;
  sessionState: string;
  isHoliday: boolean | null;
  holidaySourceStatus: string;
  autoStrikeReferenceAllowed: boolean;
  strategyEntryAllowed: boolean;
  openAnchorAllowed: boolean;
  referenceMode: string;
  referenceAllowed: boolean;
  reason: string;
  warnings: string[];
}

interface AutoStrikePreviewData {
  index: string;
  mode: string;
  expiryMode: string;
  expiry: string;
  reference: {
    mode: string;
    price: number;
    referenceTime: string;
    source: string;
    ageSeconds?: number | null;
  };
  atmRule: { atmStep: number; rounding: string; atmStrike: number };
  ladderRule: string;
  resolvedStrikes: ResolvedStrikeRow[];
  validation: {
    totalSymbols: number;
    foundSymbols: number;
    missingSymbols: string[];
    status: 'PASS' | 'FAIL';
  };
  masterStatus: string;
  sessionEligibility?: SessionEligibility;
  warnings: string[];
}

// Success/error envelopes returned by both endpoints.
type ExpiriesResponse =
  | { status: 'success'; data: ExpiriesData }
  | { status: 'error'; errorCode: string; message: string };

type AutoStrikePreviewResponse =
  | { status: 'success'; data: AutoStrikePreviewData }
  | { status: 'error'; errorCode: string; message: string; sessionEligibility?: SessionEligibility };

interface Props {
  indexSelection: string;
  isOpen: boolean;
  setStrikes: React.Dispatch<React.SetStateAction<StrikeRow[]>>;
  setExpiryDate: React.Dispatch<React.SetStateAction<ExpiryDateValue>>;
}

export default function AutoStrikePreviewSection({
  indexSelection,
  isOpen,
  setStrikes,
  setExpiryDate,
}: Props) {
  const [strikeSelectionMode, setStrikeSelectionMode] = useState<StrikeSelectionMode>('MANUAL');
  const [expiryMode, setExpiryMode] = useState<ExpiryMode>('CURRENT_WEEKLY');
  const [customExpiry, setCustomExpiry] = useState('');
  const [referenceMode, setReferenceMode] = useState<ReferenceMode>('MANUAL');
  const [manualReferencePrice, setManualReferencePrice] = useState('23340');
  const [expiriesData, setExpiriesData] = useState<ExpiriesData | null>(null);
  const [expiriesError, setExpiriesError] = useState<string | null>(null);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewData, setPreviewData] = useState<AutoStrikePreviewData | null>(null);
  const [previewError, setPreviewError] = useState<{ code: string; message: string } | null>(null);
  const [sessionElig, setSessionElig] = useState<SessionEligibility | null>(null);
  const [appliedMsg, setAppliedMsg] = useState<string | null>(null);

  // Honest labeling when a weekly and the monthly resolve to the same contract
  // (the last weekly of the month IS the monthly contract on NSE). Without this,
  // the dropdown shows two options with the same date as if they were different
  // instruments. Read-only, display-only — does not change resolution.
  const expiryOptionLabel = (
    name: string,
    dateStr: string | null | undefined,
    alsoMonthly: boolean
  ): string => {
    if (!dateStr) return name;
    return `${alsoMonthly ? `${name} / Monthly` : name} — ${dateStr}`;
  };

  // Which weekly option (if any) the Monthly contract has merged into for the
  // currently loaded expiries. null when Monthly is its own distinct date (or
  // dates aren't loaded yet) — in that case Monthly renders as its own option
  // below. currentWeekly/nextWeekly are always distinct dates from each other,
  // so at most one of them can equal monthly.
  const monthlyMergedInto: 'CURRENT_WEEKLY' | 'NEXT_WEEKLY' | null = (() => {
    const monthly = expiriesData?.monthly;
    if (!monthly) return null;
    if (expiriesData?.currentWeekly && expiriesData.currentWeekly === monthly) return 'CURRENT_WEEKLY';
    if (expiriesData?.nextWeekly && expiriesData.nextWeekly === monthly) return 'NEXT_WEEKLY';
    return null;
  })();

  // Defensive: if the user had explicitly picked "Monthly" and a subsequent
  // index/expiry refresh causes Monthly to merge into a weekly (hiding the
  // MONTHLY option), keep the visible selection in sync with the hidden state.
  // The merged weekly mode resolves to the exact same expiry date server-side,
  // so this never changes what gets previewed/applied.
  useEffect(() => {
    if (monthlyMergedInto && expiryMode === 'MONTHLY') {
      setExpiryMode(monthlyMergedInto);
    }
  }, [monthlyMergedInto, expiryMode]);

  /* ===== Auto Strike Preview (S3): load expiry list on open / index change ===== */
  // Read-only. Failure here NEVER blocks the modal or the existing Save flow.
  useEffect(() => {
    if (!isOpen) return;
    let cancelled = false;
    // Reset any prior preview when index changes — stale strikes would mislead.
    setPreviewData(null);
    setPreviewError(null);
    setSessionElig(null);
    setAppliedMsg(null);
    (async () => {
      setExpiriesError(null);
      try {
        const res = await getBrokerExpiriesRaw(indexSelection);
        const json: ExpiriesResponse = await res.json();
        if (cancelled) return;
        if (json.status === 'success') {
          setExpiriesData(json.data);
        } else {
          setExpiriesData(null);
          setExpiriesError(json.message || 'Expiry list unavailable.');
        }
      } catch {
        if (cancelled) return;
        setExpiriesData(null);
        setExpiriesError('Expiry list unavailable. Manual strike entry still works.');
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [isOpen, indexSelection]);

  /* ===== Auto Strike Preview (S3): run preview on button click only ===== */
  // PREVIEW ONLY. Does not touch form.strikes, saved config, engine, or WS.
  const runAutoStrikePreview = async () => {
    setPreviewLoading(true);
    setPreviewError(null);
    setPreviewData(null);
    setSessionElig(null);
    setAppliedMsg(null); // stale "applied" confirmation must not linger across previews
    try {
      const params = new URLSearchParams({
        index: indexSelection,
        expiryMode,
        referenceMode,
        atmStep: '50',
        ladderMode: 'NIFTY_50_ATM_100_LADDER',
      });
      if (expiryMode === 'CUSTOM' && customExpiry) {
        params.set('customExpiry', customExpiry);
      }
      if (referenceMode === 'MANUAL' && manualReferencePrice.trim() !== '') {
        params.set('manualReferencePrice', manualReferencePrice.trim());
      }
      const res = await autoStrikesPreviewRaw(params.toString());
      const json: AutoStrikePreviewResponse = await res.json();
      if (json.status === 'success') {
        setPreviewData(json.data);
        setSessionElig(json.data.sessionEligibility ?? null);
      } else {
        setPreviewError({ code: json.errorCode, message: json.message });
        setSessionElig(json.sessionEligibility ?? null);
      }
    } catch (err) {
      setPreviewError({
        code: 'NETWORK_ERROR',
        message: 'Preview request failed. Check backend connectivity.',
      });
    } finally {
      setPreviewLoading(false);
    }
  };

  /* ===== S4A: is the current preview safe to apply into the form? ===== */
  // Apply only on a clean PASS with exactly S1..S5 numeric strikes + an expiry.
  // FORM-ONLY: this gate never triggers a save, engine call, or hot reload.
  const canApplyPreview = (() => {
    if (!previewData) return false;
    if (previewData.validation.status !== 'PASS') return false;
    if (!previewData.expiry) return false;
    const rows = previewData.resolvedStrikes;
    if (!rows || rows.length !== 5) return false;
    const labelsOk = ['S1', 'S2', 'S3', 'S4', 'S5'].every((l, i) => rows[i]?.label === l);
    if (!labelsOk) return false;
    return rows.every((r) => Number.isFinite(r.strike));
  })();

  /* ===== S4A: apply preview result into the Settings FORM ONLY ===== */
  // Mutates only local form state (strike prices + expiry fields). Does NOT
  // save config, call PUT /strategy/config, restart, or hot-reload the engine.
  // The user must still click the existing Save button to persist.
  const applyAutoStrikesToForm = () => {
    if (!previewData || !canApplyPreview) return;

    // Strike prices: S1..S5 → strikes[0..4]. Preserve enabled/chart/index/atm.
    const newPrices = previewData.resolvedStrikes.map((r) => String(r.strike));
    setStrikes((prev) =>
      prev.map((s, idx) => (idx < newPrices.length ? { ...s, price: newPrices[idx] } : s))
    );

    // Expiry: ISO "2026-06-09" → { dd:"09", mm:"06", yy:"26" }. Leave start/end dates alone.
    const parts = previewData.expiry.split('-'); // [YYYY, MM, DD]
    if (parts.length === 3) {
      const [yyyy, mm, dd] = parts;
      setExpiryDate({
        dd: dd.padStart(2, '0'),
        mm: mm.padStart(2, '0'),
        yy: yyyy.slice(-2),
      });
    }

    setAppliedMsg('Auto strikes applied to form. Review and click Save to update strategy settings.');
  };

  return (
    <div>
      <div className="text-xs text-[#787b86] font-semibold uppercase mb-2">
        ========== AUTO STRIKE PREVIEW ==========
      </div>

      {/* Disclaimer */}
      <div className="mb-3 text-[11px] text-amber-300/90 bg-amber-500/10 border border-amber-500/30 rounded px-3 py-2">
        Preview only. These strikes are <strong>not</strong> applied to the running
        engine or saved settings.
      </div>

      {expiriesError && (
        <div className="mb-3 text-[11px] text-yellow-300 bg-yellow-500/10 border border-yellow-500/30 rounded px-3 py-2">
          Expiry list unavailable. Manual strike entry still works.
        </div>
      )}

      {/* EXP-ROLL follow-up: surface backend expiry warnings (e.g.
          STALE_MASTER_SUSPECTED) so a stale symbol master can never
          silently misreport the current weekly. */}
      {expiriesData && expiriesData.warnings && expiriesData.warnings.length > 0 && (
        <div className="mb-3 text-[11px] text-red-300 bg-red-500/10 border border-red-500/30 rounded px-3 py-2">
          {expiriesData.warnings.join(' · ')}
        </div>
      )}

      <div className="space-y-3">
        {/* Strike Selection Mode */}
        <div className="flex items-center gap-3">
          <label className="text-[#d1d4dc] min-w-[150px]">Strike Selection Mode</label>
          <select
            value={strikeSelectionMode}
            onChange={(e) => setStrikeSelectionMode(e.target.value as StrikeSelectionMode)}
            className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] min-w-[200px]"
          >
            <option value="MANUAL">Manual</option>
            <option value="AUTO_PREVIEW">Auto Moneyness Preview</option>
          </select>
        </div>

        {strikeSelectionMode === 'AUTO_PREVIEW' && (
          <>
            {/* Expiry Mode */}
            <div className="flex items-center gap-3">
              <label className="text-[#d1d4dc] min-w-[150px]">Expiry Mode</label>
              <select
                value={expiryMode}
                onChange={(e) => setExpiryMode(e.target.value as ExpiryMode)}
                className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] min-w-[200px]"
              >
                <option value="CURRENT_WEEKLY">
                  {expiryOptionLabel(
                    'Current Weekly',
                    expiriesData?.currentWeekly,
                    !!expiriesData?.currentWeekly && expiriesData.currentWeekly === expiriesData?.monthly
                  )}
                </option>
                <option value="NEXT_WEEKLY">
                  {expiryOptionLabel(
                    'Next Weekly',
                    expiriesData?.nextWeekly,
                    !!expiriesData?.nextWeekly && expiriesData.nextWeekly === expiriesData?.monthly
                  )}
                </option>
                {/* Omitted when Monthly coincides with Current/Next Weekly — that
                    case is already represented by the merged weekly option above
                    (expiryOptionLabel appends "/ Monthly"), so showing a second,
                    separate "Monthly — <same date>" option would duplicate the
                    same contract in the list. */}
                {monthlyMergedInto === null && (
                  <option value="MONTHLY">
                    Monthly{expiriesData?.monthly ? ` — ${expiriesData.monthly}` : ''}
                  </option>
                )}
                <option value="CUSTOM">Custom</option>
              </select>
            </div>

            {/* Custom Expiry — only when CUSTOM */}
            {expiryMode === 'CUSTOM' && (
              <div className="flex items-center gap-3">
                <label className="text-[#d1d4dc] min-w-[150px]">Custom Expiry</label>
                {expiriesData?.availableExpiries?.length ? (
                  <select
                    value={customExpiry}
                    onChange={(e) => setCustomExpiry(e.target.value)}
                    className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] min-w-[200px]"
                  >
                    <option value="">Select expiry…</option>
                    {expiriesData.availableExpiries.map((d) => (
                      <option key={d} value={d}>{d}</option>
                    ))}
                  </select>
                ) : (
                  <input
                    type="date"
                    value={customExpiry}
                    onChange={(e) => setCustomExpiry(e.target.value)}
                    className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc]"
                  />
                )}
              </div>
            )}

            {/* Reference Mode */}
            <div className="flex items-center gap-3">
              <label className="text-[#d1d4dc] min-w-[150px]">Reference Mode</label>
              <select
                value={referenceMode}
                onChange={(e) => setReferenceMode(e.target.value as ReferenceMode)}
                className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] min-w-[200px]"
              >
                <option value="MANUAL">Manual</option>
                <option value="LIVE_QUOTE">Live Quote</option>
              </select>
            </div>

            {/* Manual Reference Price — only when MANUAL */}
            {referenceMode === 'MANUAL' && (
              <div className="flex items-start gap-3">
                <label className="text-[#d1d4dc] min-w-[150px] pt-1">Manual Reference Price</label>
                <div>
                  <input
                    type="number"
                    value={manualReferencePrice}
                    onChange={(e) => setManualReferencePrice(e.target.value)}
                    className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-32"
                    placeholder="23340"
                  />
                  <div className="text-[10px] text-[#787b86] mt-1">
                    Example: 23340 resolves ATM 23350.
                  </div>
                </div>
              </div>
            )}

            {/* Preview button */}
            <div className="flex items-center gap-3 pt-1">
              <button
                type="button"
                onClick={runAutoStrikePreview}
                disabled={previewLoading}
                className="bg-blue-600 hover:bg-blue-500 disabled:opacity-50 disabled:cursor-not-allowed text-white text-sm font-medium rounded px-4 py-1.5"
              >
                {previewLoading ? 'Previewing…' : 'Preview Auto Strikes'}
              </button>
              <button
                type="button"
                onClick={applyAutoStrikesToForm}
                disabled={!canApplyPreview}
                title={
                  canApplyPreview
                    ? 'Copy previewed strikes + expiry into the form (does not save)'
                    : 'Run a preview with all CE/PE symbols found (PASS) to enable'
                }
                className="bg-emerald-600 hover:bg-emerald-500 disabled:bg-transparent disabled:border disabled:border-[#3a3e49] disabled:text-[#787b86] disabled:cursor-not-allowed text-white text-sm font-medium rounded px-4 py-1.5"
              >
                Apply to Settings
              </button>
            </div>

            {/* MC3 — Session/holiday eligibility status block */}
            {sessionElig && (
              <div
                className={`text-[11px] rounded px-3 py-2 border ${
                  sessionElig.referenceAllowed
                    ? 'text-emerald-300 bg-emerald-500/10 border-emerald-500/30'
                    : 'text-amber-300 bg-amber-500/10 border-amber-500/30'
                }`}
              >
                <div className="font-medium mb-1">
                  {(() => {
                    switch (sessionElig.sessionState) {
                      case 'PRE_OPEN_REFERENCE':
                        return 'Reference window open. Auto-strike reference is allowed.';
                      case 'PRE_OPEN_COLLECTION':
                        return 'Waiting for reference window. Preview is manual/test only until 09:08.';
                      case 'NORMAL_OPEN':
                        return 'Normal market session. Reference capture is allowed, but engine may already be running.';
                      case 'HOLIDAY':
                        return 'Exchange holiday. Auto-strike reference should not be used for live workflow.';
                      case 'CLOSED':
                      case 'POST_CLOSE':
                        return 'Market session is closed. Manual preview is allowed for testing only.';
                      default:
                        return `Session: ${sessionElig.sessionState}`;
                    }
                  })()}
                </div>
                <div className="flex flex-wrap gap-x-4 gap-y-0.5 text-[#9aa0aa]">
                  <span>Session: <strong className="text-[#d1d4dc]">{sessionElig.sessionState}</strong></span>
                  <span>Exchange: {sessionElig.exchange}</span>
                  <span>Ref allowed: <strong>{sessionElig.referenceAllowed ? 'YES' : 'NO'}</strong></span>
                  <span>Holiday src: {sessionElig.holidaySourceStatus}</span>
                  <span>Reason: {sessionElig.reason}</span>
                </div>
                {sessionElig.holidaySourceStatus !== 'AVAILABLE' && (
                  <div className="mt-1 text-amber-400">
                    BSE holiday calendar missing. {sessionElig.index} session eligibility is incomplete.
                  </div>
                )}
                {sessionElig.warnings.length > 0 && (
                  <div className="mt-1 text-[10px] text-amber-400/90">
                    {sessionElig.warnings.join(' · ')}
                  </div>
                )}
              </div>
            )}

            {/* Apply confirmation — form-only, NOT saved */}
            {appliedMsg && (
              <div className="text-[12px] text-emerald-300 bg-emerald-500/10 border border-emerald-500/30 rounded px-3 py-2">
                {appliedMsg}
                {sessionElig && !sessionElig.referenceAllowed && (
                  <div className="mt-1 text-amber-300">
                    Applied strikes are from manual/test preview. Review before Save.
                  </div>
                )}
              </div>
            )}

            {/* Error display */}
            {previewError && (
              <div className="text-[12px] text-red-300 bg-red-500/10 border border-red-500/30 rounded px-3 py-2">
                {previewError.code === 'REFERENCE_PRICE_UNAVAILABLE' ||
                previewError.code === 'REFERENCE_PRICE_STALE' ? (
                  <span>
                    Live quote reference unavailable or stale. Use Manual reference mode
                    or retry during market hours.
                  </span>
                ) : (
                  <span>
                    <strong>{previewError.code}</strong>: {previewError.message}
                  </span>
                )}
              </div>
            )}

            {/* Preview result */}
            {previewData && (
              <div className="border border-[#3a3e49] rounded p-3 bg-[#1a1d26] space-y-3">
                {/* Summary */}
                <div className="flex flex-wrap gap-x-6 gap-y-1 text-[12px] text-[#d1d4dc]">
                  <span>Reference: <strong>{previewData.reference.price}</strong></span>
                  <span>Mode: {previewData.reference.mode}</span>
                  <span className="text-[#787b86]">{previewData.reference.source}</span>
                  <span>Expiry: <strong>{previewData.expiry}</strong></span>
                  <span>ATM: <strong>{previewData.atmRule.atmStrike}</strong></span>
                  <span>
                    Status:{' '}
                    <strong
                      className={
                        previewData.validation.status === 'PASS'
                          ? 'text-green-400'
                          : 'text-red-400'
                      }
                    >
                      {previewData.validation.status}
                    </strong>
                  </span>
                </div>

                {/* PASS / FAIL banner */}
                {previewData.validation.status === 'PASS' ? (
                  <div className="text-[12px] text-green-400">
                    ✓ All CE/PE symbols found ({previewData.validation.foundSymbols}/
                    {previewData.validation.totalSymbols}).
                  </div>
                ) : (
                  <div className="text-[12px] text-red-300">
                    ✗ Missing symbols: {previewData.validation.missingSymbols.join(', ') || '—'}
                  </div>
                )}

                {/* Resolved strikes table */}
                <div className="overflow-x-auto">
                  <table className="w-full text-[11px] text-left border-collapse">
                    <thead>
                      <tr className="text-[#787b86] border-b border-[#3a3e49]">
                        <th className="py-1 pr-3">Label</th>
                        <th className="py-1 pr-3">Role</th>
                        <th className="py-1 pr-3">Strike</th>
                        <th className="py-1 pr-3">CE Symbol</th>
                        <th className="py-1 pr-3">CE</th>
                        <th className="py-1 pr-3">PE Symbol</th>
                        <th className="py-1 pr-3">PE</th>
                        <th className="py-1 pr-3">Status</th>
                      </tr>
                    </thead>
                    <tbody>
                      {previewData.resolvedStrikes.map((row) => (
                        <tr key={row.label} className="border-b border-[#2a2e39] text-[#d1d4dc]">
                          <td className="py-1 pr-3">{row.label}</td>
                          <td className="py-1 pr-3">{row.role}</td>
                          <td className="py-1 pr-3 font-medium">{row.strike}</td>
                          <td className="py-1 pr-3 font-mono text-[10px]">{row.ceSymbol}</td>
                          <td className="py-1 pr-3">
                            {row.ceFound ? <span className="text-green-400">✓</span> : <span className="text-red-400">✗</span>}
                          </td>
                          <td className="py-1 pr-3 font-mono text-[10px]">{row.peSymbol}</td>
                          <td className="py-1 pr-3">
                            {row.peFound ? <span className="text-green-400">✓</span> : <span className="text-red-400">✗</span>}
                          </td>
                          <td className="py-1 pr-3">
                            <span className={row.validationStatus === 'PASS' ? 'text-green-400' : 'text-red-400'}>
                              {row.validationStatus}
                            </span>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>

                {/* Warnings */}
                {previewData.warnings.length > 0 && (
                  <div className="text-[11px] text-yellow-300">
                    {previewData.warnings.map((w, i) => (
                      <div key={i}>⚠ {w}</div>
                    ))}
                  </div>
                )}
              </div>
            )}
          </>
        )}
      </div>
    </div>
  );
}
