'use client';

import React, { useState, useEffect, useRef, useCallback } from 'react';
import { useExecutionMode, useStrategyStatus } from '@/providers/StrategyProvider';
import {
  Play, CheckCircle2, Loader2, AlertCircle, RefreshCw,
  Key, ExternalLink, ShieldCheck, ChevronDown, ChevronUp,
  OctagonX, ShieldAlert,
} from 'lucide-react';

interface StartupStatus {
  state: 'LOADING' | 'IDLE' | 'STARTING' | 'AUTHENTICATING' | 'WARMING_UP' | 'READY' | 'ERROR';
  message: string;
  details?: string;
  // Backend-authoritative execution mode (from /strategy/status). Default PAPER.
  // The badge reads this; the UI never infers or selects LIVE locally.
  executionMode?: string;
}

// Shape of a single preparation step from /api/v1/live/execution-mode
interface PrepStep {
  step: string;
  ok: boolean | null;
  recoverable: boolean;
  message: string;
}

// Full execution-mode state returned by the backend
interface ExecutionModeState {
  selectedMode: 'PAPER' | 'LIVE';       // execution ROUTING authority (operator intent)
  status: string;                       // readiness STATUS (LIVE_ACTIVE == live execution ready now) — NOT routing
  reason: string | null;
  warnings: string[];
  preparation: PrepStep[];
  emergencyStop: boolean;
  selectedBy: string | null;
  selectedAt: string | null;
  prepStartedAt: string | null;
  lastEvalAt: string | null;
}

