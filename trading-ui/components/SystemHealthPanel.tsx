'use client';

/**
 * System Health Panel — read-only observability surface.
 *
 * Polls /api/v1/market-data/health and /api/v1/broker/readiness every 5s.
 * No mutations, no trading actions; safe to render anywhere. Tolerates either
 * endpoint failing (renders inline error and keeps the other section live).
 *
 * Note: `ws.connected=true` does NOT imply usable — `tickFeed.usable` is the
 * separate truth-of-feed signal and is rendered as its own card/row.
 */

import React, { useState } from 'react';
import { useMarketHealth, useMarketHealthError } from '@/providers/MarketProvider';
import { useExecutionMode } from '@/providers/StrategyProvider';
import { useReadiness } from '@/providers/ValidationProvider';
import { adoptReconciliationOrder, resolveReconciliation, adoptManualRoundTrip } from '@/services/validation';
import BrokerAuthCapabilities from '@/components/BrokerAuthCapabilities';
import SystemDiagnostics from '@/components/SystemDiagnostics';

interface FirstTick { ltp: number | null; at: string | null; }
interface AnchorRow {
  label: string;
  strike: number | null;
  open: number | null;
  openReliable: boolean | null;
  dayOpenSource: string | null;
  dayOpenConfirmed: boolean | null;
  dayOpenMismatch: boolean | null;
  dayOpenTimestamp: string | null;
  ceFirstTick?: FirstTick | null;
  peFirstTick?: FirstTick | null;
  persisted?: boolean | null;
}
// LIVE-26 — read-only view of the LIVE-25 MarketOpenEntryService state.
interface MoeDecision { outcome: string; detail: string; entryPrice: number | null; at: string | null; }
interface MoeStrikeRow {
  label: string;
  strike: number | null;
  state: string; // WAITING_START | WAITING_CE | WAITING_PE | WAITING_CE_PE | READY | COMPLETED | TIMEOUT | BLOCKED_TIME_EXIT | INVALID_START_TIME
  ceFirstTick: FirstTick | null;
  peFirstTick: FirstTick | null;
  decision: MoeDecision | null;
}
interface MoeSide {
  side: string;
  enabled: boolean;
  configuredStartTime: string | null;
  deadline: string | null;
  perStrike: MoeStrikeRow[];
}
interface MarketOpenEntry { enabled: boolean; waitSec: number; sides: MoeSide[]; }
// GET /api/v1/live/execution-mode — execution orchestrator state (routing authority).
interface ExecModeState {
  selectedMode?: string;
  status?: string;
  reason?: string | null;
  emergencyStop?: boolean;
}
interface MarketDataHealth {
  index?: string;
  engineRunning?: boolean;
  overallStatus?: string;
  marketCalendar?: { isSessionOpen?: boolean; isHoliday?: boolean };
  ws?: {
    connected?: boolean;
    usable?: boolean | null;
    lastConnectAt?: string | null;
    lastDisconnectAt?: string | null;
    lastError?: string | null;
    subscribedCount?: number;
    reconnectCount?: number;
    lastReconnectAt?: string | null;
    lastReconnectReason?: string | null;
  };
  tickFeed?: {
    usable?: boolean;
    worstTickAgeSec?: number | null;
    allSymbolsStale?: boolean;
    subscribedStaleSymbols?: string[];
  };
  subscriptions?: {
    expectedSymbols?: string[];
    subscribedSymbols?: string[];
    missingSymbols?: string[];
    duplicateSymbols?: string[];
  };
  ticks?: {
    staleSymbols?: string[];
    tickAgeSecBySymbol?: Record<string, number | null>;
    worstTickAgeSec?: number | null;
  };
  history?: {
    lastFetchAt?: string | null;
    lastSuccessAt?: string | null;
    lastError?: string | null;
    rateLimitCount?: number;
    rateLimitExhaustedCount?: number;
  };
  candles?: {
    barIndex?: number | null;
    lastBarTs?: string | null;
    lastDataReceivedAt?: string | null;
    dataFreshSec?: number | null;
  };
  openAnchor?: { perStrike?: AnchorRow[] };
  marketOpenEntry?: MarketOpenEntry | null;
  readiness?: {
    marketDataArmed?: boolean;
    strategyWarmingUp?: boolean;
    strategyWarmupReady?: boolean;
    readyForNormalSignals?: boolean;
    readyForIgnoreLogic?: boolean;
    marketSessionOpen?: boolean;
    marketHoliday?: boolean;
    note?: string;
  };
  warnings?: string[];
}
interface BrokerReadiness {
  index?: string;
  overallStatus?: string;
  auth?: {
    tokenPresent?: boolean;
    tokenValid?: string;
    tokenFile?: string;
    tokenExpiry?: string;
    lastValidatedAt?: string | null;
    lastValidationError?: string | null;
  };
  marketDataPermission?: { quotes?: string; websocket?: string; lastError?: string | null };
  executionEligibility?: { executionMode?: string; liveAllowed?: boolean; status?: string; reason?: string };
  symbolMaster?: { fyersMasterPresent?: boolean; masterPath?: string; status?: string; validateEndpoint?: string };
  config?: Record<string, unknown>;
  warnings?: string[];
}

// Read-only LIVE readiness (GET /api/v1/live/readiness). Default NO-GO.
interface LiveReadiness {
  liveReady?: boolean;
  strategyRunnerLiveAllowed?: boolean;
  manualCliAllowed?: boolean;
  killSwitchEngaged?: boolean;
  capabilityImplemented?: boolean;
  operatorCapabilityEnabled?: boolean;
  liveEnvEnabled?: boolean;
  executionMode?: string;
  blockers?: string[];
  warnings?: string[];
  evidence?: Record<string, unknown>;
}

type Tone = 'ok' | 'warn' | 'bad' | 'grey' | 'info';
const toneClass = (t: Tone) => ({
  ok:   'bg-green-500/15 text-green-300 border-green-500/30',
  warn: 'bg-amber-500/15 text-amber-300 border-amber-500/30',
  bad:  'bg-red-500/15 text-red-300 border-red-500/30',
  grey: 'bg-gray-600/15 text-gray-300 border-gray-600/30',
  info: 'bg-blue-500/15 text-blue-300 border-blue-500/30',
}[t]);

function Badge({ text, tone }: { text: string; tone: Tone }) {
  return (
    <span className={`inline-flex items-center px-2 py-0.5 rounded text-[11px] font-semibold border ${toneClass(tone)}`}>
      {text}
    </span>
  );
}

