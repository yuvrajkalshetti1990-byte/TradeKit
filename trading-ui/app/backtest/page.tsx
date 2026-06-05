'use client';

import React, { useState } from 'react';
import MainLayout from '@/components/layout/MainLayout';

// ---------------------------------------------------------------------------
// Replay / Backtest Lab.
//   One Day  → POST /api/v1/backtest/replay         (Phase 5.4 one-day replay)
//   Weekly   → POST /api/v1/backtest/weekly-replay  (Replay-3 date-range batch)
// Diagnostic only. tradeSimulationTrusted=false; headlinePnl=null.
// Trade-simulator fill model: SIGNAL_CLOSE. No tick exits, no SL/TGT/trailing,
// no slippage. P&L displayed is diagnostic only — never a trusted backtest P&L.
// ---------------------------------------------------------------------------

type IndexName = 'NIFTY' | 'BANKNIFTY' | 'SENSEX';
type FillModel = 'SIGNAL_CLOSE';
type StrategyMode = 'Short' | 'Long' | 'Both';
type RunMode = 'oneday' | 'weekly';
type ExpiryMode = 'CURRENT_WEEKLY' | 'NEXT_WEEKLY' | 'MONTHLY';

const INDEXES: IndexName[] = ['NIFTY', 'BANKNIFTY', 'SENSEX'];
const FILL_MODELS: FillModel[] = ['SIGNAL_CLOSE'];
const STRATEGY_MODES: StrategyMode[] = ['Short', 'Long', 'Both'];
const EXPIRY_MODES: ExpiryMode[] = ['CURRENT_WEEKLY', 'NEXT_WEEKLY', 'MONTHLY'];
const EXPIRY_MODE_LABELS: Record<ExpiryMode, string> = {
  CURRENT_WEEKLY: 'Weekly as of replay date',
  NEXT_WEEKLY: 'Next weekly as of replay date',
  MONTHLY: 'Monthly as of replay date',
};

const TRADE_COLUMNS = [
  'Entry Time', 'Exit Time', 'Strike', 'Direction', 'Trade Type',
  'Entry Price', 'Exit Price', 'Points', 'P&L', 'Exit Reason', 'Status',
];

interface BacktestTrade {
  tradeId?: string;
  label?: string;
  strike?: number;
  direction?: string;
  tradeType?: string;
  entryTime?: string;
  entryPrice?: number;
  exitTime?: string | null;
  exitReason?: string | null;
  exitPrice?: number | null;
  points?: number | null;
  grossPnl?: number | null;
  netPnl?: number | null;
  status?: string;
  fillModel?: string;
}
interface BacktestResult {
  status: string;
  runId?: string | null;
  runDir?: string | null;
  message?: string;
  preflight?: {
    status?: string;
    recommendedForReplay?: boolean;
    reason?: string;
    isHoliday?: boolean;
    isSessionDay?: boolean;
    strikesLoaded?: number;
    warmupStatus?: string;
  };
  report?: {
    dataQualityStatus?: string | null;
    warmupStatus?: string | null;
    indicatorParityStatus?: string | null;
    signalParityStatus?: string | null;
    orchestrationParityStatus?: string | null;
    tradeSimulationStatus?: string | null;
    tradeSimulationTrusted?: boolean;
    headlinePnl?: number | null;
    diagnosticHeadlinePnl?: number | null;
    fillModel?: string;
    parityValidated?: boolean;
    parityStatus?: string;
    strikesLoaded?: number;
    indicatorBarsTotal?: number;
    warmupBarsTotal?: number;
  };
  summary?: {
    totalTrades?: number;
    closedTrades?: number;
    openTrades?: number;
    wins?: number;
    losses?: number;
    totalPoints?: number;
    grossPnl?: number;
    netPnl?: number;
    fillModel?: string;
    tradeSimulationTrusted?: boolean;
  };
  trades?: BacktestTrade[];
  limitations?: string[];
}

