'use client'

import { useState, useRef, useEffect } from "react";
import { useIsMobile } from "@/hooks/useIsMobile";
import { useAuth } from "@/providers/AuthProvider";
import { useIndexQuotes, useMarketHealth, useRefreshQuotes, useSelectedIndex } from "@/providers/MarketProvider";
import { useMtmSummary, useStrategyStatus } from "@/providers/StrategyProvider";
import { startEngine } from "@/services/strategy";
import { useMtmProtection } from "@/hooks/useMtmProtection";
import { IndexSelector } from "@/components/ui/IndexSelector";
import MainLayout from "@/components/layout/MainLayout";
import StrikePricesTable from "@/components/StrikePricesTable";
import OngoingTradesTable from "@/components/OngoingTradesTable";
import AccountSummary from "@/components/AccountSummary";
import ValidationDashboard from '@/components/ValidationDashboard';
import SystemHealthPanel from '@/components/SystemHealthPanel';
import MobileTradingDashboard from "@/components/MobileTradingDashboard";
import TradingChart from "@/components/TradingChart";
import StartupOrchestrator from '@/components/StartupOrchestrator';
import QtpPanel from '@/components/QtpPanel';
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

export default function Home() {
  const [activeTab, setActiveTab] = useState<'dashboard' | 'charts' | 'ai' | 'validation'>('dashboard');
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
  // Validation tab. Desktop-only surface — the mobile tree has no tab system.
  useEffect(() => {
    const open = () => setActiveTab('validation');
    window.addEventListener('tk:open-validation', open);
    return () => window.removeEventListener('tk:open-validation', open);
  }, []);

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

  // Index summary (NIFTY / BankNifty / VIX) from the read-only market-quotes endpoint.
  // This is informational-only and intentionally independent of the strategy engine:
  // /api/v1/market/index-quotes attempts a FYERS quote refresh from pre-open (09:00)
  // onward and does NOT gate on engineRunning or the 09:15 NORMAL_OPEN boundary, so the
  // header updates during PRE_OPEN_COLLECTION / PRE_OPEN_REFERENCE. Strategy entries are
  // still blocked by the backend until 09:15 — this display changes no trading behavior.
  // Phase 3: MarketProvider owns the single /market/index-quotes poll. This page
  // renders BankNifty + VIX from it (Navbar renders NIFTY from the same payload).
  // Phase B (audit #16): DERIVED from the provider payload — no useEffect+setState
  // mirror. The manual button refreshes the provider's own state (useRefreshQuotes),
  // so every consumer of the payload updates together.
  const quotes = useIndexQuotes() as Record<string, { ltp?: number | null; changePercent?: number | null } | undefined> | null;
  const bankNiftyPrice = quotes?.bankNifty?.ltp ?? null;
  const vixPrice = quotes?.vix?.ltp ?? null;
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
  // Phase B (audit #16): derived, not mirrored. `timeframe` follows the backend
  // config echo — after a timeframe change the badge updates on the next status
  // tick (≤2s) instead of an optimistic local set.
  const strategyStatus = useStrategyStatus() as StrategyStatusShape | null;
  const timeframe = strategyStatus?.config?.timeframe_minutes?.toString() ?? '3';

  const handleTimeframeChange = async (newTf: string) => {
    if ((strategyStatus?.activeTrades ?? 0) > 0) {
      alert("❌ Cannot change timeframe while trades are active. Please square off first.");
      return;
    }

    const confirmRestart = confirm(`Changing timeframe to ${newTf}m will restart the engine for ${selectedIndex}. Continue?`);
    if (!confirmRestart) return;

    try {
      // Start with new config (backend handles stop if already running)
      const res = await startEngine({
        index: selectedIndex,
        config: { timeframe_minutes: parseInt(newTf) }
      });
      const result = await res.json();
      if (result.status === 'success') {
        // Badge follows the backend config echo on the next /status tick (≤2s).
        alert(`✅ Engine restarting with ${newTf}m timeframe...`);
      } else {
        alert(`Failed to change timeframe: ${result.message}`);
      }
    } catch (error) {
      alert(`Error changing timeframe: ${error}`);
    }
  };


  if (!mounted) {
    return null; // Prevent hydration mismatch
  }

  // Dashboard view tabs — rendered in the top TradeKit header next to the title.
  // Same activeTab state + setActiveTab handler; only the render location moved.
  const navTabs = (
    <div className="flex gap-1 bg-gray-800 rounded-lg p-1 ml-2">
      <button
        onClick={() => setActiveTab('dashboard')}
        className={`px-3 py-1 text-sm font-medium rounded-md transition-colors ${activeTab === 'dashboard'
            ? 'bg-blue-600 text-white'
            : 'text-gray-300 hover:text-white hover:bg-gray-700'
          }`}
      >
        📋 Dashboard
      </button>
      <button
        onClick={() => setActiveTab('charts')}
        className={`px-3 py-1 text-sm font-medium rounded-md transition-colors ${activeTab === 'charts'
            ? 'bg-blue-600 text-white'
            : 'text-gray-300 hover:text-white hover:bg-gray-700'
          }`}
      >
        📊 Charts
      </button>
      <button
        onClick={() => setActiveTab('ai')}
        title="AI Market Intelligence — advisory-only. Never auto-executed; the only action is a human clicking 'Use AI strikes', which posts through the existing manual strike-selection endpoint."
        className={`px-3 py-1 text-sm font-medium rounded-md transition-colors ${activeTab === 'ai'
            ? 'bg-blue-600 text-white'
            : 'text-gray-300 hover:text-white hover:bg-gray-700'
          }`}
      >
        🤖 AI
      </button>
      {/* Phase D (audit #19): /trades is the single trades surface — this is a
          navigation link, not a second in-page history view. */}
      <a
        href="/trades"
        title="Trades — Pine P&L, active/history ledgers and full session history"
        className="px-3 py-1 text-sm font-medium rounded-md transition-colors text-gray-300 hover:text-white hover:bg-gray-700"
      >
        🗂 Trades
      </a>
      <button
        onClick={() => setActiveTab('validation')}
        className={`px-3 py-1 text-sm font-medium rounded-md transition-colors ${activeTab === 'validation'
            ? 'bg-blue-600 text-white'
            : 'text-gray-300 hover:text-white hover:bg-gray-700'
          }`}
      >
        ⚖️ Validation
      </button>
    </div>
  );

  // Dashboard market/engine summary — appended after NIFTY in the header pill so
  // NIFTY / BANKNIFTY / VIX stay adjacent, then engine status, then timeframe.
  const navSummary = (
    <>
      <div>
        <span style={{ color: 'var(--text-mid)' }}>BANK NIFTY: </span>
        <span style={{ color: bankNiftyPrice ? 'var(--accent)' : 'var(--text-lo)', fontFamily: 'JetBrains Mono, monospace', fontWeight: bankNiftyPrice ? 600 : 400 }}>
          {bankNiftyPrice?.toLocaleString('en-IN') || '--'}
        </span>
      </div>
      <span style={{ color: 'var(--line)' }}>|</span>
      <div>
        <span style={{ color: 'var(--text-mid)' }}>VIX: </span>
        <span style={{ color: vixPrice ? 'var(--amber)' : 'var(--text-lo)', fontFamily: 'JetBrains Mono, monospace', fontWeight: vixPrice ? 600 : 400 }}>
          {vixPrice?.toFixed(2) || '--'}
        </span>
      </div>
      <span style={{ color: 'var(--line)' }}>|</span>
      {/* Engine Status Badge — safety-critical, color-coded */}
      {strategyStatus === null ? (
        <span className="flex items-center gap-1 bg-gray-600/20 text-gray-400 px-2 py-0.5 rounded border border-gray-600/30 font-bold" title="Loading engine status">
          ◌ LOADING
        </span>
      ) : strategyStatus.engineRunning ? (
        strategyStatus.isWarmingUp ? (
          <span className="flex items-center gap-1 bg-orange-600/20 text-orange-400 px-2 py-0.5 rounded border border-orange-600/30 font-bold animate-pulse" title="Engine is gathering data bars">
            ⏳ WARMING UP
          </span>
        ) : strategyStatus.marketOpen ? (
          strategyStatus.executionMode === 'LIVE' ? (
            <span className="flex items-center gap-1 bg-red-600/25 text-red-400 px-2 py-0.5 rounded border border-red-600/40 font-bold" title="LIVE selected — routing authority. Signals place real broker orders when readiness is met, otherwise are rejected (never paper-traded).">
              ● LIVE
            </span>
          ) : (
            <span className="flex items-center gap-1 bg-green-600/20 text-green-400 px-2 py-0.5 rounded border border-green-600/30 font-bold" title="Engine active — PAPER simulation with live market data. No real broker orders are placed.">
              ● PAPER · Live Data
            </span>
          )
        ) : (
          <span className="flex items-center gap-1 bg-blue-600/20 text-blue-400 px-2 py-0.5 rounded border border-blue-600/30 font-bold" title="Engine active but market is currently closed">
            🌙 MARKET CLOSED
          </span>
        )
      ) : strategyStatus.invariant_breach ? (
        <span className="flex items-center gap-1 bg-red-600/20 text-red-400 px-2 py-0.5 rounded border border-red-600/30 font-bold" title="Engine halted — invariant breach">
          ● HALTED
        </span>
      ) : (
        <span className="flex items-center gap-1 bg-gray-600/20 text-gray-400 px-2 py-0.5 rounded border border-gray-600/30 font-bold" title="Engine is stopped">
          ■ STOPPED
        </span>
      )}
      <span style={{ color: 'var(--line)' }}>|</span>
      {/* Timeframe Selector — destructive control: changing it RESTARTS the engine
          (Phase D, audit #18: amber warning styling so it no longer reads as a
          cosmetic dropdown; behavior unchanged — same confirm + restart path). */}
      <div
        className="flex items-center gap-1 bg-amber-600/20 text-amber-400 px-2 py-0.5 rounded border border-amber-600/40 font-bold"
        title="⚠ Changing the timeframe RESTARTS the engine for the selected index. Blocked while trades are active."
      >
        <span className="text-[10px] opacity-70">⚠ TF:</span>
        <select
          value={timeframe}
          onChange={(e) => handleTimeframeChange(e.target.value)}
          className="bg-transparent border-none focus:outline-none text-xs cursor-pointer"
        >
          <option value="1" className="bg-[#1e293b]">1m</option>
          <option value="3" className="bg-[#1e293b]">3m</option>
          <option value="5" className="bg-[#1e293b]">5m</option>
          <option value="15" className="bg-[#1e293b]">15m</option>
        </select>
      </div>
    </>
  );

  return (
    <MainLayout headerNav={navTabs} headerSummary={navSummary}>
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

        {/* Command + workspace bar (desktop). The TradeKit header now owns the view
            tabs and the full market/engine summary (date / Fyers / PAPER / NIFTY /
            BANKNIFTY / VIX / status / TF). LEFT workspace = muted Last Data chip +
            T.MTM (ACCOUNT) panel; RIGHT = engine + action cluster. Index
            NIFTY/SENSEX/BANKNIFTY tabs sit directly above the strike table. */}
        {isMobile === false && (
        <div className="flex items-start justify-between gap-3 mb-3">

          {/* LEFT workspace */}
          <div className="flex flex-col gap-2 min-w-0 flex-1">

            {/* Last Data — compact muted freshness chip. View tabs, engine status,
                timeframe and BankNifty/VIX now live in the top TradeKit header. */}
            <div className="flex items-center">
              <span
                className="inline-flex items-center gap-1 text-[11px] text-gray-500 bg-gray-800/40 border border-gray-700/50 rounded px-2 py-0.5"
                title="Time of the most recent live data bar received from the engine (set once per 3-min candle). Shows Waiting… until the first bar arrives."
              >
                ⏱ Last Data: {strategyStatus === null ? '--:--:--' : formatLastData(strategyStatus?.lastDataReceivedAt)}
              </span>

              {/* P0 promotion (Phase 6): tick-feed health, always visible — was
                  buried in the Validation tab. Grey = unknown (no health payload
                  yet), green = usable, red = feed not usable. Read-only. */}
              <span
                className={`ml-2 inline-flex items-center gap-1 text-[11px] rounded px-2 py-0.5 border ${
                  tickUsable === null
                    ? 'text-gray-500 bg-gray-800/40 border-gray-700/50'
                    : tickUsable
                      ? 'text-green-400 bg-green-900/20 border-green-700/40'
                      : 'text-red-400 bg-red-900/20 border-red-700/40'
                }`}
                title="Live tick-feed health (market-data/health → tickFeed.usable). Full detail lives in the Validation tab."
              >
                ● TICK {tickUsable === null ? '—' : tickUsable ? 'OK' : 'STALE'}
              </span>

              {/* P0 promotion (Phase 6): market-open entry armed state — was only
                  visible inside the Validation tab. Shown only when configured. */}
              {moeEnabled && (
                <button
                  onClick={() => setActiveTab('validation')}
                  className="ml-2 inline-flex items-center gap-1 text-[11px] text-amber-400 bg-amber-900/20 border border-amber-700/40 rounded px-2 py-0.5"
                  title="Market-open entry is configured. Click for the full per-strike decision state in the Validation tab."
                >
                  ◔ MOE ARMED
                </button>
              )}
            </div>

            {/* ACCOUNT MTM Protection — editable; Strategy+Manual/QTP combined.
                Moved into the left workspace (replaces low-value Last Data space). */}
            <div className="tmtm-pill min-w-0 self-start">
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
          </div>

          {/* RIGHT command cluster — Row 1 Start/Stop · Row 2 Square Off All · Row 3 QTP | Refresh */}
          <div className="flex flex-col items-end gap-2 flex-shrink-0">
            {/* Row 1: Start/Stop Engine (primary) */}
            <StartupOrchestrator compact selectedIndex={selectedIndex} />

            {/* Row 2: Square Off All (disabled/handler unchanged) */}
            <button
              disabled
              title="Paper square-off backend ownership pending. No broker orders are placed."
              className="ghostbtn warn cursor-not-allowed opacity-50 flex items-center gap-2"
            >
              ⚡ Square Off All
            </button>

            {/* Row 3: QTP | Refresh Market Data */}
            <div className="flex items-center gap-2 justify-end">
              <button
                onClick={() => {
                  setQtpOpenPos({ x: window.innerWidth / 2 - 350, y: window.innerHeight / 2 - 250 });
                  setShowQTPPopup(true);
                }}
                title="Future PAPER manual entry panel. LIVE orders are not supported yet."
                className="qtp-cta flex items-center gap-2"
              >
                🎯 QTP
              </button>

              <button
                onClick={handleRefreshMarketData}
                disabled={isRefreshingMarketData}
                title="Read-only: fetches fresh NIFTY / BankNifty / VIX quotes. Does not restart the engine or change trades. Works after market close (shows stale/closed data honestly)."
                className={`ghostbtn flex items-center gap-2 ${isRefreshingMarketData ? 'cursor-not-allowed opacity-50' : ''}`}
              >
                🔄 {isRefreshingMarketData ? 'Refreshing…' : 'Refresh Market Data'}
              </button>
            </div>
          </div>
        </div>
        )}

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
              {/* Trading Tables Section */}
              <div>
                {/* Index Selector — sits directly above the main strike table */}
                <div className="flex mb-2">
                  <IndexSelector value={selectedIndex} onChange={setSelectedIndex} />
                </div>

                {/* Strike Prices Table and Account Summary - Side by Side */}
                <div className="flex gap-2 mb-2">
                  {/* Strike Prices Table - Left (60%) */}
                  <div className="w-[60%]">
                    <StrikePricesTable />
                  </div>

                  {/* Account Summary - Right (40%) */}
                  <div className="w-[40%]">
                    <AccountSummary
                      index={selectedIndex}
                      mtmSummary={mtmSummary}
                      refreshMtmSummary={refreshMtmSummary}
                      strategyStatus={strategyStatus}
                    />
                  </div>
                </div>

                {/* Full-width below grid: Manual PAPER Trades */}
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
                <div className="animate-in fade-in zoom-in-95 duration-500">
                  <TradingChart />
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
          onOpenValidation={() => setActiveTab('validation')}
        />
      </div>
    </MainLayout>
  );
}
