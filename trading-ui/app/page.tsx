'use client'

import { Suspense, useState, useRef, useEffect } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import { useIsMobile } from "@/hooks/useIsMobile";
import { useAuth } from "@/providers/AuthProvider";
import { useMarketHealth, useRefreshQuotes, useSelectedIndex } from "@/providers/MarketProvider";
import { useMtmSummary, useStrategyStatus } from "@/providers/StrategyProvider";
import { useMtmProtection } from "@/hooks/useMtmProtection";
import { IndexSelector } from "@/components/ui/IndexSelector";
import MainLayout from "@/components/layout/MainLayout";
import HeaderTabs, { type DashboardView } from "@/components/layout/HeaderTabs";
import StrikePricesTable from "@/components/StrikePricesTable";
import OngoingTradesTable from "@/components/OngoingTradesTable";
import AccountSummary from "@/components/AccountSummary";
import ValidationDashboard from '@/components/ValidationDashboard';
import SystemHealthPanel from '@/components/SystemHealthPanel';
import MobileTradingDashboard from "@/components/MobileTradingDashboard";
import TradingChart from "@/components/TradingChart";
import StartupOrchestrator from '@/components/StartupOrchestrator';
import QtpPanel from '@/components/QtpPanel';
import { squareOffAll as apiSquareOffAll } from '@/services/strategy';
import AiIntelView from '@/components/ai-intel/AiIntelView';

interface MtmScopedProtection {
  enabled: boolean;
  highestMtm: number;
  activeStop: number | null;
  halted: boolean;
  haltReason: string | null;
  haltTime: string | null;
  lastTriggerReason: string | null;
  lastTriggerTime: string | null;
  lastSquareoffStatus: string;
  lastSquareoffError: string | null;
}

interface MtmSavedConfig {
  enabled: boolean;
  mtmTarget: number | null;
  trailTrigger: number | null;
  trailJump: number | null;
  mtmSl: number | null;
}

interface MtmSummaryData {
  index: string;
  date: string;
  executionMode: string;
  strategy: {
    realized: number;
    floating: number;
    total: number;
    activeCount: number;
    priceReliable: boolean;
    protection: MtmScopedProtection;
    savedConfig: MtmSavedConfig;
  };
  manual: {
    realized: number;
    floating: number;
    total: number;
    activeCount: number;
    closedCount: number;
    storage: string;
    restartSafe: boolean;
    priceReliable: boolean;
    protection: MtmScopedProtection;
    savedConfig: MtmSavedConfig;
  };
  account: {
    realized: number;
    floating: number;
    totalMtm: number;
    priceReliable: boolean;
    protection: MtmScopedProtection;
    savedConfig: MtmSavedConfig;
  };
  warnings: string[];
}

interface StrategyStatusShape {
  engineRunning?: boolean; isWarmingUp?: boolean; marketOpen?: boolean;
  invariant_breach?: boolean; activeTrades?: number;
  lastDataReceivedAt?: string | null;
  // Backend-authoritative execution mode (default PAPER). LIVE is gate-blocked;
  // the badge reads this — the UI never infers or selects LIVE locally.
  executionMode?: string;
  // Capital/day-P&L slice consumed by AccountSummary (SPEC-5 Change B).
  account?: {
    initialCapital?: number; totalPnl?: number; currentCapital?: number;
    historicalPnl?: string[];
  };
  daily?: { realizedPnl?: number; floatingPnl?: number };
  config?: { timeframe_minutes?: number };
}

function formatLastData(isoString: string | null | undefined): string {
  if (!isoString) return 'Waiting...';
  const d = new Date(isoString);
  const diffMin = Math.floor((Date.now() - d.getTime()) / 60000);
  const time = d.toLocaleTimeString('en-IN', { hour12: false });
  return diffMin >= 10 ? `${time} (${diffMin}m ago)` : time;
}

/**
 * useSearchParams() forces this subtree to be client-rendered; without a Suspense
 * boundary Next refuses to prerender the route at build time. The boundary is the
 * whole page because the view param decides which tree renders.
 */