// ── Weekly (Replay-3) result shapes ────────────────────────────────────────
interface WeeklyDay {
  date: string;
  sessionStatus?: string;
  moneynessStatus?: string;
  dataQualityStatus?: string;
  replayStatus?: string;
  referencePrice?: number | null;
  atm?: number | null;
  expiry?: string | null;
  resolvedExpiry?: string | null;
  expiryMode?: string;
  expirySource?: string;
  expiryAnchoredOn?: string;
  availableExpiriesConsidered?: string[];
  strikes?: Record<string, number>;
  tradesCount?: number;
  diagnosticPnl?: number | null;
  warnings?: string[];
  errors?: string[];
  skipReason?: string | null;
}
interface WeeklyResult {
  status: string;
  errorCode?: string;
  message?: string;
  data?: {
    runId?: string;
    mode?: string;
    index?: string;
    startDate?: string;
    endDate?: string;
    expiryMode?: string;
    tradeSimulationTrusted?: boolean;
    headlinePnl?: number | null;
    outputDir?: string;
    summary?: {
      tradingDays?: number;
      passedDays?: number;
      failedDays?: number;
      skippedDays?: number;
      totalTrades?: number;
      diagnosticPnl?: number;
      blockingIssues?: string[];
    };
    days?: WeeklyDay[];
    limitations?: string[];
  };
}