const StartupOrchestrator = ({
  selectedIndex = 'NIFTY',
  onStatusChange,
  compact = false,
}: {
  selectedIndex: string;
  onStatusChange?: (running: boolean) => void;
  compact?: boolean;
}) => {
  const [status, setStatus]           = useState<StartupStatus>({ state: 'LOADING', message: 'Checking...' });
  const [isProcessing, setIsProcessing] = useState(false);

  // Fyers auth UI
  const [waitingForCallback, setWaitingForCallback] = useState(false);
  const [showManualPaste, setShowManualPaste]       = useState(false);
  const [manualToken, setManualToken]               = useState('');
  const [manualSaving, setManualSaving]             = useState(false);
  const [authMsg, setAuthMsg]                       = useState<{ type: 'success' | 'error'; text: string } | null>(null);
  const pollRef = useRef<NodeJS.Timeout | null>(null);

  // Execution Mode state — sourced exclusively from the backend
  const [execMode, setExecMode] = useState<ExecutionModeState | null>(null);
  const [modeChanging, setModeChanging] = useState(false);
  const [modeError, setModeError] = useState<string | null>(null);
  const [emergencyChanging, setEmergencyChanging] = useState(false);

  // ── helpers ─────────────────────────────────────────────────────────────
  const stopPoll = () => {
    if (pollRef.current) { clearInterval(pollRef.current); pollRef.current = null; }
  };

  // ── Fetch execution mode from backend (read-only) ───────────────────────
  const fetchExecMode = useCallback(async () => {
    try {
      const res = await fetch('/api/v1/live/execution-mode');
      if (!res.ok) return;
      const json = await res.json();
      if (json?.status === 'success' && json?.data) {
        setExecMode(json.data as ExecutionModeState);
      }
    } catch {
      // non-fatal — keep showing last known state
    }
  }, []);

  // ── on mount: restore engine state from API (LOADING → actual state) ───
  useEffect(() => {
    const init = async () => {
      try {
        const [sRes, aRes] = await Promise.all([
          fetch(`/api/v1/strategy/status?index=${selectedIndex}`),
          fetch('/auth/fyers/token-status'),
        ]);
        if (sRes.ok) {
          const r = await sRes.json();
          if (r.status === 'success' && r.data?.engineRunning) {
            const d = r.data;
            setStatus(d.isWarmingUp
              ? { state: 'WARMING_UP', message: 'Warming Up Indicators...', details: `Bar ${d.barIndex || 0}`, executionMode: d.executionMode }
              : { state: 'READY', message: 'Ready for Market', details: `${d.index || selectedIndex} Active`, executionMode: d.executionMode });
            if (onStatusChange) onStatusChange(true);
            return;
          }
        }
        // Engine not running — check auth before settling on IDLE
        if (aRes.ok) {
          const a = await aRes.json();
          if (!a.valid) {
            setStatus({ state: 'AUTHENTICATING', message: 'Fyers Login Required', details: 'Token expired — click Login to reconnect' });
            return;
          }
        }
        setStatus({ state: 'IDLE', message: 'Stopped' });
      } catch (_) {
        setStatus({ state: 'ERROR', message: 'Backend Offline', details: 'Start backend then refresh' });
      }
    };
    init();
    fetchExecMode();
    return stopPoll;
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  // ── Execution mode — Phase 3: StrategyProvider owns the single 4s poll ──
  // (this component used to poll it itself, and with the old double-mount there
  // were two of these running). `fetchExecMode` above is kept only for the
  // immediate refresh after a mode-change mutation; Phase 4 routes that through
  // the service layer.
  const providerExecMode = useExecutionMode();
  useEffect(() => {
    if (providerExecMode) setExecMode(providerExecMode as unknown as ExecutionModeState);
  }, [providerExecMode]);

  // ── OAuth: open Fyers in new tab + poll for callback ─────────────────
  const openFyersLogin = async () => {
    setAuthMsg(null);
    try {
      const res  = await fetch('/auth/fyers/auth-url');
      const data = await res.json();
      if (data.status !== 'success' || !data.url) {
        setAuthMsg({ type: 'error', text: data.message || 'Could not generate login URL.' });
        return;
      }
      window.open(data.url, '_blank', 'noopener,noreferrer');
      setWaitingForCallback(true);
      setAuthMsg({ type: 'success', text: 'Fyers login opened in new tab. Complete login there, then return here.' });

      // Poll token-status every 2 s until valid
      stopPoll();
      pollRef.current = setInterval(async () => {
        try {
          const r = await fetch('/auth/fyers/token-status');
          const t = await r.json();
          if (t.valid) {
            stopPoll();
            setWaitingForCallback(false);
            setAuthMsg({ type: 'success', text: '✓ Fyers connected! Starting engine…' });
            setTimeout(() => startEngine(), 800);
          }
        } catch (_) {}
      }, 2000);
    } catch (e) {
      setAuthMsg({ type: 'error', text: e instanceof Error && e.message ? e.message : 'Network error.' });
    }
  };

  // ── Manual token paste ───────────────────────────────────────────────
  const saveManualToken = async () => {
    const t = manualToken.trim();
    if (!t) { setAuthMsg({ type: 'error', text: 'Paste your access token first.' }); return; }
    setManualSaving(true);
    setAuthMsg(null);
    try {
      const res  = await fetch('/auth/fyers/set-token', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ access_token: t }),
      });
      const data = await res.json();
      if (data.status === 'success') {
        setAuthMsg({ type: 'success', text: '✓ Token verified! Starting engine…' });
        setManualToken('');
        setShowManualPaste(false);
        setTimeout(() => startEngine(), 800);
      } else {
        setAuthMsg({ type: 'error', text: data.message || 'Token rejected — may be expired or wrong format.' });
      }
    } catch (e) {
      setAuthMsg({ type: 'error', text: e instanceof Error && e.message ? e.message : 'Could not reach backend.' });
    } finally {
      setManualSaving(false);
    }
  };

  // ── Start engine ─────────────────────────────────────────────────────
  const startEngine = async () => {
    if (isProcessing || status.state === 'STARTING') return;
    setIsProcessing(true);

    // Check Fyers token BEFORE hitting /start.
    // The start endpoint returns "success" even with an expired token —
    // it just silently fails to backfill candles. We gate it here.
    try {
      const authRes  = await fetch('/auth/fyers/token-status');
      const authData = await authRes.json();
      if (!authData.valid) {
        setStatus({
          state:   'AUTHENTICATING',
          message: 'Fyers Login Required',
          details: 'Token expired — login to connect live data',
        });
        setIsProcessing(false);
        return;
      }
    } catch (_) {
      // backend unreachable — let the start attempt surface the real error
    }

    setStatus({ state: 'STARTING', message: 'Starting Engine...' });
    try {
      const res = await fetch('/api/v1/strategy/start', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ index: selectedIndex }),
      });
      const ct = res.headers.get('content-type') || '';
      if (!ct.includes('application/json')) {
        throw new Error(`Unexpected response: ${(await res.text()).substring(0, 80)}`);
      }
      const result = await res.json();
      if (result.status === 'success') {
        setStatus({ state: 'WARMING_UP', message: 'Warming Up Indicators...' });
      } else if (
        result.message?.toLowerCase().includes('auth') ||
        result.message?.toLowerCase().includes('token')
      ) {
        setStatus({ state: 'AUTHENTICATING', message: 'Fyers Login Required', details: 'Token expired — login to connect live data' });
      } else {
        setStatus({ state: 'ERROR', message: 'Startup Failed', details: result.message });
      }
    } catch (err) {
      setStatus({ state: 'ERROR', message: 'Connection Error', details: err instanceof Error && err.message ? err.message : 'Check backend is running' });
    } finally {
      setIsProcessing(false);
    }
  };

  // ── Stop engine ──────────────────────────────────────────────────────
  const stopEngine = async () => {
    setIsProcessing(true);
    stopPoll();
    try {
      await fetch('/api/v1/strategy/stop', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ index: selectedIndex }),
      });
      setStatus({ state: 'IDLE', message: 'Stopped' });
      if (onStatusChange) onStatusChange(false);
    } catch (_) {} finally {
      setIsProcessing(false);
    }
  };

  // ── Select execution mode (PAPER / LIVE) ─────────────────────────────
  const selectMode = async (mode: 'PAPER' | 'LIVE') => {
    if (modeChanging) return;
    setModeChanging(true);
    setModeError(null);
    try {
      const res = await fetch('/api/v1/live/execution-mode', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ mode, updatedBy: 'OPERATOR' }),
      });
      const json = await res.json();
      if (json?.status === 'success' && json?.data) {
        setExecMode(json.data as ExecutionModeState);
      } else if (json?.status === 'rejected') {
        // LIVE→PAPER blocked by the routing invariant — show the explicit reason.
        setModeError(json?.message || 'Mode change rejected.');
        if (json?.data) setExecMode(json.data as ExecutionModeState);
      } else {
        // refresh from server anyway
        await fetchExecMode();
      }
    } catch {
      await fetchExecMode();
    } finally {
      setModeChanging(false);
    }
  };

  // ── Emergency stop toggle ────────────────────────────────────────────
  const setEmergencyStop = async (engaged: boolean) => {
    if (emergencyChanging) return;
    setEmergencyChanging(true);
    try {
      const res = await fetch('/api/v1/live/emergency-stop', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ engaged, updatedBy: 'OPERATOR' }),
      });
      const json = await res.json();
      if (json?.status === 'success' && json?.data) {
        setExecMode(json.data as ExecutionModeState);
      } else {
        await fetchExecMode();
      }
    } catch {
      await fetchExecMode();
    } finally {
      setEmergencyChanging(false);
    }
  };

  // ── Engine state while running ───────────────────────────────────────
  // Phase 3: StrategyProvider owns the single /strategy/status poll (2s). The
  // original gate is preserved exactly — this only reacts while the engine is in
  // WARMING_UP / STARTING / READY, and is inert otherwise.
  const engineStatus = useStrategyStatus() as {
    engineRunning?: boolean; isWarmingUp?: boolean; barIndex?: number;
    index?: string; regime?: string; executionMode?: string;
  } | null;

  useEffect(() => {
    if (!['WARMING_UP', 'STARTING', 'READY'].includes(status.state)) return;
    const d = engineStatus;
    if (!d) return;

    if (!d.engineRunning) {
      setStatus((prev) => (prev.state === 'IDLE' ? prev : { state: 'IDLE', message: 'Engine Stopped' }));
      if (onStatusChange) onStatusChange(false);
      return;
    }
    if (onStatusChange) onStatusChange(true);

    const next: StartupStatus = d.isWarmingUp
      ? { state: 'WARMING_UP', message: 'Warming Up Indicators...', details: `Bar ${d.barIndex || 0}`, executionMode: d.executionMode }
      : { state: 'READY', message: 'Ready for Market', details: `${d.index} Active | ${d.regime || 'WAIT'}`, executionMode: d.executionMode };

    // Return the previous object when nothing changed: setStatus is in this
    // effect's own dependency chain (via status.state), so handing back a new
    // object every tick would re-trigger the effect forever.
    setStatus((prev) =>
      prev.state === next.state &&
      prev.message === next.message &&
      prev.details === next.details &&
      prev.executionMode === next.executionMode
        ? prev
        : next,
    );
  }, [engineStatus, status.state, onStatusChange]);

  // ── Derived ──────────────────────────────────────────────────────────
  const isLoading  = status.state === 'LOADING';
  const isAuth     = status.state === 'AUTHENTICATING';
  const isRunning  = status.state === 'WARMING_UP' || status.state === 'READY';
  const isStarting = status.state === 'STARTING';

  const borderCls =
    status.state === 'READY'      ? 'bg-green-500/10 border-green-500/30' :
    status.state === 'ERROR'      ? 'bg-red-500/10 border-red-500/30' :
    status.state === 'WARMING_UP' ? 'bg-blue-500/10 border-blue-500/30' :
    isAuth                        ? 'bg-orange-500/10 border-orange-500/30' :
    'bg-gray-800/50 border-gray-700';

  const iconCls =
    status.state === 'READY'      ? 'bg-green-500/20 text-green-400' :
    status.state === 'ERROR'      ? 'bg-red-500/20 text-red-400' :
    isAuth                        ? 'bg-orange-500/20 text-orange-400' :
    ['LOADING', 'WARMING_UP', 'STARTING'].includes(status.state) ? 'bg-blue-500/20 text-blue-400' :
    'bg-gray-700 text-gray-400';

  // ── Execution Mode panel helpers ──────────────────────────────────────

  // ── Execution Status ───────────────────────────────────────────────────
  // The single operator-facing answer to ONE question: "Can the next valid strategy
  // signal place a real Zerodha order?" Exactly three LIVE states — Preparing / Ready /
  // Blocked (+ Paper when simulated). No internal implementation terms exposed.
  type ExecTone = 'ready' | 'prep' | 'blocked' | 'paper';

  // Hard blockers spelled out for the operator: non-recoverable failed prerequisites,
  // else the backend's operator reason.
  const execBlockers = (em: ExecutionModeState): string[] => {
    const out: string[] = [];
    (em.preparation || []).forEach((s) => {
      if (s.ok === false && !s.recoverable && s.message) out.push(s.message);
    });
    if (out.length === 0 && em.reason) out.push(em.reason);
    return out;
  };

  const execStatus = (em: ExecutionModeState): { state: string; detail: string; blockers: string[]; tone: ExecTone } => {
    if (em.emergencyStop || em.status === 'EMERGENCY_STOPPED')
      return { state: 'Blocked', detail: 'Emergency Stop engaged — new LIVE entries are frozen (open positions can still be exited).', blockers: ['Emergency Stop engaged'], tone: 'blocked' };
    if (em.selectedMode !== 'LIVE')
      return { state: 'Paper', detail: 'Simulated execution — no real Zerodha orders are placed.', blockers: [], tone: 'paper' };
    switch (em.status) {
      case 'LIVE_ACTIVE':
        return { state: 'Ready', detail: 'The next valid strategy signal will immediately submit a LIVE Zerodha order. No action needed.', blockers: [], tone: 'ready' };
      case 'WAITING_FOR_MARKET':
        return { state: 'Preparing', detail: 'Setup complete — waiting for the market to open. The next valid signal will place the order automatically; nothing to switch.', blockers: [], tone: 'prep' };
      case 'PREPARING_LIVE':
        return { state: 'Preparing', detail: 'Setting up execution prerequisites before market open.', blockers: [], tone: 'prep' };
      case 'WAITING_FOR_DAY_OPEN':
        return { state: 'Preparing', detail: 'Market open — capturing Day Open. Orders begin automatically once it is captured.', blockers: [], tone: 'prep' };
      case 'WAITING_FOR_FIRST_TICK':
        return { state: 'Preparing', detail: 'Market open — waiting for the first live tick. Orders begin automatically once received.', blockers: [], tone: 'prep' };
      case 'DEGRADED_PAPER':
      case 'LIVE_DEGRADED_OPEN_POSITIONS':
        return { state: 'Blocked', detail: 'Execution cannot proceed until the blocker(s) below are resolved.', blockers: execBlockers(em), tone: 'blocked' };
      default:
        return { state: 'Preparing', detail: 'Preparing execution…', blockers: [], tone: 'prep' };
    }
  };

  const execToneClass = (t: ExecTone): string =>
    t === 'ready'   ? 'text-green-200 bg-green-500/10 border-green-500/25'
    : t === 'blocked' ? 'text-red-200 bg-red-500/10 border-red-500/30'
    : t === 'paper'   ? 'text-gray-300 bg-gray-600/10 border-gray-600/25'
    :                   'text-blue-200 bg-blue-500/10 border-blue-500/25'; // preparing (neutral)

  const execStateColor = (t: ExecTone): string =>
    t === 'ready' ? 'text-green-300' : t === 'blocked' ? 'text-red-300'
    : t === 'paper' ? 'text-gray-300' : 'text-blue-300';

  const prepIcon = (step: PrepStep): string => {
    if (step.ok === true) return '✓';
    if (step.ok === false && step.recoverable) return '⏳';
    if (step.ok === false && !step.recoverable) return '✗';
    return '○';
  };

  const prepIconColor = (step: PrepStep): string => {
    if (step.ok === true) return 'text-green-400';
    if (step.ok === false && step.recoverable) return 'text-amber-400';
    if (step.ok === false && !step.recoverable) return 'text-red-400';
    return 'text-gray-500';
  };

  // ── Execution Mode panel (reused in both compact and full renders) ─────
  const ExecutionModePanel = () => {
    if (!execMode) return null;
    const hasPrep = execMode.preparation && execMode.preparation.length > 0;
    const hasWarnings = execMode.warnings && execMode.warnings.length > 0;

    return (
      <div className="flex flex-col gap-3 mt-3">
        {/* Divider */}
        <div className="border-t border-gray-700/60" />

        {/* PAPER / LIVE mode selector */}
        <div className="flex flex-col gap-2">
          <div className="text-[10px] font-bold uppercase tracking-widest text-gray-500">
            Execution Mode
          </div>
          <div className="flex items-center gap-2">
            <div className="flex rounded-lg overflow-hidden border border-gray-700 bg-gray-900">
              <button
                onClick={() => selectMode('PAPER')}
                disabled={modeChanging || execMode.emergencyStop}
                title={execMode.emergencyStop ? 'Disengage emergency stop before changing mode' : 'Select PAPER mode'}
                className={`px-4 py-1.5 text-xs font-bold transition-all disabled:cursor-not-allowed ${
                  execMode.selectedMode === 'PAPER'
                    ? 'bg-amber-600/30 text-amber-300 border-r border-amber-600/30'
                    : 'text-gray-400 hover:text-gray-200 border-r border-gray-700 hover:bg-gray-800 disabled:opacity-50'
                }`}
              >
                PAPER
              </button>
              <button
                onClick={() => selectMode('LIVE')}
                disabled={modeChanging || execMode.emergencyStop}
                title={execMode.emergencyStop ? 'Disengage emergency stop before changing mode' : 'Select LIVE — execution is prepared automatically before market open; the next valid signal places a real Zerodha order'}
                className={`px-4 py-1.5 text-xs font-bold transition-all disabled:cursor-not-allowed ${
                  execMode.selectedMode === 'LIVE'
                    ? 'bg-green-600/25 text-green-300'
                    : 'text-gray-400 hover:text-gray-200 hover:bg-gray-800 disabled:opacity-50'
                }`}
              >
                {modeChanging ? <Loader2 size={12} className="animate-spin inline mr-1" /> : null}
                LIVE
              </button>
            </div>

            {/* Execution Status badge — the primary operator-facing state */}
            <span className={`inline-flex items-center px-2 py-0.5 rounded text-[11px] font-bold border ${execToneClass(execStatus(execMode).tone)}`}>
              {execStatus(execMode).state}
            </span>
          </div>

          {/* Mode-switch rejection (LIVE→PAPER blocked while LIVE exposure is open) */}
          {modeError && (
            <div className="text-[11px] text-red-200 bg-red-500/10 border border-red-500/30 rounded px-2 py-1.5">
              <span className="font-bold">Mode change rejected.</span> {modeError}
            </div>
          )}
        </div>

        {/* Execution Status — the PRIMARY operator-facing state. Answers one question:
            can the next valid strategy signal place a real Zerodha order?
            Preparing / Ready / Blocked (+ Paper when simulated). */}
        <div className="bg-gray-900/60 border border-gray-700/50 rounded-lg p-3 flex flex-col gap-2">
          {(() => {
            const es = execStatus(execMode);
            return (
              <>
                <div className={`rounded-lg border px-3 py-2.5 flex flex-col gap-1.5 ${execToneClass(es.tone)}`}>
                  <div className="flex items-center justify-between gap-3">
                    <span className="uppercase tracking-widest text-[9px] opacity-70">Execution Status</span>
                    <span className={`text-sm font-extrabold ${execStateColor(es.tone)}`}>{es.state}</span>
                  </div>
                  <div className="text-[11px] leading-snug opacity-90">{es.detail}</div>
                  {es.blockers.length > 0 && (
                    <ul className="mt-0.5 pt-1 border-t border-current/20 flex flex-col gap-0.5">
                      {es.blockers.map((b, i) => (
                        <li key={i} className="text-[11px] flex gap-1.5">
                          <span className="opacity-60">•</span><span>{b}</span>
                        </li>
                      ))}
                    </ul>
                  )}
                </div>
                {execMode.status === 'LIVE_ACTIVE' ? (
                  <div className="flex gap-5 text-[10px]">
                    <div className="flex flex-col gap-0.5">
                      <span className="uppercase tracking-widest text-gray-600">Execution Status</span>
                      <span className="font-bold text-green-300">LIVE READY</span>
                    </div>
                    <div className="flex flex-col gap-0.5">
                      <span className="uppercase tracking-widest text-gray-600">Waiting For</span>
                      <span className="font-bold text-blue-300">Strategy Signal</span>
                    </div>
                  </div>
                ) : (
                  <div className="text-[10px] text-gray-500 flex flex-wrap gap-x-3 gap-y-0.5">
                    <span>Routing Authority: <span className={`font-bold ${execMode.selectedMode === 'LIVE' ? 'text-green-300' : 'text-amber-300'}`}>{execMode.selectedMode}</span></span>
                    <span className="text-gray-700">·</span>
                    <span>Ready to Execute: <span className="font-bold text-amber-300">NO</span></span>
                    {execMode.selectedMode === 'LIVE' && execMode.status && (
                      <span className="text-gray-600">— {execMode.status.replace(/_/g, ' ')}</span>
                    )}
                  </div>
                )}
              </>
            );
          })()}
        </div>

        {/* Preparation checklist */}
        {hasPrep && (
          <div className="flex flex-col gap-1">
            <div className="text-[9px] font-bold uppercase tracking-widest text-gray-500">Preparation (diagnostics)</div>
            <div className="flex flex-col gap-1">
              {execMode.preparation.map((step, i) => (
                <div key={i} className="flex items-start gap-2 text-[11px]">
                  <span className={`font-bold w-3 shrink-0 ${prepIconColor(step)}`}>{prepIcon(step)}</span>
                  <span className="text-gray-300">{step.message}</span>
                </div>
              ))}
            </div>
          </div>
        )}

        {/* Warnings / automatic recovery notice */}
        {hasWarnings && (
          <div className="bg-amber-500/10 border border-amber-500/20 rounded-lg px-3 py-2 flex flex-col gap-1">
            <div className="text-[9px] font-bold uppercase tracking-widest text-amber-400">Attention</div>
            {execMode.warnings.map((w, i) => (
              <div key={i} className="text-[11px] text-amber-200/80">{w}</div>
            ))}
          </div>
        )}

        {/* Emergency Stop — visually separated */}
        <div className="border-t border-gray-700/60 pt-3">
          {execMode.emergencyStop ? (
            <div className="flex flex-col gap-2">
              <div className="flex items-center gap-2 px-3 py-2 bg-red-600/20 border border-red-600/40 rounded-lg">
                <OctagonX size={16} className="text-red-400 shrink-0" />
                <span className="text-sm font-bold text-red-300">Emergency Stop Engaged</span>
              </div>
              <button
                onClick={() => setEmergencyStop(false)}
                disabled={emergencyChanging}
                className="flex items-center justify-center gap-2 px-4 py-2 bg-gray-700 hover:bg-gray-600 text-white text-sm font-bold rounded-lg transition-all disabled:opacity-50 disabled:cursor-not-allowed"
              >
                {emergencyChanging
                  ? <Loader2 size={14} className="animate-spin" />
                  : <ShieldAlert size={14} />}
                Resume LIVE
              </button>
            </div>
          ) : (
            <button
              onClick={() => setEmergencyStop(true)}
              disabled={emergencyChanging}
              className="flex items-center gap-2 px-3 py-1.5 bg-red-700/20 hover:bg-red-700/35 text-red-400 border border-red-700/40 text-xs font-bold rounded-lg transition-all disabled:opacity-50 disabled:cursor-not-allowed"
              title="Immediately halt all LIVE activity. The engine continues running in PAPER."
            >
              {emergencyChanging
                ? <Loader2 size={12} className="animate-spin" />
                : <OctagonX size={12} />}
              Emergency Stop
            </button>
          )}
        </div>
      </div>
    );
  };

  // ── Compact inline control (top command bar) ────────────────────────
  // Slim Start/Stop/Login action used in the consolidated header command bar.
  // Same start/stop/auth handlers as the full card — only the chrome differs.
  // Engine RUNTIME status (RUNNING/WARMING/HALTED/STOPPED) is shown by the
  // page status badge next to this control, so it is not duplicated here.
  if (compact) {
    return (
      <div className="flex flex-col items-end gap-2">
        <div className="flex items-center gap-2">
          {status.state === 'ERROR' && (
            <button onClick={() => setStatus({ state: 'IDLE', message: 'Stopped' })}
              className="px-3 py-1.5 bg-gray-700 hover:bg-gray-600 text-white rounded-lg text-xs font-bold transition-all">
              Reset
            </button>
          )}

          {isRunning ? (
            <button onClick={stopEngine} disabled={isProcessing}
              className="px-4 py-1.5 bg-gray-700 hover:bg-red-600/80 text-white rounded-lg text-sm font-bold transition-all flex items-center gap-2 disabled:opacity-50">
              <RefreshCw size={15} className={isProcessing ? 'animate-spin' : ''} />
              Stop Engine
            </button>
          ) : isAuth ? (
            // Expired-session card below carries the single "Login with Fyers"
            // CTA — render no duplicate button in the header row.
            null
          ) : (
            <button
              onClick={startEngine}
              disabled={isProcessing || isStarting || isLoading}
              title={
                isStarting || isProcessing ? 'Engine starting...' :
                isLoading ? undefined :
                'Engine can be started before market open'
              }
              className={`px-4 py-1.5 rounded-lg text-sm font-bold transition-all flex items-center gap-2 ${
                isProcessing || isStarting || isLoading
                  ? 'bg-gray-700 text-gray-500 cursor-not-allowed opacity-50'
                  : 'bg-blue-600 hover:bg-blue-500 text-white'
              }`}>
              {isStarting
                ? <><Loader2 size={15} className="animate-spin" /> Starting…</>
                : <><Play size={15} fill="currentColor" /> Start Engine</>}
            </button>
          )}
        </div>

        {/* Error detail */}
        {status.state === 'ERROR' && status.details && (
          <div className="text-xs text-red-300 text-right max-w-xs">{status.details}</div>
        )}

        {/* Fyers auth panel — drops below the bar only when login is required */}
        {isAuth && (
          <div className="flex flex-col gap-3 w-full max-w-md">
            <div className="flex flex-col gap-2 p-4 bg-orange-500/10 border border-orange-500/20 rounded-xl">
              <p className="text-sm text-orange-200/80">
                Your Fyers session expired. Click below to log in — it opens in a new tab. Come back here after and the engine will start automatically.
              </p>
              <div className="flex gap-2">
                <button onClick={openFyersLogin} disabled={waitingForCallback}
                  className={`flex-1 py-2.5 rounded-xl font-bold text-sm transition-all flex items-center justify-center gap-2 ${
                    waitingForCallback
                      ? 'bg-orange-800/50 text-orange-400 cursor-not-allowed'
                      : 'bg-orange-600 hover:bg-orange-500 text-white shadow-lg shadow-orange-900/30'
                  }`}>
                  {waitingForCallback
                    ? <><Loader2 size={15} className="animate-spin" /> Waiting for Fyers login…</>
                    : <><ExternalLink size={15} /> Login with Fyers</>}
                </button>
                <button onClick={() => setStatus({ state: 'IDLE', message: 'Stopped' })}
                  className="px-4 py-2.5 bg-gray-700 hover:bg-gray-600 text-white text-sm font-bold rounded-xl transition-colors">
                  Cancel
                </button>
              </div>
            </div>

            {authMsg && (
              <div className={`text-sm px-3 py-2 rounded-lg font-medium ${
                authMsg.type === 'success' ? 'bg-green-500/20 text-green-300' : 'bg-red-500/20 text-red-300'
              }`}>
                {authMsg.text}
              </div>
            )}

            <button onClick={() => setShowManualPaste(p => !p)}
              className="flex items-center gap-1.5 text-xs text-gray-500 hover:text-gray-300 transition-colors self-start">
              <Key size={12} />
              {showManualPaste ? 'Hide' : 'Paste token manually instead'}
              {showManualPaste ? <ChevronUp size={12} /> : <ChevronDown size={12} />}
            </button>

            {showManualPaste && (
              <div className="flex flex-col gap-2 p-3 bg-gray-900/60 border border-gray-700 rounded-xl">
                <p className="text-xs text-gray-400">
                  Go to <a href="https://myapi.fyers.in/" target="_blank" rel="noopener noreferrer"
                    className="text-blue-400 underline">myapi.fyers.in</a> → API → Token Generator → copy Access Token
                </p>
                <textarea value={manualToken} onChange={e => setManualToken(e.target.value)}
                  rows={3} placeholder="Paste Fyers access token here…"
                  className="w-full px-3 py-2 bg-gray-800 border border-gray-600 rounded-lg text-xs text-white placeholder-gray-500 font-mono focus:outline-none focus:border-blue-500 resize-none" />
                <button onClick={saveManualToken} disabled={manualSaving || !manualToken.trim()}
                  className={`py-2 rounded-lg font-bold text-sm transition-all flex items-center justify-center gap-2 ${
                    manualSaving || !manualToken.trim()
                      ? 'bg-gray-700 text-gray-500 cursor-not-allowed'
                      : 'bg-blue-600 hover:bg-blue-500 text-white'
                  }`}>
                  {manualSaving ? <><Loader2 size={14} className="animate-spin" /> Verifying…</> : 'Save & Start'}
                </button>
              </div>
            )}
          </div>
        )}

        {/* Execution Mode panel in compact mode — only when exec mode data is available */}
        {execMode && (
          <div className="w-full max-w-md">
            <ExecutionModePanel />
          </div>
        )}
      </div>
    );
  }

  return (
    <div className="flex flex-col gap-3">
      <div className={`p-4 rounded-2xl border backdrop-blur-md transition-all duration-500 ${borderCls}`}>

        {/* ── Status row ───────────────────────────────────────── */}
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-4">
            <div className={`p-3 rounded-xl ${iconCls}`}>
              {status.state === 'READY'   && <CheckCircle2 size={24} />}
              {status.state === 'ERROR'   && <AlertCircle size={24} />}
              {['LOADING', 'WARMING_UP', 'STARTING'].includes(status.state) && <Loader2 size={24} className="animate-spin" />}
              {isAuth                     && <ShieldCheck size={24} />}
              {status.state === 'IDLE'    && <Play size={24} />}
            </div>
            <div>
              <div className="text-lg font-bold text-white tracking-tight">{status.message}</div>
              {status.details && <div className="text-xs text-gray-400 uppercase tracking-widest mt-0.5">{status.details}</div>}
              <div className="mt-1">
                {/* Routing badge = SELECTED mode (the execution authority). LIVE shown
                    whenever the operator selected LIVE; the Execution Mode panel shows
                    whether LIVE is READY or BLOCKED. Display-only, not clickable. */}
                {status.executionMode === 'LIVE' ? (
                  <span className="inline-block px-1.5 py-0.5 text-[10px] font-bold tracking-widest uppercase rounded bg-red-500/20 text-red-400 border border-red-500/30">
                    ● LIVE
                  </span>
                ) : (
                  <span className="inline-block px-1.5 py-0.5 text-[10px] font-bold tracking-widest uppercase rounded bg-amber-500/15 text-amber-400 border border-amber-500/20">
                    PAPER
                  </span>
                )}
                <span className="ml-1.5 text-[10px] text-gray-500 uppercase tracking-widest">· Live Data</span>
              </div>
            </div>
          </div>

          <div className="flex gap-2">
            {status.state === 'ERROR' && (
              <button onClick={() => setStatus({ state: 'IDLE', message: 'Stopped' })}
                className="px-4 py-2 bg-gray-700 hover:bg-gray-600 text-white rounded-xl text-sm font-bold transition-all">
                Reset
              </button>
            )}

            {isRunning ? (
              <button onClick={stopEngine} disabled={isProcessing}
                className="px-6 py-2.5 bg-gray-700 hover:bg-red-600/80 text-white rounded-xl font-bold transition-all flex items-center gap-2 disabled:opacity-50">
                <RefreshCw size={18} className={isProcessing ? 'animate-spin' : ''} />
                Stop Engine
              </button>
            ) : isAuth ? null : (
              <button
                onClick={startEngine}
                disabled={isProcessing || isStarting || isLoading}
                title={
                  isStarting || isProcessing ? 'Engine starting...' :
                  isLoading ? undefined :
                  'Engine can be started before market open'
                }
                className={`px-6 py-2.5 rounded-xl font-bold shadow-lg transition-all flex items-center gap-2 ${
                  isProcessing || isStarting || isLoading
                    ? 'bg-gray-700 text-gray-500 cursor-not-allowed opacity-50'
                    : 'bg-blue-600 hover:bg-blue-500 text-white shadow-blue-900/20'
                }`}>
                {isStarting
                  ? <><Loader2 size={18} className="animate-spin" /> Starting…</>
                  : <><Play size={18} fill="currentColor" /> Start Engine</>}
              </button>
            )}
          </div>
        </div>

        {/* ── Fyers auth panel ─────────────────────────────────── */}
        {isAuth && (
          <div className="mt-4 flex flex-col gap-3">

            {/* Primary CTA */}
            <div className="flex flex-col gap-2 p-4 bg-orange-500/10 border border-orange-500/20 rounded-xl">
              <p className="text-sm text-orange-200/80">
                Your Fyers session expired. Click below to log in — it opens in a new tab. Come back here after and the engine will start automatically.
              </p>
              <div className="flex gap-2">
                <button onClick={openFyersLogin} disabled={waitingForCallback}
                  className={`flex-1 py-2.5 rounded-xl font-bold text-sm transition-all flex items-center justify-center gap-2 ${
                    waitingForCallback
                      ? 'bg-orange-800/50 text-orange-400 cursor-not-allowed'
                      : 'bg-orange-600 hover:bg-orange-500 text-white shadow-lg shadow-orange-900/30'
                  }`}>
                  {waitingForCallback
                    ? <><Loader2 size={15} className="animate-spin" /> Waiting for Fyers login…</>
                    : <><ExternalLink size={15} /> Login with Fyers</>}
                </button>
                <button onClick={() => setStatus({ state: 'IDLE', message: 'Stopped' })}
                  className="px-4 py-2.5 bg-gray-700 hover:bg-gray-600 text-white text-sm font-bold rounded-xl transition-colors">
                  Cancel
                </button>
              </div>
            </div>

            {/* Feedback message */}
            {authMsg && (
              <div className={`text-sm px-3 py-2 rounded-lg font-medium ${
                authMsg.type === 'success' ? 'bg-green-500/20 text-green-300' : 'bg-red-500/20 text-red-300'
              }`}>
                {authMsg.text}
              </div>
            )}

            {/* Manual token fallback (collapsed by default) */}
            <button onClick={() => setShowManualPaste(p => !p)}
              className="flex items-center gap-1.5 text-xs text-gray-500 hover:text-gray-300 transition-colors self-start">
              <Key size={12} />
              {showManualPaste ? 'Hide' : 'Paste token manually instead'}
              {showManualPaste ? <ChevronUp size={12} /> : <ChevronDown size={12} />}
            </button>

            {showManualPaste && (
              <div className="flex flex-col gap-2 p-3 bg-gray-900/60 border border-gray-700 rounded-xl">
                <p className="text-xs text-gray-400">
                  Go to <a href="https://myapi.fyers.in/" target="_blank" rel="noopener noreferrer"
                    className="text-blue-400 underline">myapi.fyers.in</a> → API → Token Generator → copy Access Token
                </p>
                <textarea value={manualToken} onChange={e => setManualToken(e.target.value)}
                  rows={3} placeholder="Paste Fyers access token here…"
                  className="w-full px-3 py-2 bg-gray-800 border border-gray-600 rounded-lg text-xs text-white placeholder-gray-500 font-mono focus:outline-none focus:border-blue-500 resize-none" />
                <button onClick={saveManualToken} disabled={manualSaving || !manualToken.trim()}
                  className={`py-2 rounded-lg font-bold text-sm transition-all flex items-center justify-center gap-2 ${
                    manualSaving || !manualToken.trim()
                      ? 'bg-gray-700 text-gray-500 cursor-not-allowed'
                      : 'bg-blue-600 hover:bg-blue-500 text-white'
                  }`}>
                  {manualSaving ? <><Loader2 size={14} className="animate-spin" /> Verifying…</> : 'Save & Start'}
                </button>
              </div>
            )}
          </div>
        )}

        {/* ── Execution Mode panel ─────────────────────────────── */}
        <ExecutionModePanel />
      </div>
    </div>
  );
};

export default StartupOrchestrator;
