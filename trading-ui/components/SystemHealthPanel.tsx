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
import { usePolling } from '@/hooks/usePolling';

interface AnchorRow {
  label: string;
  strike: number | null;
  open: number | null;
  openReliable: boolean | null;
  dayOpenSource: string | null;
  dayOpenConfirmed: boolean | null;
  dayOpenMismatch: boolean | null;
  dayOpenTimestamp: string | null;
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

interface Props { indexName?: string; pollMs?: number; }

const SystemHealthPanel: React.FC<Props> = ({ indexName = 'NIFTY', pollMs = 5000 }) => {
  const [health, setHealth] = useState<MarketDataHealth | null>(null);
  const [readiness, setReadiness] = useState<BrokerReadiness | null>(null);
  const [liveReadiness, setLiveReadiness] = useState<LiveReadiness | null>(null);
  const [healthError, setHealthError] = useState<string | null>(null);
  const [readinessError, setReadinessError] = useState<string | null>(null);
  const [lastFetch, setLastFetch] = useState<Date | null>(null);
  // Request LIVE modal (fail-closed control plane). Backend is the sole authority;
  // we never set LIVE mode optimistically and never persist approval to localStorage.
  const [showLiveModal, setShowLiveModal] = useState(false);
  const [livePhrase, setLivePhrase] = useState('');
  const [liveRequesting, setLiveRequesting] = useState(false);
  const [liveRequestResult, setLiveRequestResult] = useState<{ status?: string; code?: string; message?: string; blockers?: string[] } | null>(null);

  const LIVE_CONFIRM_PHRASE = 'I UNDERSTAND REAL ORDERS WILL BE PLACED';

  const submitLiveRequest = async () => {
    setLiveRequesting(true);
    setLiveRequestResult(null);
    try {
      const res = await fetch('/api/v1/strategy/request-live', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          index: indexName, requestedMode: 'LIVE',
          confirmationText: livePhrase, uiLiveApproved: true,
        }),
      });
      const json = await res.json();
      setLiveRequestResult(json);   // backend is source of truth — display only
    } catch (e) {
      setLiveRequestResult({ status: 'error', message: e instanceof Error ? e.message : 'request failed' });
    } finally {
      setLiveRequesting(false);
    }
    // Never switch UI mode optimistically — the badge re-reads backend on its poll.
  };

  usePolling(async (isCancelled) => {
      try {
        const res = await fetch(`/api/v1/market-data/health?index=${indexName}`);
        const json = await res.json();
        if (!isCancelled()) {
          if (res.ok && json?.data) { setHealth(json.data); setHealthError(null); }
          else { setHealthError(json?.detail || `HTTP ${res.status}`); }
        }
      } catch (e) {
        if (!isCancelled()) setHealthError(e instanceof Error ? e.message : 'fetch failed');
      }
      try {
        const res = await fetch(`/api/v1/broker/readiness?index=${indexName}`);
        const json = await res.json();
        if (!isCancelled()) {
          if (res.ok && json?.data) { setReadiness(json.data); setReadinessError(null); }
          else { setReadinessError(json?.detail || `HTTP ${res.status}`); }
        }
      } catch (e) {
        if (!isCancelled()) setReadinessError(e instanceof Error ? e.message : 'fetch failed');
      }
      // LIVE readiness (read-only; default NO-GO). Never mutates anything.
      try {
        const res = await fetch('/api/v1/live/readiness');
        const json = await res.json();
        if (!isCancelled() && res.ok && json?.data) setLiveReadiness(json.data);
      } catch { /* read-only; ignore */ }
      if (!isCancelled()) setLastFetch(new Date());
  }, pollMs, { deps: [indexName, pollMs] });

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

  // Execution eligibility
  const exec = (() => {
    const e = readiness?.executionEligibility;
    if (!e) return { text: 'UNKNOWN', tone: 'grey' as Tone, detail: '—' };
    const status = (e.status || '').toUpperCase();
    const tone: Tone = status === 'OK' ? 'ok' : status === 'BLOCKED' ? 'bad' : 'warn';
    return { text: `${e.executionMode || '—'} · ${status || 'UNKNOWN'}`, tone,
      detail: e.reason || (e.liveAllowed ? 'LIVE allowed' : 'LIVE not allowed') };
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

  // Merge warnings (de-duped, preserving order)
  const warnings: string[] = (() => {
    const out: string[] = [];
    const seen = new Set<string>();
    for (const w of [...(health?.warnings || []), ...(readiness?.warnings || [])]) {
      if (!seen.has(w)) { out.push(w); seen.add(w); }
    }
    return out;
  })();
  const subs = health?.subscriptions;
  const tickAges = health?.ticks?.tickAgeSecBySymbol || {};
  const anchorRows = health?.openAnchor?.perStrike || [];
  const tickFeedUnusableNote = tf?.usable === false && sessionOpen && !isHoliday;

  return (
    <div className="text-white space-y-6">
      {/* Header */}
      <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-2">
        <div>
          <h2 className="text-lg font-bold">System Health</h2>
          <p className="text-xs text-gray-400">
            Read-only observability for engine, WS feed, broker readiness, and open-anchor state.
            Polled every {Math.round(pollMs / 1000)}s. Independent of trading actions.
          </p>
        </div>
        <div className="text-[11px] text-gray-500">
          {lastFetch ? `last fetch ${lastFetch.toLocaleTimeString()}` : 'fetching…'}
          {healthError && <span className="ml-2 text-red-400">health: {healthError}</span>}
          {readinessError && <span className="ml-2 text-red-400">readiness: {readinessError}</span>}
        </div>
      </div>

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
        <StatusCard title="Execution"        badge={exec.text}   tone={exec.tone}   detail={exec.detail} />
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

      {/* Open Anchor section */}
      <section className="bg-gray-800 border border-gray-700 rounded-md p-4 overflow-x-auto">
        <h3 className="text-sm font-semibold mb-3">Open Anchor (per strike)</h3>
        <table className="w-full text-xs">
          <thead className="text-gray-400">
            <tr>
              {['label','strike','open','openReliable','dayOpenSource','dayOpenConfirmed','dayOpenMismatch','dayOpenTimestamp']
                .map((h) => <th key={h} className="text-left p-2 whitespace-nowrap">{h}</th>)}
            </tr>
          </thead>
          <tbody>
            {anchorRows.length === 0 && (
              <tr><td colSpan={8} className="p-3 text-center text-gray-500">No strike data yet.</td></tr>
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

      {/* LIVE Readiness — backend (GET /api/v1/live/readiness) is the single
          authority; default NO-GO. The Request LIVE button is disabled unless the
          backend reports strategyRunnerLiveAllowed (always false in prod today). */}
      <section className="bg-gray-800 border border-gray-700 rounded-md p-4">
        <div className="flex items-center justify-between mb-3">
          <h3 className="text-sm font-semibold">LIVE Readiness</h3>
          <div className="flex items-center gap-2">
            {liveReadiness?.liveReady ? (
              <span className="px-2 py-0.5 text-[11px] font-bold rounded bg-red-600/25 text-red-300 border border-red-600/40" title="Backend reports LIVE ready — execution still requires explicit approval">● LIVE READY</span>
            ) : (
              <span className="px-2 py-0.5 text-[11px] font-bold rounded bg-green-600/20 text-green-400 border border-green-600/30" title="LIVE execution is blocked by backend gates">🔒 LIVE BLOCKED</span>
            )}
            <button
              type="button"
              disabled={!liveReadiness?.strategyRunnerLiveAllowed}
              onClick={() => { setLivePhrase(''); setLiveRequestResult(null); setShowLiveModal(true); }}
              className={`px-2 py-0.5 text-[11px] font-bold rounded border ${
                liveReadiness?.strategyRunnerLiveAllowed
                  ? 'bg-red-600/20 text-red-300 border-red-600/40 hover:bg-red-600/30 cursor-pointer'
                  : 'bg-gray-700/40 text-gray-500 border-gray-600/40 cursor-not-allowed'
              }`}
              title={liveReadiness?.strategyRunnerLiveAllowed
                ? 'Request LIVE mode (backend re-evaluates readiness)'
                : 'Disabled — backend readiness is NO-GO'}
            >
              Request LIVE
            </button>
          </div>
        </div>
        {liveReadiness === null ? (
          <div className="text-xs text-gray-500">No readiness data.</div>
        ) : (
          <>
            <div className="grid grid-cols-2 sm:grid-cols-3 gap-x-4 gap-y-1">
              <KV k="strategyRunnerLiveAllowed" v={fmtBool(liveReadiness.strategyRunnerLiveAllowed)} />
              <KV k="manualCliAllowed" v={fmtBool(liveReadiness.manualCliAllowed)} />
              <KV k="capabilityImplemented" v={fmtBool(liveReadiness.capabilityImplemented)} />
              <KV k="operatorCapabilityEnabled" v={fmtBool(liveReadiness.operatorCapabilityEnabled)}
                  tone={liveReadiness.operatorCapabilityEnabled ? 'bad' : undefined} />
              <KV k="liveEnvEnabled" v={fmtBool(liveReadiness.liveEnvEnabled)} />
              <KV k="killSwitchEngaged" v={fmtBool(liveReadiness.killSwitchEngaged)} />
              <KV k="liveReady" v={fmtBool(liveReadiness.liveReady)} />
            </div>
            <div className="mt-3">
              <div className="text-[11px] text-gray-400 mb-1">Blockers ({liveReadiness.blockers?.length ?? 0})</div>
              {(liveReadiness.blockers?.length ?? 0) === 0 ? (
                <div className="text-xs text-gray-500">None.</div>
              ) : (
                <div className="flex flex-wrap gap-2">
                  {liveReadiness.blockers!.map((b) => <Badge key={b} text={b} tone="bad" />)}
                </div>
              )}
            </div>
            {(liveReadiness.warnings?.length ?? 0) > 0 && (
              <div className="mt-3">
                <div className="text-[11px] text-gray-400 mb-1">Warnings ({liveReadiness.warnings!.length})</div>
                <div className="flex flex-wrap gap-2">
                  {liveReadiness.warnings!.map((w) => <Badge key={w} text={w} tone="warn" />)}
                </div>
              </div>
            )}
          </>
        )}

        {/* Request LIVE modal — fail-closed. Backend re-evaluates readiness and is
            the sole authority; we never set LIVE optimistically or persist it. */}
        {showLiveModal && (
          <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60 p-4">
            <div className="bg-gray-900 border border-red-700/50 rounded-lg p-5 max-w-lg w-full max-h-[90vh] overflow-y-auto">
              <h3 className="text-base font-bold text-red-300 mb-1">⚠ Request LIVE Execution</h3>
              <p className="text-xs text-gray-400 mb-3">Backend re-evaluates readiness on submit and remains the sole authority. No order is placed by this request.</p>
              <div className="grid grid-cols-2 gap-x-4 gap-y-1 mb-3 text-[11px]">
                <KV k="targetMode" v="LIVE" />
                <KV k="executionMode (now)" v={liveReadiness?.executionMode ?? 'PAPER'} />
                <KV k="capabilityImplemented" v={fmtBool(liveReadiness?.capabilityImplemented)} />
                <KV k="killSwitchEngaged" v={fmtBool(liveReadiness?.killSwitchEngaged)} />
                <KV k="liveEnvEnabled" v={fmtBool(liveReadiness?.liveEnvEnabled)} />
                <KV k="strategyRunnerLiveAllowed" v={fmtBool(liveReadiness?.strategyRunnerLiveAllowed)} />
              </div>
              {(liveReadiness?.blockers?.length ?? 0) > 0 && (
                <div className="mb-3">
                  <div className="text-[11px] text-gray-400 mb-1">Blockers</div>
                  <div className="flex flex-wrap gap-2">{liveReadiness!.blockers!.map((b) => <Badge key={b} text={b} tone="bad" />)}</div>
                </div>
              )}
              <label className="block text-[11px] text-gray-400 mb-1">Type exactly: <span className="text-gray-200 font-mono">{LIVE_CONFIRM_PHRASE}</span></label>
              <input
                type="text" value={livePhrase} onChange={(e) => setLivePhrase(e.target.value)}
                className="w-full bg-gray-800 border border-gray-600 rounded px-2 py-1 text-sm text-white mb-3"
                placeholder="confirmation phrase" autoComplete="off"
              />
              {liveRequestResult && (
                <div className={`text-xs mb-3 ${liveRequestResult.status === 'success' ? 'text-green-400' : 'text-red-400'}`}>
                  {liveRequestResult.status?.toUpperCase()} {liveRequestResult.code ? `· ${liveRequestResult.code}` : ''} {liveRequestResult.message ? `· ${liveRequestResult.message}` : ''}
                  {(liveRequestResult.blockers?.length ?? 0) > 0 && (
                    <div className="mt-1 flex flex-wrap gap-1">{liveRequestResult.blockers!.map((b) => <Badge key={b} text={b} tone="bad" />)}</div>
                  )}
                </div>
              )}
              <div className="flex justify-end gap-2">
                <button type="button" onClick={() => setShowLiveModal(false)} className="px-3 py-1 text-xs rounded border border-gray-600 text-gray-300 hover:bg-gray-800">Cancel</button>
                <button
                  type="button"
                  disabled={liveRequesting || livePhrase !== LIVE_CONFIRM_PHRASE || !liveReadiness?.strategyRunnerLiveAllowed}
                  onClick={submitLiveRequest}
                  className={`px-3 py-1 text-xs font-bold rounded border ${
                    !liveRequesting && livePhrase === LIVE_CONFIRM_PHRASE && liveReadiness?.strategyRunnerLiveAllowed
                      ? 'bg-red-600/30 text-red-200 border-red-600/50 hover:bg-red-600/40 cursor-pointer'
                      : 'bg-gray-700/40 text-gray-500 border-gray-600/40 cursor-not-allowed'
                  }`}
                >
                  {liveRequesting ? 'Requesting…' : 'Submit Request'}
                </button>
              </div>
            </div>
          </div>
        )}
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