const fmtMoney = (v?: number | null) =>
  v == null ? '—' : `₹${v.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
const fmtNum = (v?: number | null, digits = 2) =>
  v == null ? '—' : v.toFixed(digits);
const fmtTime = (iso?: string | null) => {
  if (!iso) return '—';
  // ISO contains "...T09:15:00+05:30" — slice the time portion.
  const t = iso.includes('T') ? iso.split('T')[1] || '' : iso;
  return t.slice(0, 8) || iso;
};

const BacktestLabPage = () => {
  const [runMode, setRunMode] = useState<RunMode>('oneday');
  const [index, setIndex] = useState<IndexName>('NIFTY');
  const [date, setDate] = useState('');
  const [startDate, setStartDate] = useState('');
  const [endDate, setEndDate] = useState('');
  const [expiryMode, setExpiryMode] = useState<ExpiryMode>('CURRENT_WEEKLY');
  const [warmupDays, setWarmupDays] = useState('5');
  const [fillModel, setFillModel] = useState<FillModel>('SIGNAL_CLOSE');
  const [strategyMode, setStrategyMode] = useState<StrategyMode>('Both');
  const [allowDegraded, setAllowDegraded] = useState(false);

  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<BacktestResult | null>(null);
  const [weeklyResult, setWeeklyResult] = useState<WeeklyResult | null>(null);

  const inputClass =
    'w-full bg-gray-900 border border-gray-700 rounded-md px-3 py-2 text-sm text-white ' +
    'focus:outline-none focus:border-blue-500 disabled:opacity-50 disabled:cursor-not-allowed';
  const labelClass = 'block text-xs font-medium text-gray-400 mb-1';

  const canRun =
    !loading &&
    (runMode === 'oneday' ? Boolean(date) : Boolean(startDate) && Boolean(endDate));

  const runOneDay = async () => {
    const res = await fetch('/api/v1/backtest/replay', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        index,
        date,
        warmupDays: parseInt(warmupDays, 10) || 0,
        fillModel,
        simulateTrades: true,
        allowDegraded,
      }),
    });
    const json = (await res.json()) as BacktestResult & { detail?: string };
    if (!res.ok) {
      setError(json?.detail || `Backend returned HTTP ${res.status}`);
    } else {
      setResult(json);
    }
  };

  const runWeekly = async () => {
    const res = await fetch('/api/v1/backtest/weekly-replay', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        index,
        startDate,
        endDate,
        warmupDays: parseInt(warmupDays, 10) || 0,
        expiryMode,
        allowDegraded,
        fillModel,
        strategyMode,
      }),
    });
    const json = (await res.json()) as WeeklyResult & { detail?: string };
    if (!res.ok) {
      setError(json?.detail || `Backend returned HTTP ${res.status}`);
    } else if (json.status === 'error') {
      setError(`${json.errorCode || 'ERROR'}: ${json.message || 'weekly replay failed'}`);
      setWeeklyResult(json);
    } else {
      setWeeklyResult(json);
    }
  };

  const run = async () => {
    if (!canRun) return;
    setLoading(true);
    setError(null);
    setResult(null);
    setWeeklyResult(null);
    try {
      if (runMode === 'oneday') {
        await runOneDay();
      } else {
        await runWeekly();
      }
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : 'Network error');
    } finally {
      setLoading(false);
    }
  };

  const report = result?.report;
  const summary = result?.summary;
  const trades = result?.trades || [];
  const limitations = result?.limitations && result.limitations.length > 0
    ? result.limitations
    : ['Diagnostic replay only — trade_simulation_trusted=false', 'headline_pnl=null (use diagnostic_headline_pnl)',
       'Tick exits (Fixed SL/TGT/Trailing) excluded', 'Slippage excluded; charges = 0 (placeholder)',
       'TradingView visual cross-validation user-owned'];

  const wins = summary?.wins ?? 0;
  const losses = summary?.losses ?? 0;
  const winRate = (wins + losses) > 0 ? `${Math.round((wins / (wins + losses)) * 100)}%` : '—';

  const wData = weeklyResult?.data;
  const wSummary = wData?.summary;
  const wDays = wData?.days || [];
  const wBlocking = wSummary?.blockingIssues || [];

  const runButtonLabel = runMode === 'weekly' ? 'Run Weekly Diagnostic' : 'Run Backtest';

  return (
    <MainLayout>
      <div className="min-h-screen bg-gray-900 text-white p-4 sm:p-6">
        {/* 1. Header */}
        <div className="mb-6">
          <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3">
            <div>
              <h1 className="text-2xl sm:text-3xl font-bold text-white mb-1">Replay / Backtest Lab</h1>
              <p className="text-sm text-gray-400">
                Diagnostic replay — one-day or weekly/date-range (NOT a trusted backtest)
              </p>
            </div>
            <span className="inline-flex items-center self-start sm:self-auto px-3 py-1 rounded-full text-xs font-bold bg-amber-500/20 text-amber-300 border border-amber-500/40">
              DIAGNOSTIC ONLY · TRUSTED P&amp;L = NO
            </span>
          </div>
        </div>

        {/* 2. Setup panel */}
        <div className="mb-6 bg-gray-800 rounded-lg border border-gray-700 p-4 sm:p-5">
          <h2 className="text-sm font-semibold text-gray-200 mb-4">Setup</h2>

          {/* Run-mode toggle */}
          <div className="mb-4">
            <label className={labelClass}>Run Mode</label>
            <div className="inline-flex rounded-md border border-gray-700 overflow-hidden">
              {([['oneday', 'One Day'], ['weekly', 'Date Range / Weekly']] as [RunMode, string][]).map(
                ([mode, label]) => (
                  <button
                    key={mode}
                    type="button"
                    onClick={() => setRunMode(mode)}
                    disabled={loading}
                    className={`px-4 py-2 text-sm font-medium transition-colors disabled:opacity-50 ${
                      runMode === mode
                        ? 'bg-blue-600 text-white'
                        : 'bg-gray-900 text-gray-300 hover:bg-gray-700'
                    }`}
                  >
                    {label}
                  </button>
                )
              )}
            </div>
          </div>

          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4">
            <div>
              <label className={labelClass}>Index</label>
              <select value={index} onChange={(e) => setIndex(e.target.value as IndexName)}
                      disabled={loading} className={inputClass}>
                {INDEXES.map((i) => <option key={i} value={i}>{i}</option>)}
              </select>
              {runMode === 'weekly' && index !== 'NIFTY' && (
                <p className="mt-1 text-[11px] text-amber-300/80">Weekly replay supports NIFTY only this phase.</p>
              )}
            </div>

            {/* One-day: single Date.  Weekly: Start + End. */}
            {runMode === 'oneday' ? (
              <div>
                <label className={labelClass}>Date</label>
                <input type="date" value={date} onChange={(e) => setDate(e.target.value)}
                       disabled={loading} className={inputClass} />
              </div>
            ) : (
              <>
                <div>
                  <label className={labelClass}>Start Date</label>
                  <input type="date" value={startDate} onChange={(e) => setStartDate(e.target.value)}
                         disabled={loading} className={inputClass} />
                </div>
                <div>
                  <label className={labelClass}>End Date</label>
                  <input type="date" value={endDate} onChange={(e) => setEndDate(e.target.value)}
                         disabled={loading} className={inputClass} />
                </div>
              </>
            )}

            <div>
              <label className={labelClass}>Warmup Days</label>
              <input type="number" min={0} max={20} value={warmupDays}
                     onChange={(e) => setWarmupDays(e.target.value)}
                     disabled={loading} className={inputClass} />
            </div>

            {/* Weekly-only: expiry mode */}
            {runMode === 'weekly' && (
              <div>
                <label className={labelClass}>Expiry Rule</label>
                <select value={expiryMode} onChange={(e) => setExpiryMode(e.target.value as ExpiryMode)}
                        disabled={loading} className={inputClass}>
                  {EXPIRY_MODES.map((m) => <option key={m} value={m}>{EXPIRY_MODE_LABELS[m]}</option>)}
                </select>
                <p className="mt-1 text-[11px] text-gray-500">
                  Expiry is resolved separately for each replay date. It does not use today&apos;s expiry.
                </p>
              </div>
            )}

            <div>
              <label className={labelClass}>Fill Model</label>
              <select value={fillModel} onChange={(e) => setFillModel(e.target.value as FillModel)}
                      disabled={loading} className={inputClass}>
                {FILL_MODELS.map((f) => <option key={f} value={f}>{f}</option>)}
              </select>
            </div>

            <div>
              <label className={labelClass}>Strategy Mode <span className="text-gray-600">(cosmetic — uses config)</span></label>
              <select value={strategyMode} onChange={(e) => setStrategyMode(e.target.value as StrategyMode)}
                      disabled={loading} className={inputClass}>
                {STRATEGY_MODES.map((m) => <option key={m} value={m}>{m}</option>)}
              </select>
            </div>

            <div className="flex items-end">
              <label className="flex items-center gap-2 text-sm text-gray-300 select-none">
                <input type="checkbox" checked={allowDegraded}
                       onChange={(e) => setAllowDegraded(e.target.checked)}
                       disabled={loading}
                       className="w-4 h-4 rounded bg-gray-900 border-gray-700" />
                Allow degraded data {runMode === 'oneday'
                  ? '(run even if preflight not recommended)'
                  : '(run a date even if some CE/PE symbols are missing)'}
              </label>
            </div>
          </div>

          <div className="mt-5 flex flex-col sm:flex-row sm:items-center gap-3">
            <button type="button" onClick={run} disabled={!canRun}
                    title={canRun ? 'Run diagnostic replay' : (loading ? 'Running…' : 'Select date(s) first')}
                    className={`px-5 py-2 rounded-md text-sm font-semibold ${
                      canRun ? 'bg-blue-600 hover:bg-blue-700 text-white' :
                      'bg-gray-700 text-gray-400 cursor-not-allowed opacity-60'
                    }`}>
              {loading ? 'Running…' : runButtonLabel}
            </button>
            {loading && (
              <span className="text-xs text-amber-300/80">
                {runMode === 'weekly'
                  ? 'Running weekly diagnostic replay…'
                  : 'Calling backend — preflight + replay…'}
              </span>
            )}
            {error && <span className="text-xs text-red-400">Error: {error}</span>}
            {runMode === 'oneday' && result?.runId && (
              <span className="text-xs text-gray-400 font-mono truncate" title={result.runDir || ''}>
                run: {result.runId}
              </span>
            )}
            {runMode === 'weekly' && wData?.runId && (
              <span className="text-xs text-gray-400 font-mono truncate" title={wData.outputDir || ''}>
                run: {wData.runId}
              </span>
            )}
          </div>
        </div>

        {/* ─────────────────  WEEKLY RESULTS  ───────────────── */}
        {runMode === 'weekly' && weeklyResult && wData && (
          <>
            {/* Top diagnostic banner */}
            <div className="mb-6 rounded-lg border border-amber-500/40 bg-amber-500/10 px-4 py-3 text-sm font-semibold text-amber-300">
              DIAGNOSTIC ONLY — not trusted backtest P&amp;L · tradeSimulationTrusted=false · headlinePnl=null
            </div>

            {/* Weekly summary cards */}
            <div className="mb-6 bg-gray-800 rounded-lg border border-gray-700 p-4 sm:p-5">
              <h2 className="text-sm font-semibold text-gray-200 mb-3">
                Weekly Summary <span className="text-[10px] text-amber-300/80 font-normal">diagnostic only</span>
              </h2>
              <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-7 gap-3">
                {[
                  { label: 'Trading days', value: wSummary?.tradingDays ?? '--' },
                  { label: 'Passed days', value: wSummary?.passedDays ?? '--', tone: 'text-green-400' },
                  { label: 'Failed days', value: wSummary?.failedDays ?? '--', tone: 'text-red-400' },
                  { label: 'Skipped days', value: wSummary?.skippedDays ?? '--', tone: 'text-gray-300' },
                  { label: 'Total trades', value: wSummary?.totalTrades ?? '--' },
                  { label: 'Diagnostic P&L', value: fmtMoney(wSummary?.diagnosticPnl) },
                  { label: 'Trusted P&L', value: 'No', tone: 'text-red-400' },
                ].map((c) => (
                  <div key={c.label} className="bg-gray-900 rounded-md border border-gray-700 p-3">
                    <div className="text-[11px] text-gray-500 mb-1">{c.label}</div>
                    <div className={`text-base font-bold ${c.tone || 'text-gray-200'}`}>{c.value}</div>
                  </div>
                ))}
              </div>
              <div className="mt-3 text-[10px] text-gray-500">
                Diagnostic P&amp;L is NOT a trusted backtest result · headlinePnl = null
              </div>
            </div>

            {/* Blocking issues */}
            {wBlocking.length > 0 && (
              <div className="mb-6 rounded-lg border border-red-500/40 bg-red-500/10 p-4">
                <h2 className="text-sm font-semibold text-red-300 mb-2">Blocking Issues</h2>
                <ul className="space-y-1 text-sm text-red-300/90 list-disc list-inside">
                  {wBlocking.map((b, i) => <li key={i}>{b}</li>)}
                </ul>
              </div>
            )}

            {/* Per-day table */}
            <div className="mb-6 bg-gray-800 rounded-lg border border-gray-700 overflow-hidden">
              <div className="px-4 sm:px-5 py-3 border-b border-gray-700 flex items-center justify-between">
                <h2 className="text-sm font-semibold text-gray-200">Per-Day Diagnostic Replay</h2>
                <span className="text-[11px] text-gray-500">{wDays.length} day(s) · each day resolves its own expiry and ATM/S1–S5</span>
              </div>
              <div className="overflow-x-auto">
                <table className="w-full">
                  <thead className="bg-gray-700">
                    <tr>
                      {['Date', 'Session', 'Expiry', 'ATM', 'S1', 'S2', 'S3', 'S4', 'S5', 'Moneyness',
                        'Data Quality', 'Replay', 'Trades', 'Diagnostic P&L', 'Warnings / Errors'].map((col) => (
                        <th key={col} className="p-3 text-left text-gray-300 font-semibold text-xs whitespace-nowrap">
                          {col}
                        </th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {wDays.length === 0 && (
                      <tr>
                        <td colSpan={15} className="p-8 text-center text-sm text-gray-500">
                          No days in range.
                        </td>
                      </tr>
                    )}
                    {wDays.map((d) => {
                      const s = d.strikes || {};
                      const notes = [...(d.warnings || []), ...(d.errors || []),
                        ...(d.skipReason ? [d.skipReason] : [])];
                      const pnlPositive = (d.diagnosticPnl ?? 0) >= 0;
                      return (
                        <tr key={d.date} className="border-t border-gray-700/60">
                          <td className="p-3 text-gray-300 text-xs whitespace-nowrap">{d.date}</td>
                          <td className={`p-3 text-xs font-semibold ${sessionTone(d.sessionStatus)}`}>{d.sessionStatus ?? '—'}</td>
                          <td className="p-3 text-gray-300 text-xs whitespace-nowrap">{d.resolvedExpiry ?? d.expiry ?? '—'}</td>
                          <td className="p-3 text-gray-300 text-xs">{d.atm ?? '—'}</td>
                          <td className="p-3 text-gray-400 text-xs">{s.S1 ?? '—'}</td>
                          <td className="p-3 text-gray-400 text-xs">{s.S2 ?? '—'}</td>
                          <td className="p-3 text-gray-200 text-xs font-semibold">{s.S3 ?? '—'}</td>
                          <td className="p-3 text-gray-400 text-xs">{s.S4 ?? '—'}</td>
                          <td className="p-3 text-gray-400 text-xs">{s.S5 ?? '—'}</td>
                          <td className={`p-3 text-xs font-semibold ${pillTone(d.moneynessStatus)}`}>{d.moneynessStatus ?? '—'}</td>
                          <td className={`p-3 text-xs font-semibold ${pillTone(d.dataQualityStatus)}`}>{d.dataQualityStatus ?? '—'}</td>
                          <td className={`p-3 text-xs font-semibold ${pillTone(d.replayStatus)}`}>{d.replayStatus ?? '—'}</td>
                          <td className="p-3 text-gray-300 text-xs">{d.tradesCount ?? 0}</td>
                          <td className={`p-3 text-xs font-semibold ${pnlPositive ? 'text-green-400' : 'text-red-400'}`}>
                            {d.diagnosticPnl == null ? '—' : fmtMoney(d.diagnosticPnl)}
                          </td>
                          <td className="p-3 text-gray-400 text-xs max-w-xs">
                            {notes.length > 0 ? notes.join('; ') : '—'}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            </div>

            {/* Output path */}
            <div className="mb-6 bg-gray-800 rounded-lg border border-gray-700 p-4 sm:p-5">
              <h2 className="text-sm font-semibold text-gray-200 mb-2">Output</h2>
              <div className="text-xs text-gray-400 font-mono break-all">
                runId: {wData.runId || '—'}
              </div>
              <div className="text-xs text-gray-400 font-mono break-all mt-1">
                outputDir: {wData.outputDir || '—'}
              </div>
            </div>

            {/* Limitations */}
            <div className="bg-gray-800 rounded-lg border border-gray-700 p-4 sm:p-5">
              <h2 className="text-sm font-semibold text-gray-200 mb-3">Limitations</h2>
              <ul className="space-y-1.5 text-sm text-gray-400 list-disc list-inside">
                {(wData.limitations && wData.limitations.length > 0 ? wData.limitations : limitations)
                  .map((line, i) => <li key={i}>{line}</li>)}
              </ul>
            </div>
          </>
        )}

        {/* ─────────────────  ONE-DAY RESULTS  ───────────────── */}
        {runMode === 'oneday' && (
          <>
            {/* 3. Status strip */}
            <div className="mb-6 bg-gray-800 rounded-lg border border-gray-700 p-4 sm:p-5">
              <h2 className="text-sm font-semibold text-gray-200 mb-3">Status</h2>
              <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-3">
                {[
                  { label: 'Preflight',     value: result?.preflight?.status ?? '--', tone: pillTone(result?.preflight?.status) },
                  { label: 'Data quality',  value: report?.dataQualityStatus ?? '--', tone: pillTone(report?.dataQualityStatus) },
                  { label: 'Indicator parity', value: report?.indicatorParityStatus ?? '--', tone: pillTone(report?.indicatorParityStatus) },
                  { label: 'Signal parity', value: report?.signalParityStatus ?? '--', tone: pillTone(report?.signalParityStatus) },
                  { label: 'Trade sim',     value: report?.tradeSimulationStatus ?? (result ? 'NOT_RUN' : 'Not run'), tone: 'text-gray-300' },
                  { label: 'Trusted P&L',   value: 'No', tone: 'text-red-400' },
                ].map((s) => (
                  <div key={s.label} className="bg-gray-900 rounded-md border border-gray-700 p-3">
                    <div className="text-[11px] uppercase tracking-wide text-gray-500 mb-1">{s.label}</div>
                    <div className={`text-sm font-semibold ${s.tone}`}>{s.value}</div>
                  </div>
                ))}
              </div>
              {result?.message && (
                <div className="mt-3 text-xs text-amber-300/80">{result.message}</div>
              )}
            </div>

            {/* 4. Chart + 5. Summary */}
            <div className="mb-6 grid grid-cols-1 lg:grid-cols-3 gap-6">
              <div className="lg:col-span-2 bg-gray-800 rounded-lg border border-gray-700 p-4 sm:p-5">
                <div className="flex items-center justify-between mb-3">
                  <h2 className="text-sm font-semibold text-gray-200">Historical Chart</h2>
                  <span className="text-[11px] text-gray-500">Placeholder · not wired in Phase 5.4</span>
                </div>
                <div className="h-64 rounded-md border border-dashed border-gray-700 bg-gray-900 flex items-center justify-center">
                  <span className="text-sm text-gray-500">
                    Chart not implemented in Phase 5.4 — TradingView visual validation remains user-owned.
                  </span>
                </div>
                <div className="mt-4 flex flex-wrap items-center gap-x-5 gap-y-2 text-xs text-gray-400">
                  <span className="flex items-center gap-2"><span className="inline-block w-3 h-3 rounded-full bg-yellow-400" /> Signal marker</span>
                  <span className="flex items-center gap-2"><span className="inline-block w-3 h-3 rounded-full bg-green-400" /> Entry marker</span>
                  <span className="flex items-center gap-2"><span className="inline-block w-3 h-3 rounded-full bg-red-400" /> Exit marker</span>
                  <span className="flex items-center gap-2"><span className="inline-block w-4 h-0.5 bg-blue-400" /> Candle close</span>
                  <span className="flex items-center gap-2"><span className="inline-block w-4 h-0.5 bg-gray-300" /> Day open</span>
                </div>
              </div>

              <div className="bg-gray-800 rounded-lg border border-gray-700 p-4 sm:p-5">
                <h2 className="text-sm font-semibold text-gray-200 mb-3">Summary <span className="text-[10px] text-amber-300/80 font-normal">diagnostic only</span></h2>
                <div className="grid grid-cols-2 gap-3">
                  {[
                    { label: 'Total trades',          value: summary?.totalTrades ?? '--' },
                    { label: 'Closed / Open',         value: summary ? `${summary.closedTrades ?? 0} / ${summary.openTrades ?? 0}` : '--' },
                    { label: 'Wins / Losses',         value: summary ? `${summary.wins ?? 0} / ${summary.losses ?? 0}` : '--' },
                    { label: 'Win rate',              value: summary ? winRate : '--' },
                    { label: 'Total points',          value: fmtNum(summary?.totalPoints) },
                    { label: 'Diagnostic gross P&L',  value: fmtMoney(summary?.grossPnl) },
                    { label: 'Diagnostic net P&L',    value: fmtMoney(summary?.netPnl) },
                    { label: 'Fill model',            value: report?.fillModel ?? summary?.fillModel ?? '--' },
                  ].map((c) => (
                    <div key={c.label} className="bg-gray-900 rounded-md border border-gray-700 p-3">
                      <div className="text-[11px] text-gray-500 mb-1">{c.label}</div>
                      <div className="text-base font-bold text-gray-200">{c.value}</div>
                    </div>
                  ))}
                </div>
                <div className="mt-3 text-[10px] text-gray-500">
                  Trusted P&amp;L: <span className="text-red-400 font-semibold">No</span> · headlinePnl = null
                </div>
              </div>
            </div>

            {/* 6. Trades table */}
            <div className="mb-6 bg-gray-800 rounded-lg border border-gray-700 overflow-hidden">
              <div className="px-4 sm:px-5 py-3 border-b border-gray-700 flex items-center justify-between">
                <h2 className="text-sm font-semibold text-gray-200">Replay Trades</h2>
                {trades.length > 0 && (
                  <span className="text-[11px] text-gray-500">{trades.length} row(s) · diagnostic</span>
                )}
              </div>
              <div className="overflow-x-auto">
                <table className="w-full">
                  <thead className="bg-gray-700">
                    <tr>
                      {TRADE_COLUMNS.map((col) => (
                        <th key={col} className="p-3 text-left text-gray-300 font-semibold text-xs whitespace-nowrap">
                          {col}
                        </th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {trades.length === 0 && (
                      <tr>
                        <td colSpan={TRADE_COLUMNS.length} className="p-8 text-center text-sm text-gray-500">
                          {result ? 'No replay trades for this date.' : 'No replay results yet. Click Run Backtest.'}
                        </td>
                      </tr>
                    )}
                    {trades.map((t, i) => {
                      const pnlPositive = (t.netPnl ?? t.grossPnl ?? 0) >= 0;
                      return (
                        <tr key={t.tradeId || i} className="border-t border-gray-700/60">
                          <td className="p-3 text-gray-300 text-xs">{fmtTime(t.entryTime)}</td>
                          <td className="p-3 text-gray-300 text-xs">{fmtTime(t.exitTime)}</td>
                          <td className="p-3 text-gray-300 text-xs">{t.label ?? '—'}{t.strike ? ` · ${t.strike}` : ''}</td>
                          <td className={`p-3 text-xs font-semibold ${t.direction === 'LONG' ? 'text-green-400' : 'text-red-400'}`}>
                            {t.direction ?? '—'}
                          </td>
                          <td className="p-3 text-gray-300 text-xs">{t.tradeType ?? '—'}</td>
                          <td className="p-3 text-gray-300 text-xs">{fmtNum(t.entryPrice)}</td>
                          <td className="p-3 text-gray-300 text-xs">{t.exitPrice == null ? '—' : fmtNum(t.exitPrice)}</td>
                          <td className={`p-3 text-xs font-semibold ${(t.points ?? 0) >= 0 ? 'text-green-400' : 'text-red-400'}`}>
                            {t.points == null ? '—' : `${t.points >= 0 ? '+' : ''}${t.points.toFixed(2)}`}
                          </td>
                          <td className={`p-3 text-xs font-semibold ${pnlPositive ? 'text-green-400' : 'text-red-400'}`}>
                            {fmtMoney(t.netPnl ?? t.grossPnl)}
                          </td>
                          <td className="p-3 text-gray-300 text-xs">{t.exitReason ?? '—'}</td>
                          <td className="p-3 text-gray-300 text-xs">{t.status ?? '—'}</td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            </div>

            {/* 7. Limitations panel */}
            <div className="bg-gray-800 rounded-lg border border-gray-700 p-4 sm:p-5">
              <h2 className="text-sm font-semibold text-gray-200 mb-3">Limitations</h2>
              <ul className="space-y-1.5 text-sm text-gray-400 list-disc list-inside">
                {limitations.map((line, i) => <li key={i}>{line}</li>)}
              </ul>
            </div>
          </>
        )}
      </div>
    </MainLayout>
  );
};

function pillTone(v?: string | null): string {
  if (!v || v === '--') return 'text-gray-400';
  const up = v.toUpperCase();
  if (up === 'OK' || up === 'PASS') return 'text-green-400';
  if (up === 'DEGRADED' || up === 'PARTIAL') return 'text-amber-300';
  if (up === 'FAIL') return 'text-red-400';
  if (up === 'SKIPPED' || up === 'NOT_RUN') return 'text-gray-400';
  return 'text-gray-300';
}

function sessionTone(v?: string | null): string {
  const up = (v || '').toUpperCase();
  if (up === 'TRADING_DAY') return 'text-green-400';
  if (up === 'WEEKEND' || up === 'HOLIDAY') return 'text-gray-400';
  return 'text-gray-300';
}

export default BacktestLabPage;