export default function Home() {
  return (
    <Suspense fallback={null}>
      <HomeInner />
    </Suspense>
  );
}

function HomeInner() {
  // Dashboard view is URL-derived, not local state. `?view=charts|ai|validation`
  // on `/`, absent = dashboard. This is what lets HeaderTabs render the same tab
  // strip on /trades and /backtest — the tabs are plain links, so they mean the
  // same thing from every route, and a view is now bookmarkable.
  //
  // Deriving (rather than mirroring into useState) removes a whole class of
  // desync: there is no second copy of the truth to fall out of step with the URL.
  const router = useRouter();
  const searchParams = useSearchParams();
  const rawView = searchParams.get('view');
  const activeTab: DashboardView =
    rawView === 'charts' || rawView === 'ai' || rawView === 'validation' ? rawView : 'dashboard';
  const goToValidation = () => router.push('/?view=validation');

  // Mount the mobile tree OR the desktop tree — never both. Previously both were
  // rendered and one was hidden with CSS, so every polling component ran twice.
  // null until mounted (no viewport on the server): render neither tree.
  const isMobile = useIsMobile();
  // QTP popup — implementation extracted to QtpPanel (Phase C, audit #13). The
  // page owns only the open flag and the click-time anchor position; QtpPanel
  // stays mounted so selections/lots persist across close/open (as before).
  const [showQTPPopup, setShowQTPPopup] = useState(false);
  const [qtpOpenPos, setQtpOpenPos] = useState({ x: 0, y: 0 });
  // Phase D (audit #17): the ACCOUNT MTM pill always shows the P0 facts (value,
  // peak, stop, ON/OFF, HALTED); the config form (Target/Trigger/Jump/SL +
  // SAVE/RESET) is P3 configuration — one click away behind the ⚙ toggle.
  const [showAccountMtmConfig, setShowAccountMtmConfig] = useState(false);
  const [mounted, setMounted] = useState(false);

  useEffect(() => {
    setMounted(true);
  }, []);

  // Phase 3: cross-navigation from the Broker Routing readiness gate's Reconciliation
  // blocker → the Validation tab's Reconcile & Recover action. The settings modal
  // (owned by MainLayout) dispatches `tk:open-validation`; here we switch to the
  // Validation tab. Now a router push rather than a setState, so the URL and the
  // rendered view can never disagree. Desktop-only surface — the mobile tree has
  // no tab system.
  useEffect(() => {
    const open = () => router.push('/?view=validation');
    window.addEventListener('tk:open-validation', open);
    return () => window.removeEventListener('tk:open-validation', open);
  }, [router]);

  // Phase 3: the selected index is a Market fact, owned by MarketProvider — not by
  // this page (Law 3). The providers key their polls off the same value, so status,
  // MTM and trades all follow the selector from one place.
  const { selectedIndex, setSelectedIndex } = useSelectedIndex();
  // Ref kept for the mutation handlers below, which read the index at call time.
  const selectedIndexRef = useRef('NIFTY');
  useEffect(() => { selectedIndexRef.current = selectedIndex; }, [selectedIndex]);


  const [isRefreshingMarketData, setIsRefreshingMarketData] = useState(false);

  // Phase 3: connection comes from AuthProvider (the single /auth/status poller).
  const { connected } = useAuth();

  // (HDFC Sky OAuth callback handler removed 2026-06-11 — broker retired.
  //  Zerodha's request_token is handled server-side at /auth/zerodha/callback,
  //  which forwards only an opaque ?zerodha_callback= id to this page.)

  // P0 chips (Phase 6): tick-feed + market-open-entry state from the single
  // market-data/health poller (MarketProvider). Read-only display.
  const marketHealth = useMarketHealth() as {
    tickFeed?: { usable?: boolean };
    marketOpenEntry?: { enabled?: boolean } | null;
  } | null;
  const tickUsable: boolean | null = marketHealth?.tickFeed?.usable ?? null;
  const moeEnabled = marketHealth?.marketOpenEntry?.enabled === true;

  // Phase 3: MTM comes from StrategyProvider (the single /mtm/summary poller).
  // `refreshMtmSummary` stays as the out-of-band refresh after a save/reset — the
  // same contract the child panels already depend on.
  const { mtm: mtmSummaryRaw, refreshMtm: refreshMtmSummary } = useMtmSummary();
  const mtmSummary = mtmSummaryRaw as unknown as MtmSummaryData | null;

  // ── Square Off All ──────────────────────────────────────────────────────
  // Flattens open positions without stopping the engine. Strategy-only is opt-in;
  // the default is everything, matching what "Square Off All" says on the button.
  const [squaringOff, setSquaringOff] = useState(false);
  const [strategyOnlySquareOff, setStrategyOnlySquareOff] = useState(false);
  const [squareOffMsg, setSquareOffMsg] = useState<{ tone: 'ok' | 'warn' | 'err'; text: string } | null>(null);

  const strategyActive = mtmSummary?.strategy.activeCount ?? 0;
  const manualActive = mtmSummary?.manual.activeCount ?? 0;
  const squareOffCount = strategyOnlySquareOff ? strategyActive : strategyActive + manualActive;
  const isLiveMode = (mtmSummary?.executionMode || '').toUpperCase() === 'LIVE';

  const handleSquareOffAll = async () => {
    if (squaringOff) return;
    const scope = strategyOnlySquareOff ? 'STRATEGY' : 'ALL';
    // Native confirm() is the house pattern for destructive engine actions
    // (engine stop, timeframe restart). The count and the mode are both stated
    // because in LIVE this places real broker exit orders.
    const detail = strategyOnlySquareOff
      ? `${strategyActive} open strategy position(s). Manual/QTP positions stay OPEN.`
      : `${strategyActive} strategy + ${manualActive} manual/QTP position(s).`;
    const warning = isLiveMode
      ? '\n\nLIVE: this places REAL broker exit orders. Closes are booked from fills.'
      : '\n\nPAPER: simulated close, no broker order.';
    if (!confirm(`Square off ${selectedIndex} — ${detail}${warning}\n\nThe engine keeps running. Continue?`)) return;

    setSquaringOff(true);
    setSquareOffMsg(null);
    try {
      const res = await apiSquareOffAll({ index: selectedIndex, scope });
      const json = await res.json().catch(() => null);
      if (!res.ok) {
        setSquareOffMsg({ tone: 'err', text: json?.detail || `Square off failed (HTTP ${res.status}).` });
      } else if (json?.status === 'partial') {
        // Partial failure is surfaced, never swallowed — some positions are still open.
        setSquareOffMsg({ tone: 'warn', text: json.message });
      } else {
        const d = json?.data;
        const submitted = d?.resultSemantics === 'EXIT_SUBMITTED';
        setSquareOffMsg({
          tone: 'ok',
          text: `${submitted ? 'Exit orders submitted' : 'Closed'}: `
            + `${d?.strategyClosed ?? 0} strategy, ${d?.manualClosed ?? 0} manual.`,
        });
      }
      refreshMtmSummary();
    } catch {
      setSquareOffMsg({ tone: 'err', text: 'Square off request failed — check backend connectivity.' });
    } finally {
      setSquaringOff(false);
    }
  };

  // ACCOUNT MTM protection — editable in top bar. One shared implementation
  // (useMtmProtection) drives all three scope forms; destructured to the names
  // this file's JSX always used.
  const {
    cfg: accountTopCfg, setCfg: setAccountTopCfg, dirtyRef: dirtyAccountRef,
    saving: savingAccount, resetting: resettingAccount, error: saveAccountError,
    save: saveAccountMtm, reset: resetAccountMtm,
  } = useMtmProtection({
    scope: 'account',
    getIndex: () => selectedIndexRef.current,
    saved: mtmSummary?.account.savedConfig,
    protectionEnabled: mtmSummary?.account.protection.enabled,
    hasData: !!mtmSummary,
    initial: { enabled: false, mtmTarget: 50000, trailTrigger: 50000, trailJump: 10000, mtmSl: 20000 },
    refresh: refreshMtmSummary,
  });

  // BankNifty / VIX rendering moved to components/layout/HeaderMarketSummary so it
  // appears on every page, not just the dashboard. This page keeps only the manual
  // refresh action, which refreshes the provider's own state so every consumer of
  // the payload (Navbar NIFTY, header summary) updates together.
  const refreshQuotes = useRefreshQuotes();

  // Manual Refresh Market Data — read-only quote refresh. Enabled regardless of
  // market state / engineRunning / warmup / active trades. Disabled only while
  // the request is in flight. Failure re-enables the button and never affects
  // trading state.
  const handleRefreshMarketData = async () => {
    setIsRefreshingMarketData(true);
    try {
      await refreshQuotes();
    } catch (error) {
      console.error('Refresh Market Data failed:', error);
    } finally {
      setIsRefreshingMarketData(false);
    }
  };

  // Phase 3: StrategyProvider owns the single /strategy/status poll (2s).
  const strategyStatus = useStrategyStatus() as StrategyStatusShape | null;

  // The timeframe display moved to HeaderMarketSummary and handleTimeframeChange to
  // components/strategy-settings/TimeframeControl (Strategy Settings → Inputs). It
  // restarts the engine, so it no longer sits in the header as a bare dropdown.

  if (!mounted) {
    return null; // Prevent hydration mismatch
  }

  // View tabs now live in components/layout/HeaderTabs and are rendered by
  // MainLayout for EVERY page, so /trades and /backtest keep the same nav. Passing
  // activeView lets the highlight follow this page's URL-derived view.
  const navTabs = <HeaderTabs activeView={activeTab} />;

  return (
    <MainLayout headerNav={navTabs}>
      <div className="bg-[#0b1220] min-h-screen text-white p-1 select-none">

        {/* Mobile mini status — Navbar's date/connection pill is hidden below md,
            so keep a slim status line for small screens only. */}
        <div className="flex md:hidden items-center gap-3 text-xs text-gray-400 mb-2">
          <span>📅 {mounted ? new Date().toLocaleDateString('en-GB') : '--'}</span>
          <span>🕐 {strategyStatus === null ? '--:--:--' : formatLastData(strategyStatus?.lastDataReceivedAt)}</span>
          <div className="flex items-center gap-1">
            <div className={`w-2 h-2 rounded-full ${connected ? 'bg-green-500' : 'bg-red-500'}`}></div>
            <span className={connected ? 'text-green-400' : 'text-red-400'}>
              {connected ? 'Connected' : 'Disconnected'}
            </span>
          </div>
        </div>


        {/* MOBILE TREE — mounted only when isMobile === true. Never mounted
            alongside the desktop tree (that double-mount made every polling
            component run twice). */}
        {isMobile === true && (
          <>
            {/* Engine control — full card (the compact bar is desktop-only) */}
            <div className="mb-3">
              <StartupOrchestrator selectedIndex={selectedIndex} />
            </div>

            {/* Action Bar — index selector + QTP only */}
            <div className="flex flex-wrap gap-2 mb-3 items-center">
              <div className="seg-dark">
                {['NIFTY', 'SENSEX', 'BANKNIFTY'].map((index) => (
                  <button
                    key={index}
                    onClick={() => setSelectedIndex(index)}
                    className="px-3 py-1 text-sm font-medium rounded-md transition-colors"
                    style={selectedIndex === index
                      ? { background: 'var(--accent)', color: '#fff' }
                      : { color: 'var(--text-mid)' }}
                  >
                    {index}
                  </button>
                ))}
              </div>
              <button
                onClick={() => {
                  setQtpOpenPos({ x: Math.max(8, window.innerWidth / 2 - 350), y: 80 });
                  setShowQTPPopup(true);
                }}
                title="Quick Trade Panel — PAPER mode only"
                className="qtp-cta flex items-center gap-2"
              >
                🎯 QTP
              </button>
            </div>

            <MobileTradingDashboard />
          </>
        )}

        {/* DESKTOP TREE — mounted only when isMobile === false. */}
        {isMobile === false && (
        <div>
          {activeTab === 'dashboard' ? (
            <>
              {/* Trading Tables Section.

                  Layout change: the former full-width command bar above this grid
                  is gone. Its LEFT column (Last Data + TICK + MOE chips, ~70px)
                  sat beside a RIGHT column carrying the whole ExecutionModePanel
                  (~400px) under `items-start` — the short column never stretched,
                  and that height delta was the empty band above the strike table.
                  Controls now live in the rail on the right of THIS grid, so the
                  tables start at the top of the workspace and the rail's height is
                  absorbed by content instead of whitespace.

                  Every control below keeps its original handler, state and
                  disabled logic. Nothing was rewired — only re-parented. */}
              <div>
                <div className="flex gap-3 mb-2 items-start">

                  {/* LEFT: stacked tables. `min-w-0` is load-bearing — a flex child
                      defaults to min-width:auto, so the strike table's intrinsic
                      width would push the rail off-screen (the current horizontal
                      overflow). Both tables keep their own overflow-x-auto
                      wrappers, so widening the strike table from 60% to ~flex-1
                      strictly reduces internal scrolling. */}
                  <div className="flex-1 min-w-0 flex flex-col gap-2">

                    {/* Index Selector — unchanged, still directly above the table */}
                    <div className="flex">
                      <IndexSelector value={selectedIndex} onChange={setSelectedIndex} />
                    </div>

                    <StrikePricesTable />

                    <AccountSummary
                      index={selectedIndex}
                      mtmSummary={mtmSummary}
                      refreshMtmSummary={refreshMtmSummary}
                      strategyStatus={strategyStatus}
                    />
                  </div>

                  {/* RIGHT: control rail. Sticks 104px from the viewport top, which
                      clears the fixed navbar (h-14 row + h-10 tabs row = 96px at lg+)
                      with 8px of breathing room, so the engine toggle, execution mode
                      and MTM stay reachable while the tables scroll. This tree is
                      desktop-only, so the lg+ height is the only case to clear. */}
                  <aside className="w-[320px] xl:w-[360px] shrink-0 sticky top-[104px] self-start flex flex-col gap-2">

                    {/* Status LEDs — same three facts the TICK/MOE/Last Data chips
                        showed, same sources (strategyStatus.lastDataReceivedAt,
                        marketHealth.tickFeed.usable, marketOpenEntry.enabled),
                        compressed to dots with the full text on hover. These were
                        deliberately promoted out of the Validation tab as P0 safety
                        indicators, so they are shrunk — never hidden. */}
                    <div className="flex items-center gap-2 bg-gray-800/40 border border-gray-700/50 rounded px-2 py-1">
                      <span
                        className={`text-[13px] leading-none ${
                          tickUsable === null ? 'text-gray-600'
                            : tickUsable ? 'text-green-400'
                              : 'text-red-500 animate-pulse'
                        }`}
                        title={`Live tick feed: ${
                          tickUsable === null ? 'unknown — no health payload yet'
                            : tickUsable ? 'OK' : 'STALE — feed not usable'
                        }. Full detail in the Validation tab.`}
                      >
                        ●
                      </span>
                      <button
                        onClick={goToValidation}
                        disabled={!moeEnabled}
                        className={`text-[13px] leading-none ${moeEnabled ? 'text-amber-400' : 'text-gray-700 cursor-default'}`}
                        title={moeEnabled
                          ? 'Market-open entry is ARMED. Click for the per-strike decision state in the Validation tab.'
                          : 'Market-open entry is not configured.'}
                      >
                        ●
                      </button>
                      <span
                        className="text-[10px] text-gray-500 tabular-nums ml-auto truncate"
                        title="Time of the most recent live data bar received from the engine (set once per candle). Shows Waiting… until the first bar arrives."
                      >
                        {strategyStatus === null ? '--:--:--' : formatLastData(strategyStatus?.lastDataReceivedAt)}
                      </span>
                    </div>

                    {/* Engine ON/OFF toggle + Execution Mode panel */}
                    <StartupOrchestrator compact selectedIndex={selectedIndex} />

                    {/* ACCOUNT MTM Protection — editable; Strategy+Manual/QTP
                        combined. Markup moved verbatim from the old command bar;
                        the dirtyAccountRef guard that stops the 5s MTM poll from
                        overwriting unsaved input is intact. */}
                    <div className="tmtm-pill min-w-0">
                      {/* Row 1: label + display values + toggle */}
                      <div className="flex items-center gap-2 mb-1.5 flex-wrap">
                        <div className="flex flex-col">
                          <span className="text-gray-300 font-bold text-[9px] tracking-wider">T.MTM (ACCOUNT)</span>
                          <span className="text-gray-500 text-[8px]">Strategy + Manual/QTP</span>
                        </div>
                        <span className={`font-bold tabular-nums ${
                          !mtmSummary ? 'text-gray-500' :
                          mtmSummary.account.protection.halted ? 'text-red-400' :
                          mtmSummary.account.totalMtm >= 0 ? 'text-green-400' : 'text-red-400'
                        }`}>
                          {mtmSummary ? (mtmSummary.account.totalMtm >= 0 ? '+' : '') + '₹' + Math.round(mtmSummary.account.totalMtm).toLocaleString('en-IN') : '—'}
                        </span>
                        {mtmSummary && (
                          <>
                            <span className="text-gray-500 whitespace-nowrap">
                              Pk <span className="text-blue-400">₹{Math.round(mtmSummary.account.protection.highestMtm).toLocaleString('en-IN')}</span>
                            </span>
                            {mtmSummary.account.protection.activeStop != null && (
                              <span className="text-gray-500 whitespace-nowrap">
                                Stop <span className="text-orange-400">₹{Math.round(mtmSummary.account.protection.activeStop).toLocaleString('en-IN')}</span>
                              </span>
                            )}
                          </>
                        )}
                        <button
                          onClick={() => { dirtyAccountRef.current = true; setAccountTopCfg(c => ({ ...c, enabled: !c.enabled })); }}
                          className={`text-[9px] px-1.5 py-0.5 rounded font-bold transition-colors ${
                            accountTopCfg.enabled ? 'bg-green-700 text-green-200' : 'bg-gray-600 text-gray-400'
                          }`}
                        >
                          {accountTopCfg.enabled ? '● ON' : '○ OFF'}
                        </button>
                        <button
                          onClick={() => setShowAccountMtmConfig(v => !v)}
                          title={showAccountMtmConfig ? 'Hide protection config' : 'Edit protection config (Target / Trigger / Jump / SL)'}
                          className={`text-[9px] px-1.5 py-0.5 rounded font-bold transition-colors ${
                            showAccountMtmConfig ? 'bg-blue-700 text-blue-200' : 'bg-gray-700 text-gray-400 hover:text-gray-200'
                          }`}
                        >
                          ⚙ {showAccountMtmConfig ? 'HIDE' : 'CONFIG'}
                        </button>
                        {mtmSummary?.account?.protection?.halted && (
                          <span className="text-[9px] text-red-400 font-bold">HALTED — All entries blocked</span>
                        )}
                      </div>
                      {/* Row 1.5: saved protection config */}
                      {showAccountMtmConfig && mtmSummary?.account?.savedConfig && (
                        <div className="flex flex-wrap gap-x-3 mb-1 text-[9px]">
                          <span className="text-gray-600">Saved:</span>
                          <span className="text-gray-500">Tgt <span className="text-gray-300">{mtmSummary.account.savedConfig.mtmTarget != null ? '₹' + mtmSummary.account.savedConfig.mtmTarget.toLocaleString('en-IN') : '—'}</span></span>
                          <span className="text-gray-500">Trg <span className="text-gray-300">{mtmSummary.account.savedConfig.trailTrigger != null ? '₹' + mtmSummary.account.savedConfig.trailTrigger.toLocaleString('en-IN') : '—'}</span></span>
                          <span className="text-gray-500">Jmp <span className="text-gray-300">{mtmSummary.account.savedConfig.trailJump != null ? '₹' + mtmSummary.account.savedConfig.trailJump.toLocaleString('en-IN') : '—'}</span></span>
                          <span className="text-gray-500">SL <span className="text-gray-300">{mtmSummary.account.savedConfig.mtmSl ? '₹' + mtmSummary.account.savedConfig.mtmSl.toLocaleString('en-IN') : '—'}</span></span>
                        </div>
                      )}
                      {/* Row 2: editable config inputs + save/reset (behind the ⚙ toggle) */}
                      {showAccountMtmConfig && (
                      <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                        <div className="flex items-center gap-1">
                          <span className="text-gray-500">Target</span>
                          <input type="number" value={accountTopCfg.mtmTarget ?? ''} placeholder="—"
                            onChange={e => { dirtyAccountRef.current = true; setAccountTopCfg(c => ({ ...c, mtmTarget: e.target.value === '' ? null : Number(e.target.value) })); }}
                            className="w-14 bg-gray-800 border border-gray-600 rounded px-1 py-0.5 text-gray-100 text-[10px]" />
                        </div>
                        <div className="flex items-center gap-1">
                          <span className="text-gray-500">Trigger</span>
                          <input type="number" value={accountTopCfg.trailTrigger ?? ''} placeholder="—"
                            onChange={e => { dirtyAccountRef.current = true; setAccountTopCfg(c => ({ ...c, trailTrigger: e.target.value === '' ? null : Number(e.target.value) })); }}
                            className="w-14 bg-gray-800 border border-gray-600 rounded px-1 py-0.5 text-gray-100 text-[10px]" />
                        </div>
                        <div className="flex items-center gap-1">
                          <span className="text-gray-500">Jump</span>
                          <input type="number" value={accountTopCfg.trailJump ?? ''} placeholder="—"
                            onChange={e => { dirtyAccountRef.current = true; setAccountTopCfg(c => ({ ...c, trailJump: e.target.value === '' ? null : Number(e.target.value) })); }}
                            className="w-14 bg-gray-800 border border-gray-600 rounded px-1 py-0.5 text-gray-100 text-[10px]" />
                        </div>
                        <div className="flex items-center gap-1">
                          <span className="text-gray-500">SL</span>
                          <input type="number" value={accountTopCfg.mtmSl}
                            onChange={e => { dirtyAccountRef.current = true; setAccountTopCfg(c => ({ ...c, mtmSl: Number(e.target.value) })); }}
                            className="w-14 bg-gray-800 border border-gray-600 rounded px-1 py-0.5 text-gray-100 text-[10px]" />
                        </div>
                        <button
                          onClick={saveAccountMtm}
                          disabled={savingAccount}
                          className="btn-save disabled:opacity-50"
                        >
                          {savingAccount ? '…' : 'SAVE'}
                        </button>
                        <button
                          onClick={resetAccountMtm}
                          disabled={resettingAccount}
                          className="btn-reset disabled:opacity-50"
                          title="Reset ACCOUNT MTM state — clears halt, peak and active stop, and also clears the saved Target / Trigger / Jump / SL config."
                        >
                          {resettingAccount ? '…' : 'RESET'}
                        </button>
                        {saveAccountError && (
                          <span className="text-[9px] text-red-400">{saveAccountError}</span>
                        )}
                      </div>
                      )}
                    </div>

                    {/* Square Off All — now backend-owned by
                        POST /api/v1/strategy/square-off-all. Flattens open positions
                        WITHOUT stopping the engine. Disabled only when there is
                        genuinely nothing to close, so the button never lies about
                        being available. */}
                    <div className="flex flex-col gap-1 w-full">
                      <button
                        onClick={handleSquareOffAll}
                        disabled={squaringOff || squareOffCount === 0}
                        title={
                          squareOffCount === 0
                            ? 'No open positions to square off.'
                            : isLiveMode
                              ? `LIVE — places REAL broker exit orders for ${squareOffCount} open position(s). The engine keeps running.`
                              : `PAPER — simulated close of ${squareOffCount} open position(s). No broker order. The engine keeps running.`
                        }
                        className="ghostbtn warn flex items-center justify-center gap-2 w-full disabled:opacity-50 disabled:cursor-not-allowed"
                      >
                        {squaringOff
                          ? '… Squaring Off'
                          : `⚡ Square Off All${squareOffCount > 0 ? ` (${squareOffCount})` : ''}`}
                      </button>

                      <label className="flex items-center gap-1.5 text-[9px] text-gray-400 cursor-pointer select-none">
                        <input
                          type="checkbox"
                          checked={strategyOnlySquareOff}
                          onChange={(e) => setStrategyOnlySquareOff(e.target.checked)}
                          disabled={squaringOff}
                          className="cursor-pointer"
                        />
                        Strategy only (leave manual/QTP open)
                      </label>

                      {squareOffMsg && (
                        <span
                          className={
                            squareOffMsg.tone === 'ok' ? 'text-[9px] text-green-400'
                              : squareOffMsg.tone === 'warn' ? 'text-[9px] text-yellow-400'
                                : 'text-[9px] text-red-400'
                          }
                        >
                          {squareOffMsg.text}
                        </span>
                      )}
                    </div>

                    {/* QTP | Refresh Market Data */}
                    <div className="flex items-center gap-2">
                      <button
                        onClick={() => {
                          setQtpOpenPos({ x: window.innerWidth / 2 - 350, y: window.innerHeight / 2 - 250 });
                          setShowQTPPopup(true);
                        }}
                        title="Future PAPER manual entry panel. LIVE orders are not supported yet."
                        className="qtp-cta flex items-center justify-center gap-2 flex-1"
                      >
                        🎯 QTP
                      </button>

                      <button
                        onClick={handleRefreshMarketData}
                        disabled={isRefreshingMarketData}
                        title="Read-only: fetches fresh NIFTY / BankNifty / VIX quotes. Does not restart the engine or change trades. Works after market close (shows stale/closed data honestly)."
                        className={`ghostbtn flex items-center justify-center gap-2 flex-1 ${isRefreshingMarketData ? 'cursor-not-allowed opacity-50' : ''}`}
                      >
                        🔄 {isRefreshingMarketData ? 'Refreshing…' : 'Refresh'}
                      </button>
                    </div>
                  </aside>
                </div>

                {/* Full-width below grid: Manual PAPER Trades — unchanged */}
                <OngoingTradesTable
                  engineRunning={strategyStatus?.engineRunning || false}
                  index={selectedIndex}
                  mtmManual={mtmSummary?.manual ?? null}
                  refreshMtmSummary={refreshMtmSummary}
                />
              </div>
            </>
          ) : (
            <>
              {activeTab === 'charts' && (
                // Constrained width + padding. The chart was previously flush to
                // the viewport edges at any size, so on a wide monitor the candles
                // stretched to ~2000px and the 3-min bars became unreadably sparse.
                // The chart derives its own height from the width it is given
                // (chartHeightFor), so capping the width also fixes the aspect.
                <div className="animate-in fade-in zoom-in-95 duration-500 px-1 sm:px-2 py-1">
                  <div className="mx-auto w-full max-w-[1600px]">
                    <TradingChart />
                  </div>
                </div>
              )}

              {activeTab === 'ai' && (
                <div className="animate-in fade-in zoom-in-95 duration-500">
                  <AiIntelView index={selectedIndex} />
                </div>
              )}

              {activeTab === 'validation' && (
                <div className="animate-in fade-in slide-in-from-bottom-4 duration-500 space-y-6">
                  <ValidationDashboard indexName={selectedIndex} />
                  {/* System Health panel — read-only observability, polls /api/v1/market-data/health
                      and /api/v1/broker/readiness every 5s. Does not affect trading behavior. */}
                  <SystemHealthPanel indexName={selectedIndex} />
                </div>
              )}
            </>
          )}
        </div>
        )}

        {/* QTP popup — extracted to QtpPanel (Phase C). Stays mounted; state
            persists across close/open exactly as when page.tsx owned it. */}
        <QtpPanel
          isOpen={showQTPPopup}
          onClose={() => setShowQTPPopup(false)}
          initialPosition={qtpOpenPos}
          validationActive={activeTab === 'validation'}
          onOpenValidation={goToValidation}
        />
      </div>
    </MainLayout>
  );
}