function StatusCard({ title, badge, tone, detail, foot }: {
  title: string; badge: string; tone: Tone; detail?: string; foot?: string;
}) {
  return (
    <div className="bg-gray-900 border border-gray-700 rounded-md p-3 flex flex-col gap-1.5 min-h-[88px]">
      <div className="flex items-start justify-between gap-2">
        <div className="text-[11px] uppercase tracking-wide text-gray-500">{title}</div>
        <Badge text={badge} tone={tone} />
      </div>
      {detail && <div className="text-xs text-gray-300 leading-snug">{detail}</div>}
      {foot && <div className="text-[10px] text-gray-500 mt-auto">{foot}</div>}
    </div>
  );
}

const fmtIso = (iso?: string | null): string => {
  if (!iso) return '—';
  try {
    const d = new Date(iso);
    if (isNaN(d.getTime())) return iso;
    return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
  } catch {
    return iso;
  }
};
const fmtAge = (sec?: number | null): string =>
  sec == null ? '—' : (sec > 3600 ? `${Math.round(sec / 60)}m` : `${Math.round(sec)}s`);

// pollMs is gone: the providers own every interval now (UI_ARCHITECTURE §3).
interface Props { indexName?: string; }

const SystemHealthPanel: React.FC<Props> = ({ indexName = 'NIFTY' }) => {
  // Phase 3/4: this panel polled four endpoints itself — market-data/health,
  // broker/readiness, live/readiness and live/execution-mode — three of which were
  // already owned elsewhere. It now DERIVES all four from the providers (no local
  // mirror state). Read-only throughout; never affects trading behavior. Every
  // poll is subscriber-gated, so they run only while this Validation-surface panel
  // is mounted — exactly as before.
  const health = useMarketHealth() as MarketDataHealth | null;
  const healthError = useMarketHealthError();
  const {
    brokerReadiness,
    brokerReadinessError: readinessError,
    liveReadiness: liveRdy,
    lastFetch,
  } = useReadiness();
  const readiness = brokerReadiness as unknown as BrokerReadiness | null;
  const liveReadiness = liveRdy as unknown as LiveReadiness | null;
  const execMode = useExecutionMode() as unknown as ExecModeState | null;

  // Operator "Reconcile & Recover" — the ONLY on-demand recovery action. It calls the
  // backend convergence endpoint (POST /api/v1/live/reconciliation/resolve?recover=true);
  // the frontend NEVER computes reconciliation. It shows progress and the final
  // CLEAN/BLOCKED verdict + explicit reason straight from the response. The block can only
  // lift because broker truth converged server-side — this button cannot force it.
  const [recovering, setRecovering] = useState(false);
  const [adopting, setAdopting] = useState<string | null>(null);
  const [recoverResult, setRecoverResult] = useState<
    { clean: boolean; reason?: string; blockingReasons?: string[];
      cancelledOrders?: string[]; adoptedOrders?: string[];
      adoptSkipped?: { brokerOrderId?: string | null; reason?: string }[];
      mismatches?: { type?: string; brokerOrderId?: string | null; brokerSymbol?: string | null;
                     reason?: string; recommendedAction?: string; adoptable?: boolean }[];
      manualProposals?: { brokerSymbol?: string; brokerOrderIds?: string[]; realizedPnl?: number;
                          direction?: string; qty?: number;
                          legs?: { brokerOrderId?: string; side?: string; qty?: number;
                                   price?: number; time?: string }[] }[];
    } | null>(null);
  // 4b — a flat, unattributable broker round-trip awaiting ONE operator confirmation.
  // Nothing is recorded until the operator confirms; the server re-verifies flatness.
  const [manualLabel, setManualLabel] = useState<Record<string, string>>({});
  const [confirmingManual, setConfirmingManual] = useState<string | null>(null);
  const runReconcileRecover = async () => {
    if (recovering) return;
    setRecovering(true);
    setRecoverResult(null);
    try {
      const res = await resolveReconciliation(indexName);
      const json = await res.json();
      const d = (json?.data ?? {}) as {
        clean?: boolean; reason?: string; blockingReasons?: string[];
        cancelledOrders?: string[]; adoptedOrders?: string[];
        adoptSkipped?: { brokerOrderId?: string | null; reason?: string }[];
        mismatches?: { type?: string; brokerOrderId?: string | null; brokerSymbol?: string | null;
                       reason?: string; recommendedAction?: string; adoptable?: boolean }[];
        manualProposals?: { brokerSymbol?: string; brokerOrderIds?: string[]; realizedPnl?: number;
                            direction?: string; qty?: number;
                            legs?: { brokerOrderId?: string; side?: string; qty?: number;
                                     price?: number; time?: string }[] }[] };
      setRecoverResult({ clean: d.clean === true, reason: d.reason, blockingReasons: d.blockingReasons,
        cancelledOrders: d.cancelledOrders, adoptedOrders: d.adoptedOrders,
        adoptSkipped: d.adoptSkipped, mismatches: d.mismatches,
        manualProposals: d.manualProposals });
    } catch {
      setRecoverResult({ clean: false, reason: 'REQUEST_FAILED' });
    } finally {
      setRecovering(false);
    }
  };
  // Stage 3B — operator-gated per-order adoption of an unknown manual broker order,
  // then refresh the panel from a fresh recover so the operator sees the new state.
  const runAdoptOrder = async (brokerOrderId?: string | null) => {
    if (!brokerOrderId || adopting) return;
    setAdopting(brokerOrderId);
    try {
      await adoptReconciliationOrder(brokerOrderId, indexName);
    } catch {
      /* the refresh below surfaces the resulting state */
    } finally {
      setAdopting(null);
      await runReconcileRecover();
    }
  };
  // 4b — operator confirms ONE proposed manual round-trip. It is booked to the MANUAL
  // book only; the strategy book is never touched. The server refuses anything that is
  // not exactly flat, so confirming cannot record a naked leg away.
  const runConfirmManual = async (sym?: string, ids?: string[]) => {
    if (!sym || !ids?.length || confirmingManual) return;
    setConfirmingManual(sym);
    try {
      await adoptManualRoundTrip(sym, ids, manualLabel[sym]?.trim() || null, indexName);
    } catch {
      /* the refresh below surfaces the resulting state */
    } finally {
      setConfirmingManual(null);
      await runReconcileRecover();
    }
  };

  // ── Derived statuses for the 8 top-level cards ───────────────────────────
  const sessionOpen = !!health?.marketCalendar?.isSessionOpen;
  const isHoliday = !!health?.marketCalendar?.isHoliday;

  // Engine
  const engine = (() => {
    if (!health) return { text: 'UNKNOWN', tone: 'grey' as Tone, detail: 'No data yet' };
    const overall = (health.overallStatus || '').toUpperCase();
    if (!health.engineRunning) return { text: 'NOT RUNNING', tone: 'grey' as Tone, detail: 'Engine not started' };
    if (overall === 'OK') return { text: 'OK', tone: 'ok' as Tone, detail: 'Running' };
    if (overall === 'BLOCKED') return { text: 'BLOCKED', tone: 'bad' as Tone, detail: 'History rate-limit exhausted' };
    if (overall === 'STALE') return { text: 'STALE', tone: 'warn' as Tone, detail: 'Data/ticks stale' };
    if (overall === 'DEGRADED') return { text: 'DEGRADED', tone: 'warn' as Tone, detail: 'Subs/WS degraded' };
    return { text: overall || 'UNKNOWN', tone: 'grey' as Tone, detail: '' };
  })();

  // Tick Feed (authoritative — independent of ws.connected)
  const tf = health?.tickFeed;
  const tick = (() => {
    if (!health) return { text: 'UNKNOWN', tone: 'grey' as Tone, detail: '—' };
    if (!sessionOpen && !isHoliday) return { text: 'CLOSED', tone: 'info' as Tone, detail: 'Market closed' };
    if (isHoliday) return { text: 'HOLIDAY', tone: 'info' as Tone, detail: 'Market holiday' };
    if (tf?.usable === false) {
      const stale = tf?.subscribedStaleSymbols?.length ?? 0;
      return { text: 'UNUSABLE', tone: 'bad' as Tone,
        detail: `Live LTP/P&L/fill prices may be stale (${stale} stale)` };
    }
    if (tf?.allSymbolsStale) return { text: 'ALL STALE', tone: 'bad' as Tone, detail: 'All subscribed symbols stale' };
    if (tf?.usable === true) return { text: 'OK', tone: 'ok' as Tone, detail: `worst ${fmtAge(tf?.worstTickAgeSec)}` };
    return { text: 'UNKNOWN', tone: 'grey' as Tone, detail: '—' };
  })();

  // WebSocket — connected and usable are SEPARATE truths
  const ws = (() => {
    if (!health?.ws) return { text: 'UNKNOWN', tone: 'grey' as Tone, detail: '—' };
    const c = !!health.ws.connected;
    const u = health.ws.usable;
    if (c && u === true) return { text: 'CONNECTED · USABLE', tone: 'ok' as Tone,
      detail: `subs ${health.ws.subscribedCount ?? 0} · reconnects ${health.ws.reconnectCount ?? 0}` };
    if (c && u === false) return { text: 'CONNECTED · NOT USABLE', tone: 'warn' as Tone,
      detail: `lastError: ${health.ws.lastError || 'unknown'}` };
    if (c) return { text: 'CONNECTED', tone: 'info' as Tone, detail: `subs ${health.ws.subscribedCount ?? 0}` };
    return { text: 'DISCONNECTED', tone: 'bad' as Tone,
      detail: `lastError: ${health.ws.lastError || '—'}` };
  })();

  // Broker Auth
  const auth = (() => {
    const a = readiness?.auth;
    if (!a) return { text: 'UNKNOWN', tone: 'grey' as Tone, detail: '—' };
    if (!a.tokenPresent) return { text: 'NO TOKEN', tone: 'bad' as Tone, detail: 'Fyers token missing' };
    if ((a.tokenValid || '').toUpperCase() === 'VALID') return { text: 'VALID', tone: 'ok' as Tone,
      detail: `lastValidated ${fmtIso(a.lastValidatedAt)}` };
    if ((a.tokenValid || '').toUpperCase() === 'INVALID') return { text: 'INVALID', tone: 'bad' as Tone,
      detail: a.lastValidationError || 'token validation failed' };
    return { text: a.tokenValid || 'UNKNOWN', tone: 'warn' as Tone, detail: '—' };
  })();

  // Execution — LIVE-26: selected mode + routing (execution orchestrator, the
  // routing authority) + LIVE readiness verdict + derived entry gate.
  // Presentation only — no new logic.
  const exec = (() => {
    if (!execMode) return { text: 'UNKNOWN', tone: 'grey' as Tone, detail: '—', foot: undefined as string | undefined };
    const selected = (execMode.selectedMode || '—').toUpperCase();
    const liveReady = liveReadiness?.liveReady === true;
    // Entry gate: emergency stop blocks everything; LIVE routing needs the
    // backend LIVE-readiness verdict; PAPER routing is open otherwise.
    const gateBlocked = execMode.emergencyStop === true || (selected === 'LIVE' && !liveReady);
    const gateWhy = execMode.emergencyStop === true ? 'emergency stop'
      : selected === 'LIVE' && !liveReady ? (liveReadiness?.blockers?.[0] || 'LIVE not ready')
      : null;
    const tone: Tone = gateBlocked ? 'bad' : selected === 'LIVE' ? 'warn' : 'ok';
    return {
      text: `${selected} · GATE ${gateBlocked ? 'BLOCKED' : 'OPEN'}`,
      tone,
      detail: `routing ${selected} · liveReady ${liveReady ? 'YES' : 'NO'}${gateWhy ? ` · ${gateWhy}` : ''}`,
      foot: execMode.reason || undefined,
    };
  })();

  // Symbol master
  const sm = (() => {
    const m = readiness?.symbolMaster;
    if (!m) return { text: 'UNKNOWN', tone: 'grey' as Tone, detail: '—' };
    const tone: Tone = m.status === 'PRESENT' ? 'ok' : 'bad';
    return { text: m.status || 'UNKNOWN', tone, detail: m.fyersMasterPresent ? 'Loaded' : 'Not found' };
  })();

  // History fetch
  const hist = (() => {
    const h = health?.history;
    if (!h) return { text: 'UNKNOWN', tone: 'grey' as Tone, detail: '—' };
    if ((h.rateLimitExhaustedCount ?? 0) > 0) return { text: 'EXHAUSTED', tone: 'bad' as Tone,
      detail: `429×${h.rateLimitCount ?? 0} (exhausted ${h.rateLimitExhaustedCount})` };
    if ((h.rateLimitCount ?? 0) > 0) return { text: 'RATE-LIMITED', tone: 'warn' as Tone,
      detail: `429×${h.rateLimitCount}` };
    if (h.lastError) return { text: 'ERROR', tone: 'warn' as Tone, detail: h.lastError.slice(0, 60) };
    return { text: 'OK', tone: 'ok' as Tone, detail: `last ${fmtIso(h.lastSuccessAt)}` };
  })();

  // Open anchor (aggregate)
  const anchor = (() => {
    const rows = health?.openAnchor?.perStrike;
    if (!rows || rows.length === 0) return { text: 'UNKNOWN', tone: 'grey' as Tone, detail: '—' };
    const mism = rows.filter((r) => r.dayOpenMismatch).length;
    const pending = rows.filter((r) => !r.dayOpenConfirmed).length;
    if (mism > 0) return { text: 'MISMATCH', tone: 'bad' as Tone, detail: `${mism} strike(s) with anchor mismatch` };
    if (pending === rows.length) return { text: 'PENDING', tone: 'grey' as Tone, detail: 'No anchor confirmed yet' };
    if (pending > 0) return { text: 'PARTIAL', tone: 'warn' as Tone, detail: `${pending}/${rows.length} pending` };
    return { text: 'CONFIRMED', tone: 'ok' as Tone, detail: `${rows.length}/${rows.length} confirmed` };
  })();

  // ── Phase B4 — split readiness cards (read-only) ──
  // Source: backend /api/v1/market-data/health → readiness {…}. Fields are optional:
  // a backend that has not yet been restarted with B4 simply omits readiness, in which
  // case these cards fall back to a neutral UNKNOWN state instead of crashing.
  const rd = health?.readiness;
  const dataArmed = (() => {
    if (!health) return { text: 'UNKNOWN', tone: 'grey' as Tone, detail: '—' };
    if (rd?.marketDataArmed === undefined) return { text: 'UNKNOWN', tone: 'grey' as Tone, detail: 'backend pre-B4' };
    return rd.marketDataArmed
      ? { text: 'YES', tone: 'ok' as Tone, detail: 'WS subscribed · tick path live' }
      : { text: 'NO', tone: 'bad' as Tone, detail: 'WS not subscribed — tick path paused' };
  })();
  const warmup = (() => {
    if (!health) return { text: 'UNKNOWN', tone: 'grey' as Tone, detail: '—' };
    if (rd?.strategyWarmupReady === undefined && rd?.strategyWarmingUp === undefined)
      return { text: 'UNKNOWN', tone: 'grey' as Tone, detail: 'backend pre-B4' };
    if (rd?.strategyWarmupReady) return { text: 'READY', tone: 'ok' as Tone, detail: 'Indicators seeded' };
    if (rd?.strategyWarmingUp) return { text: 'WARMING', tone: 'warn' as Tone, detail: 'Backfill running' };
    return { text: 'NOT READY', tone: 'grey' as Tone, detail: 'Awaiting warmup' };
  })();
  const normalSignals = (() => {
    if (!health) return { text: 'UNKNOWN', tone: 'grey' as Tone, detail: '—' };
    if (rd?.readyForNormalSignals === undefined)
      return { text: 'UNKNOWN', tone: 'grey' as Tone, detail: 'backend pre-B4' };
    if (rd.readyForNormalSignals) return { text: 'READY', tone: 'ok' as Tone, detail: 'Live ticks + warmed' };
    if (rd.strategyWarmingUp) return { text: 'WAITING', tone: 'warn' as Tone, detail: 'Strategy still warming up' };
    if (!rd.marketDataArmed) return { text: 'NOT READY', tone: 'bad' as Tone, detail: 'Market data not armed' };
    return { text: 'NOT READY', tone: 'grey' as Tone, detail: 'Warmup pending' };
  })();
  const ignoreLogic = (() => {
    if (!health) return { text: 'UNKNOWN', tone: 'grey' as Tone, detail: '—' };
    if (rd?.readyForIgnoreLogic === undefined)
      return { text: 'UNKNOWN', tone: 'grey' as Tone, detail: 'backend pre-B4' };
    if (rd.marketHoliday) return { text: 'HOLIDAY', tone: 'info' as Tone, detail: 'Market closed (holiday)' };
    if (rd.readyForIgnoreLogic) return { text: 'ELIGIBLE', tone: 'ok' as Tone,
      detail: 'Per-strike risk gates still evaluated at tick time' };
    if (!rd.marketDataArmed) return { text: 'WAITING', tone: 'warn' as Tone, detail: 'Market data not armed' };
    if (!rd.marketSessionOpen) return { text: 'CLOSED', tone: 'info' as Tone, detail: 'Outside session' };
    return { text: 'WAITING', tone: 'warn' as Tone, detail: 'Awaiting tick / risk gates' };
  })();

  // Merge warnings (de-duped, preserving order). Phase 3: liveReadiness.warnings are
  // folded in here so the signal survives the removal of the duplicated LIVE Readiness
  // gate block below (they used to render inside that section).
  const warnings: string[] = (() => {
    const out: string[] = [];
    const seen = new Set<string>();
    for (const w of [...(health?.warnings || []), ...(readiness?.warnings || []), ...(liveReadiness?.warnings || [])]) {
      if (!seen.has(w)) { out.push(w); seen.add(w); }
    }
    return out;
  })();
  const subs = health?.subscriptions;
  const tickAges = health?.ticks?.tickAgeSecBySymbol || {};
  const anchorRows = health?.openAnchor?.perStrike || [];
  const moe = health?.marketOpenEntry;
  const tickFeedUnusableNote = tf?.usable === false && sessionOpen && !isHoliday;

  return (
    <div className="text-white space-y-6">
      {/* Header */}
      <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-2">
        <div>
          <h2 className="text-lg font-bold">System Health</h2>
          <p className="text-xs text-gray-400">
            Read-only observability for engine, WS feed, broker readiness, and open-anchor state.
            Polled every 5s by the Validation + Market providers. Independent of trading actions.
          </p>
        </div>
        <div className="text-[11px] text-gray-500">
          {lastFetch ? `last fetch ${lastFetch.toLocaleTimeString()}` : 'fetching…'}
          {healthError && <span className="ml-2 text-red-400">health: {healthError}</span>}
          {readinessError && <span className="ml-2 text-red-400">readiness: {readinessError}</span>}
        </div>
      </div>

      {/* System Diagnostics — consolidated read-only status board (presentation only) */}
      <SystemDiagnostics indexName={indexName} />

      {/* Top-level status cards */}
      <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
        <StatusCard title="Engine"           badge={engine.text} tone={engine.tone} detail={engine.detail} />
        <StatusCard title="Tick Feed"        badge={tick.text}   tone={tick.tone}   detail={tick.detail} />
        <StatusCard title="WebSocket"        badge={ws.text}     tone={ws.tone}     detail={ws.detail} />
        <StatusCard title="Market Data Armed" badge={dataArmed.text}  tone={dataArmed.tone}  detail={dataArmed.detail} />
        <StatusCard title="Strategy Warmup"   badge={warmup.text}     tone={warmup.tone}     detail={warmup.detail} />
        <StatusCard title="Normal Signals"    badge={normalSignals.text} tone={normalSignals.tone} detail={normalSignals.detail} />
        <StatusCard title="Ignore Logic"      badge={ignoreLogic.text}   tone={ignoreLogic.tone}   detail={ignoreLogic.detail} />
        <StatusCard title="Broker Auth"      badge={auth.text}   tone={auth.tone}   detail={auth.detail} />
        <StatusCard title="Execution"        badge={exec.text}   tone={exec.tone}   detail={exec.detail} foot={exec.foot} />
        <StatusCard title="Symbol Master"    badge={sm.text}     tone={sm.tone}     detail={sm.detail} />
        <StatusCard title="History Fetch"    badge={hist.text}   tone={hist.tone}   detail={hist.detail} />
        <StatusCard title="Open Anchor"      badge={anchor.text} tone={anchor.tone} detail={anchor.detail} />
      </div>

      {/* Tick-feed honest message */}
      {tickFeedUnusableNote && (
        <div className="rounded-md border border-red-500/40 bg-red-500/10 px-3 py-2 text-xs text-red-300">
          Tick feed is not usable. Live LTP, PAPER fill price, Book price, QTP/manual price,
          and floating P&L may be stale.
        </div>
      )}

      {/* Phase B4 — wording note: when market data is armed but warmup is pending,
          explain that ignore-logic may run while normal signals wait. */}
      {rd?.marketDataArmed === true && rd?.strategyWarmupReady === false && (
        <div className="rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-200">
          Market data is armed (WS subscribed, tick path live, 09:15 OPEN capture active).
          Strategy is still warming up — normal indicator-based signal entries wait until
          backfill completes. Ignore Logic / timed entries may still fire when their per-strike
          tick + risk gates pass.
        </div>
      )}

      {/* Market Data Health detail */}
      <section className="bg-gray-800 border border-gray-700 rounded-md p-4">
        <h3 className="text-sm font-semibold mb-3">Market Data Health</h3>
        <div className="grid grid-cols-2 md:grid-cols-3 gap-3 text-xs">
          <KV k="engineRunning" v={fmtBool(health?.engineRunning)} />
          <KV k="overallStatus" v={health?.overallStatus} />
          <KV k="market session" v={isHoliday ? 'HOLIDAY' : sessionOpen ? 'OPEN' : 'CLOSED'} />
          <KV k="ws.connected" v={fmtBool(health?.ws?.connected)} />
          <KV k="ws.usable" v={fmtBool(health?.ws?.usable)} tone={health?.ws?.usable === false ? 'bad' : undefined} />
          <KV k="ws.lastError" v={health?.ws?.lastError ?? '—'} />
          <KV k="ws.reconnectCount" v={String(health?.ws?.reconnectCount ?? 0)} />
          <KV k="ws.lastReconnectAt" v={fmtIso(health?.ws?.lastReconnectAt)} />
          <KV k="ws.lastReconnectReason" v={health?.ws?.lastReconnectReason ?? '—'} />
          <KV k="tickFeed.usable" v={fmtBool(tf?.usable)} tone={tf?.usable === false ? 'bad' : undefined} />
          <KV k="tickFeed.worstTickAgeSec" v={tf?.worstTickAgeSec == null ? '—' : `${tf?.worstTickAgeSec}s`} />
          <KV k="tickFeed.allSymbolsStale" v={fmtBool(tf?.allSymbolsStale)} />
          <KV k="stale subscribed count" v={String(tf?.subscribedStaleSymbols?.length ?? 0)} />
        </div>
      </section>

      {/* Subscription section */}
      <section className="bg-gray-800 border border-gray-700 rounded-md p-4">
        <h3 className="text-sm font-semibold mb-3">Subscriptions</h3>
        <div className="grid grid-cols-2 md:grid-cols-4 gap-3 text-xs mb-3">
          <KV k="expected" v={String(subs?.expectedSymbols?.length ?? 0)} />
          <KV k="subscribed" v={String(subs?.subscribedSymbols?.length ?? 0)} />
          <KV k="missing" v={String(subs?.missingSymbols?.length ?? 0)}
              tone={(subs?.missingSymbols?.length ?? 0) > 0 ? 'bad' : undefined} />
          <KV k="duplicate" v={String(subs?.duplicateSymbols?.length ?? 0)}
              tone={(subs?.duplicateSymbols?.length ?? 0) > 0 ? 'bad' : undefined} />
        </div>
        <SymbolList title="missingSymbols" tone="bad" syms={subs?.missingSymbols} />
        <SymbolList title="duplicateSymbols" tone="bad" syms={subs?.duplicateSymbols} />
        <SymbolList title="staleSymbols (any)" tone="warn" syms={health?.ticks?.staleSymbols} />
      </section>

      {/* Candle + History section */}
      <section className="bg-gray-800 border border-gray-700 rounded-md p-4">
        <h3 className="text-sm font-semibold mb-3">Candle / History</h3>
        <div className="grid grid-cols-2 md:grid-cols-3 gap-3 text-xs">
          <KV k="candles.barIndex" v={String(health?.candles?.barIndex ?? '—')} />
          <KV k="candles.lastBarTs" v={fmtIso(health?.candles?.lastBarTs)} />
          <KV k="candles.lastDataReceivedAt" v={fmtIso(health?.candles?.lastDataReceivedAt)} />
          <KV k="candles.dataFreshSec" v={health?.candles?.dataFreshSec == null ? '—' : `${health?.candles?.dataFreshSec}s`} />
          <KV k="history.lastFetchAt" v={fmtIso(health?.history?.lastFetchAt)} />
          <KV k="history.lastSuccessAt" v={fmtIso(health?.history?.lastSuccessAt)} />
          <KV k="history.lastError" v={health?.history?.lastError ?? '—'} />
          <KV k="history.rateLimitCount" v={String(health?.history?.rateLimitCount ?? 0)}
              tone={(health?.history?.rateLimitCount ?? 0) > 0 ? 'warn' : undefined} />
          <KV k="history.rateLimitExhaustedCount" v={String(health?.history?.rateLimitExhaustedCount ?? 0)}
              tone={(health?.history?.rateLimitExhaustedCount ?? 0) > 0 ? 'bad' : undefined} />
        </div>
      </section>

      {/* Market Open Entry section — LIVE-26 read-only view of MarketOpenEntryService
          (LIVE-25). Timing/decision facts come from the backend verbatim. */}
      <section className="bg-gray-800 border border-gray-700 rounded-md p-4 overflow-x-auto">
        <div className="flex items-center justify-between mb-3">
          <h3 className="text-sm font-semibold">Market Open Entry</h3>
          <div className="flex items-center gap-2">
            {(moe?.sides || []).map((s) => (
              <Badge key={s.side}
                     text={`${s.side} ${s.enabled ? `ARMED @ ${s.configuredStartTime || '—'}` : 'OFF'}`}
                     tone={s.enabled ? 'info' : 'grey'} />
            ))}
            {!moe && <Badge text="NO DATA" tone="grey" />}
          </div>
        </div>
        {!moe?.enabled ? (
          <div className="text-xs text-gray-500">
            {moe ? 'Market-open (ignore-logic) entry is not enabled for any side.' : 'No data yet.'}
          </div>
        ) : (
          <table className="w-full text-xs">
            <thead className="text-gray-400">
              <tr>
                {['side','strike','state','start','deadline','CE first tick','PE first tick','decision / reason']
                  .map((h) => <th key={h} className="text-left p-2 whitespace-nowrap">{h}</th>)}
              </tr>
            </thead>
            <tbody>
              {moe.sides.filter((s) => s.enabled).flatMap((s) =>
                (s.perStrike.length === 0
                  ? [(
                    <tr key={`${s.side}-empty`} className="border-t border-gray-700/60">
                      <td className="p-2 text-gray-300">{s.side}</td>
                      <td colSpan={7} className="p-2 text-gray-500">No strike data yet (engine not running).</td>
                    </tr>
                  )]
                  : s.perStrike.map((r) => (
                    <tr key={`${s.side}-${r.label}`} className="border-t border-gray-700/60">
                      <td className="p-2 text-gray-300">{s.side} · {r.label}</td>
                      <td className="p-2 text-gray-300">{r.strike ?? '—'}</td>
                      <td className="p-2"><Badge text={r.state} tone={moeStateTone(r.state)} /></td>
                      <td className="p-2 text-gray-300">{s.configuredStartTime ?? '—'}</td>
                      <td className="p-2 text-gray-300">{fmtIso(s.deadline)}</td>
                      <td className="p-2 text-gray-300">{fmtFirstTick(r.ceFirstTick)}</td>
                      <td className="p-2 text-gray-300">{fmtFirstTick(r.peFirstTick)}</td>
                      <td className="p-2 text-gray-400">
                        {r.decision
                          ? <>
                              <span className="font-semibold text-gray-300">{r.decision.outcome}</span>
                              {r.decision.entryPrice != null && ` @ ${r.decision.entryPrice.toFixed(2)}`}
                              {r.decision.at && ` (${fmtIso(r.decision.at)})`}
                              <div className="text-[10px] text-gray-500">{r.decision.detail}</div>
                            </>
                          : '—'}
                      </td>
                    </tr>
                  )))
              )}
            </tbody>
          </table>
        )}
        {moe?.enabled && (
          <div className="mt-2 text-[10px] text-gray-500">
            Bounded wait: {moe.waitSec}s after start time; expires loudly (one-shot per strike per session).
          </div>
        )}
      </section>

      {/* Open Anchor section */}
      <section className="bg-gray-800 border border-gray-700 rounded-md p-4 overflow-x-auto">
        <h3 className="text-sm font-semibold mb-3">Open Anchor (per strike)</h3>
        <table className="w-full text-xs">
          <thead className="text-gray-400">
            <tr>
              {['label','strike','open','openReliable','dayOpenSource','dayOpenConfirmed','dayOpenMismatch','dayOpenTimestamp','CE first tick','PE first tick','persisted']
                .map((h) => <th key={h} className="text-left p-2 whitespace-nowrap">{h}</th>)}
            </tr>
          </thead>
          <tbody>
            {anchorRows.length === 0 && (
              <tr><td colSpan={11} className="p-3 text-center text-gray-500">No strike data yet.</td></tr>
            )}
            {anchorRows.map((r) => {
              const rowTone: Tone = r.dayOpenMismatch ? 'bad' :
                                    r.dayOpenConfirmed && r.openReliable ? 'ok' :
                                    !r.dayOpenConfirmed ? 'warn' : 'grey';
              return (
                <tr key={r.label} className="border-t border-gray-700/60">
                  <td className="p-2 text-gray-300">{r.label}</td>
                  <td className="p-2 text-gray-300">{r.strike ?? '—'}</td>
                  <td className="p-2 text-gray-300">{r.open == null ? '—' : r.open.toFixed(2)}</td>
                  <td className="p-2"><Badge text={fmtBool(r.openReliable)} tone={r.openReliable ? 'ok' : 'grey'} /></td>
                  <td className="p-2 text-gray-300">{r.dayOpenSource ?? '—'}</td>
                  <td className="p-2"><Badge text={fmtBool(r.dayOpenConfirmed)} tone={r.dayOpenConfirmed ? 'ok' : 'warn'} /></td>
                  <td className="p-2"><Badge text={fmtBool(r.dayOpenMismatch)} tone={r.dayOpenMismatch ? 'bad' : 'ok'} /></td>
                  <td className="p-2 text-gray-300">{fmtIso(r.dayOpenTimestamp)}</td>
                  <td className="p-2 text-gray-300">{fmtFirstTick(r.ceFirstTick)}</td>
                  <td className="p-2 text-gray-300">{fmtFirstTick(r.peFirstTick)}</td>
                  <td className="p-2">
                    {r.persisted == null
                      ? <span className="text-gray-500">—</span>
                      : <Badge text={r.persisted ? 'Yes' : 'No'} tone={r.persisted ? 'ok' : 'warn'} />}
                  </td>
                  <td className="p-2 hidden">{/* row tone marker; helps tone be exported via classNames if needed */}{rowTone}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
        {Object.keys(tickAges).length > 0 && (
          <div className="mt-3 text-[11px] text-gray-500">
            tickAgeSecBySymbol entries: {Object.keys(tickAges).length}
          </div>
        )}
      </section>

      {/* Broker Readiness section */}
      <section className="bg-gray-800 border border-gray-700 rounded-md p-4">
        <h3 className="text-sm font-semibold mb-3">Broker Readiness</h3>
        {/* LIVE-17 — capability-based broker authentication (single authority via
            /auth/status brokerCapabilities). Login-only can never read as ready. */}
        <div className="mb-3">
          <BrokerAuthCapabilities />
        </div>
        {/* Phase 3: the 5 LIVE-readiness evidence chips (Broker Connected / Token Valid /
            Instrument Master / Static IP / Order Placement Ready) were REMOVED here —
            they duplicated the Broker Routing deployment checklist (the single LIVE
            readiness gate). The raw /api/v1/broker/readiness KV evidence below stays;
            it is lower-level diagnostic detail, not the gate verdict. */}
        <div className="grid grid-cols-2 md:grid-cols-3 gap-3 text-xs">
          <KV k="overallStatus" v={readiness?.overallStatus} />
          <KV k="tokenPresent" v={fmtBool(readiness?.auth?.tokenPresent)} />
          <KV k="tokenValid" v={readiness?.auth?.tokenValid}
              tone={(readiness?.auth?.tokenValid || '').toUpperCase() === 'INVALID' ? 'bad' : undefined} />
          <KV k="tokenExpiry" v={readiness?.auth?.tokenExpiry ?? '—'} />
          <KV k="lastValidatedAt" v={fmtIso(readiness?.auth?.lastValidatedAt)} />
          <KV k="lastValidationError" v={readiness?.auth?.lastValidationError ?? '—'} />
          <KV k="marketData.quotes" v={readiness?.marketDataPermission?.quotes} />
          <KV k="marketData.websocket" v={readiness?.marketDataPermission?.websocket} />
          <KV k="executionMode" v={readiness?.executionEligibility?.executionMode} />
          <KV k="liveAllowed" v={fmtBool(readiness?.executionEligibility?.liveAllowed)} />
          <KV k="execution.status" v={readiness?.executionEligibility?.status}
              tone={(readiness?.executionEligibility?.status || '').toUpperCase() === 'BLOCKED' ? 'bad' : undefined} />
          <KV k="execution.reason" v={readiness?.executionEligibility?.reason ?? '—'} />
          <KV k="symbolMaster.status" v={readiness?.symbolMaster?.status}
              tone={(readiness?.symbolMaster?.status || '').toUpperCase() === 'MISSING' ? 'bad' : undefined} />
          <KV k="symbolMaster.path" v={readiness?.symbolMaster?.masterPath ?? '—'} />
        </div>
        {readiness?.config && (
          <div className="mt-3 text-[11px] text-gray-500">
            config keys: {Object.keys(readiness.config).join(', ') || '—'}
          </div>
        )}

      </section>

      {/* Reconciliation & Recovery — Phase 3.
          The duplicated LIVE-readiness verdict badge, the strategyRunnerLiveAllowed/…
          KV grid, and the blockers list that used to live here were REMOVED: Settings →
          Broker Routing is the single LIVE readiness gate (verdict + 11-row checklist +
          remediation), and SystemDiagnostics carries the aggregated evidence row. What
          stays is the UNIQUE recovery action — the app's only reconciliation recovery
          surface. After a MANUAL Zerodha close it converges TradeKit to fresh broker
          truth and unblocks entries ONLY IF broker truth agrees; it can never force a
          block open. liveReadiness.warnings are folded into the merged Warnings below. */}
      <section className="bg-gray-800 border border-gray-700 rounded-md p-4">
        <h3 className="text-sm font-semibold mb-2">Reconciliation &amp; Recovery</h3>
        <div className="mb-3 text-[11px] text-blue-300">
          ⓘ LIVE readiness verdict &amp; checklist live in Settings → Broker Routing.
        </div>
        {/* Operator on-demand recovery. After a MANUAL Zerodha close, this converges
            TradeKit to fresh broker truth and unblocks entries ONLY IF broker truth
            agrees. It cannot force a block open — the verdict is the backend's. */}
        <div className="pt-1">
          <div>
              <div className="flex items-center justify-between gap-3">
                <div>
                  <div className="text-xs font-semibold text-gray-200">Reconcile &amp; Recover</div>
                  <div className="text-[10px] text-gray-500 leading-snug max-w-md">
                    Converge to fresh broker truth after a manual close. Resolves a
                    broker-flat orphan and unblocks entries only if broker truth agrees —
                    never forces the block open.
                  </div>
                </div>
                <button
                  onClick={runReconcileRecover}
                  disabled={recovering}
                  className={`px-3 py-1.5 text-xs font-bold rounded-md border transition-colors whitespace-nowrap ${
                    recovering
                      ? 'bg-gray-700 text-gray-400 border-gray-600 cursor-not-allowed'
                      : 'bg-blue-600/20 text-blue-300 border-blue-600/40 hover:bg-blue-600/30'
                  }`}
                >
                  {recovering ? 'Reconciling…' : 'Reconcile & Recover'}
                </button>
              </div>
              {recoverResult && (
                <div className={`mt-2 text-[11px] rounded border px-2 py-1.5 ${
                  recoverResult.clean
                    ? 'bg-green-600/10 text-green-300 border-green-600/30'
                    : 'bg-red-600/10 text-red-300 border-red-600/30'
                }`}>
                  <span className="font-bold">{recoverResult.clean ? '✓ CLEAN — entries unblocked' : '✗ BLOCKED'}</span>
                  {!recoverResult.clean && (recoverResult.reason || (recoverResult.blockingReasons?.length ?? 0) > 0) && (
                    <span className="text-gray-400"> · {recoverResult.reason}
                      {(recoverResult.blockingReasons?.length ?? 0) > 0
                        ? ` [${recoverResult.blockingReasons!.join(', ')}]` : ''}</span>
                  )}
                  {(recoverResult.cancelledOrders?.length ?? 0) > 0 && (
                    <div className="mt-1 text-gray-400">
                      Cancelled {recoverResult.cancelledOrders!.length} working order
                      {recoverResult.cancelledOrders!.length > 1 ? 's' : ''}: {recoverResult.cancelledOrders!.join(', ')}
                    </div>
                  )}
                  {/* 3b — manual broker orders the recover auto-adopted this pass. */}
                  {(recoverResult.adoptedOrders?.length ?? 0) > 0 && (
                    <div className="mt-1 text-green-300">
                      Adopted {recoverResult.adoptedOrders!.length} manual broker order
                      {recoverResult.adoptedOrders!.length > 1 ? 's' : ''}: {recoverResult.adoptedOrders!.join(', ')}
                    </div>
                  )}
                  {/* 3b — orders the recover could NOT safely adopt (stay unresolved). */}
                  {(recoverResult.adoptSkipped?.length ?? 0) > 0 && (
                    <div className="mt-1 text-amber-300">
                      Unresolved {recoverResult.adoptSkipped!.length} order
                      {recoverResult.adoptSkipped!.length > 1 ? 's' : ''}: {recoverResult.adoptSkipped!
                        .map((s) => `${s.brokerOrderId ?? '?'} (${s.reason ?? 'skipped'})`).join(', ')}
                    </div>
                  )}
                  {/* 4b — flat, unattributable broker round-trips: the operator's OWN
                      trades, executed outside TradeKit. ONE confirmation each books them
                      to the MANUAL book (never the strategy book) and re-reconciles.
                      A group with net exposure is never proposed — it stays blocked. */}
                  {(recoverResult.manualProposals?.length ?? 0) > 0 && (
                    <div className="mt-2 rounded border border-amber-500/40 bg-amber-500/5 p-2">
                      <div className="text-[11px] font-bold text-amber-300">
                        Unrecognised broker activity — confirm to clear
                      </div>
                      <div className="text-[10px] text-gray-400 leading-snug mt-0.5">
                        These orders net flat and belong to no strategy trade, so they look
                        like your own manual trading at the broker. Confirming records them
                        in the Manual book only — strategy P&amp;L is never touched.
                      </div>
                      {recoverResult.manualProposals!.map((p) => {
                        const sym = p.brokerSymbol ?? '';
                        const busy = confirmingManual === sym;
                        return (
                          <div key={sym} className="mt-2 border-t border-amber-500/20 pt-2">
                            <div className="font-mono text-[11px] text-gray-200">{sym}</div>
                            <table className="mt-1 text-[10px] font-mono text-gray-300">
                              <tbody>
                                {(p.legs ?? []).map((l) => (
                                  <tr key={l.brokerOrderId}>
                                    <td className={`pr-3 font-bold ${
                                      l.side === 'SELL' ? 'text-red-300' : 'text-green-300'}`}>{l.side}</td>
                                    <td className="pr-3">{l.qty}</td>
                                    <td className="pr-3">@ {l.price}</td>
                                    <td className="text-gray-500">{l.time}</td>
                                  </tr>
                                ))}
                              </tbody>
                            </table>
                            <div className="mt-1 text-[10px]">
                              <span className="text-gray-400">Net: </span>
                              <span className="font-bold text-gray-200">FLAT</span>
                              <span className="text-gray-400"> · Realised: </span>
                              <span className={`font-bold ${
                                (p.realizedPnl ?? 0) < 0 ? 'text-red-300' : 'text-green-300'}`}>
                                ₹{(p.realizedPnl ?? 0).toFixed(2)}
                              </span>
                            </div>
                            <div className="mt-1.5 flex items-center gap-2">
                              <input
                                type="text"
                                value={manualLabel[sym] ?? ''}
                                onChange={(e) => setManualLabel((m) => ({ ...m, [sym]: e.target.value }))}
                                placeholder="Label (optional) — e.g. hedge, misclick"
                                className="flex-1 min-w-0 bg-gray-900 border border-gray-600 rounded px-2 py-1
                                           text-[10px] text-gray-200 placeholder-gray-600"
                              />
                              <button
                                onClick={() => runConfirmManual(sym, p.brokerOrderIds)}
                                disabled={busy || recovering}
                                className={`px-2.5 py-1 text-[10px] font-bold rounded border whitespace-nowrap ${
                                  busy || recovering
                                    ? 'bg-gray-700 text-gray-400 border-gray-600 cursor-not-allowed'
                                    : 'bg-amber-600/20 text-amber-200 border-amber-600/40 hover:bg-amber-600/30'
                                }`}
                              >
                                {busy ? 'Recording…' : 'Confirm — my trade'}
                              </button>
                            </div>
                          </div>
                        );
                      })}
                    </div>
                  )}
                  {/* Stage 3A — actionable per-order detail: WHY it is still blocked. */}
                  {(recoverResult.mismatches?.length ?? 0) > 0 && (
                    <ul className="mt-1.5 space-y-1">
                      {recoverResult.mismatches!.map((m, i) => (
                        <li key={m.brokerOrderId ?? i} className="text-gray-300">
                          <span className="font-semibold">{m.type}</span>
                          {m.brokerSymbol ? ` · ${m.brokerSymbol}` : ''}
                          {m.brokerOrderId ? ` · order ${m.brokerOrderId}` : ''}
                          {m.recommendedAction ? <span className="text-gray-500"> — {m.recommendedAction}</span> : null}
                          {m.adoptable && m.brokerOrderId ? (
                            <button
                              onClick={() => runAdoptOrder(m.brokerOrderId)}
                              disabled={adopting !== null || recovering}
                              className="ml-2 px-1.5 py-0.5 rounded border border-amber-500/40 text-amber-300 hover:bg-amber-500/10 disabled:opacity-50"
                            >{adopting === m.brokerOrderId ? 'Adopting…' : 'Adopt'}</button>
                          ) : null}
                        </li>
                      ))}
                    </ul>
                  )}
                </div>
              )}
            </div>
          </div>
      </section>

      {/* Warnings (merged) */}
      <section className="bg-gray-800 border border-gray-700 rounded-md p-4">
        <h3 className="text-sm font-semibold mb-3">Warnings</h3>
        {warnings.length === 0 ? (
          <div className="text-xs text-gray-500">No warnings.</div>
        ) : (
          <div className="flex flex-wrap gap-2">
            {warnings.map((w) => (
              <Badge key={w} text={w} tone={warningTone(w)} />
            ))}
          </div>
        )}
      </section>
    </div>
  );
};

function KV({ k, v, tone }: { k: string; v?: string | null; tone?: Tone }) {
  return (
    <div className="bg-gray-900 border border-gray-700 rounded p-2">
      <div className="text-[10px] uppercase tracking-wide text-gray-500">{k}</div>
      <div className={`text-xs font-medium ${
        tone === 'bad' ? 'text-red-300' : tone === 'warn' ? 'text-amber-300' : tone === 'ok' ? 'text-green-300' : 'text-gray-200'
      }`}>{v == null || v === '' ? '—' : v}</div>
    </div>
  );
}

function SymbolList({ title, syms, tone }: { title: string; syms?: string[]; tone: Tone }) {
  if (!syms || syms.length === 0) return null;
  return (
    <div className="mt-2">
      <div className="text-[11px] text-gray-400 mb-1">{title} ({syms.length}):</div>
      <div className="flex flex-wrap gap-1.5">
        {syms.map((s) => <span key={s} className={`px-1.5 py-0.5 rounded text-[10px] font-mono border ${toneClass(tone)}`}>{s}</span>)}
      </div>
    </div>
  );
}

function fmtBool(b?: boolean | null): string {
  if (b === true) return 'true';
  if (b === false) return 'false';
  return '—';
}

function fmtFirstTick(t?: FirstTick | null): string {
  if (!t || t.ltp == null) return '—';
  const at = t.at ? ` @ ${new Date(t.at).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })}` : '';
  return `${t.ltp.toFixed(2)}${at}`;
}

function moeStateTone(state: string): Tone {
  if (state === 'COMPLETED' || state === 'READY') return 'ok';
  if (state === 'TIMEOUT' || state === 'BLOCKED_TIME_EXIT' || state === 'INVALID_START_TIME') return 'bad';
  if (state.startsWith('WAITING_CE') || state.startsWith('WAITING_PE')) return 'warn';
  if (state === 'WAITING_START') return 'info';
  return 'grey';
}

function warningTone(w: string): Tone {
  const upper = w.toUpperCase();
  if (upper.includes('CLOSED') || upper.includes('HOLIDAY')) return 'info';
  if (upper.includes('ANCHOR_PENDING') || upper.includes('PARTIAL')) return 'warn';
  if (upper.includes('UNUSABLE') || upper.includes('ALL_SYMBOLS_STALE') ||
      upper.includes('ERROR') || upper.includes('MISSING') ||
      upper.includes('BLOCKED') || upper.includes('NOT_RUNNING')) return 'bad';
  return 'warn';
}

export default SystemHealthPanel;
