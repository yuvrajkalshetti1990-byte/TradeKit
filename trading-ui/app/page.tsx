'use client'

import { useState, useRef, useEffect } from "react";
import { useIsMobile } from "@/hooks/useIsMobile";
import { useAuth } from "@/providers/AuthProvider";
import { useIndexQuotes, useSelectedIndex } from "@/providers/MarketProvider";
import { useMtmSummary, useStrategyStatus } from "@/providers/StrategyProvider";
import { getIndexQuotes } from "@/services/market";
import MainLayout from "@/components/layout/MainLayout";
import StrikePricesTable from "@/components/StrikePricesTable";
import OngoingTradesTable from "@/components/OngoingTradesTable";
import AccountSummary from "@/components/AccountSummary";
import ValidationDashboard from '@/components/ValidationDashboard';
import SystemHealthPanel from '@/components/SystemHealthPanel';
import MobileTradingDashboard from "@/components/MobileTradingDashboard";
import TradingChart from "@/components/TradingChart";
import TradingHistory from "@/components/TradingHistory";
import StartupOrchestrator from '@/components/StartupOrchestrator';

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
  const [leftWidth, setLeftWidth] = useState(50);
  const [tableHeight, setTableHeight] = useState(500);
  const [isResizable, setIsResizable] = useState(false);
  const [isDragging, setIsDragging] = useState(false);
  const [activeTab, setActiveTab] = useState<'dashboard' | 'charts' | 'history' | 'validation'>('dashboard');
  // Mount the mobile tree OR the desktop tree — never both. Previously both were
  // rendered and one was hidden with CSS, so every polling component ran twice.
  // null until mounted (no viewport on the server): render neither tree.
  const isMobile = useIsMobile();
  const [engineRunning, setEngineRunning] = useState(false);
  const [showQTPPopup, setShowQTPPopup] = useState(false);
  const [qtpIndex, setQTPIndex] = useState('NIFTY');
  const [strategyStatus, setStrategyStatus] = useState<StrategyStatusShape | null>(null);
  const [timeframe, setTimeframe] = useState('3');

  // Strike prices per index (10 strikes each, in S1-S5 groups)
  // QTP strike groups populated from saved Settings config per index — not hardcoded.
  const [qtpConfigStrikes, setQtpConfigStrikes] = useState<Record<string, { group: string; strikes: string[] }[]>>({});

  const fetchQtpConfigStrikes = async (idx: string) => {
    try {
      const res = await fetch(`/api/v1/strategy/config?index=${idx}`);
      if (!res.ok) return;
      const data = await res.json();
      const strikes: { label: string; enabled: boolean; price: number }[] = data?.data?.strikes ?? [];
      const groups = strikes
        .filter((s) => s.price > 0)
        .map((s) => ({
          group: s.label,
          strikes: [String(s.price), String(s.price)],
        }));
      setQtpConfigStrikes((prev) => ({ ...prev, [idx]: groups }));
    } catch {
      // keep existing cache on error
    }
  };

  useEffect(() => {
    if (!showQTPPopup) return;
    fetchQtpConfigStrikes(qtpIndex);
  }, [showQTPPopup, qtpIndex]);

  // QTP-4: leg-aware selection. CE and PE are independent legs keyed by
  // `${label}:${leg}` — selecting a CE tile never auto-selects its PE tile.
  type QtpSelectedLeg = { label: string; strike: number; leg: 'CE' | 'PE' };
  const [qtpSelectedLegs, setQtpSelectedLegs] = useState<Record<string, QtpSelectedLeg>>({});
  const qtpLegKey = (label: string, leg: 'CE' | 'PE') => `${label}:${leg}`;
  const [qtpQty, setQtpQty] = useState('1');
  const [qtpPrice, setQtpPrice] = useState('');
  const [qtpMarketPrice, setQtpMarketPrice] = useState(true);
  const [qtpMarketProtection, setQtpMarketProtection] = useState(false);
  const [qtpTriggerEnabled, setQtpTriggerEnabled] = useState(false);
  const [qtpTriggerPrice, setQtpTriggerPrice] = useState('');
  const [qtpPosition, setQtpPosition] = useState({ x: 0, y: 0 });
  const [qtpDragging, setQtpDragging] = useState(false);
  const [qtpDragOffset, setQtpDragOffset] = useState({ x: 0, y: 0 });
  const [qtpPinned, setQtpPinned] = useState(false);
  const qtpRef = useRef<HTMLDivElement>(null);
  const [mounted, setMounted] = useState(false);

  useEffect(() => {
    setMounted(true);
  }, []);

  const containerRef = useRef<HTMLDivElement>(null);
  const [killSwitchActive, setKillSwitchActive] = useState(false);
  // Phase 3: the selected index is a Market fact, owned by MarketProvider — not by
  // this page (Law 3). The providers key their polls off the same value, so status,
  // MTM and trades all follow the selector from one place.
  const { selectedIndex, setSelectedIndex } = useSelectedIndex();
  // Ref kept for the mutation handlers below, which read the index at call time.
  const selectedIndexRef = useRef('NIFTY');
  useEffect(() => { selectedIndexRef.current = selectedIndex; }, [selectedIndex]);

  // ACCOUNT MTM protection config — editable in top bar
  const [accountTopCfg, setAccountTopCfg] = useState<{
    enabled: boolean;
    mtmTarget: number | null;
    trailTrigger: number | null;
    trailJump: number | null;
    mtmSl: number;
  }>({ enabled: false, mtmTarget: 50000, trailTrigger: 50000, trailJump: 10000, mtmSl: 20000 });
  const [savingAccount, setSavingAccount] = useState(false);
  const [resettingAccount, setResettingAccount] = useState(false);
  const [saveAccountError, setSaveAccountError] = useState<string | null>(null);
  const dirtyAccountRef = useRef(false);

  // Live index prices — sourced from table-snapshot (single source of truth per CLAUDE.md).
  // NIFTY is displayed in the top TradeKit header (Navbar); this page command bar
  // shows BankNifty / VIX only, so NIFTY price is no longer tracked here.
  const [bankNiftyPrice, setBankNiftyPrice] = useState<number | null>(null);
  const [bankNiftyChangePercent, setBankNiftyChangePercent] = useState<number | null>(null);
  const [vixPrice, setVixPrice] = useState<number | null>(null);
  const [vixChangePercent, setVixChangePercent] = useState<number | null>(null);
  const [isRefreshingMarketData, setIsRefreshingMarketData] = useState(false);

  // Phase 3: connection comes from AuthProvider (the single /auth/status poller).
  const { connected } = useAuth();

  // (HDFC Sky OAuth callback handler removed 2026-06-11 — broker retired.
  //  Zerodha's request_token is handled server-side at /auth/zerodha/callback,
  //  which forwards only an opaque ?zerodha_callback= id to this page.)

  // Phase 3: MTM comes from StrategyProvider (the single /mtm/summary poller).
  // `refreshMtmSummary` stays as the out-of-band refresh after a save/reset — the
  // same contract the child panels already depend on.
  const { mtm: mtmSummaryRaw, refreshMtm: refreshMtmSummary } = useMtmSummary();
  const mtmSummary = mtmSummaryRaw as unknown as MtmSummaryData | null;

  // Hydrate all account MTM config from savedConfig on poll — skip if user has unsaved changes
  useEffect(() => {
    if (!mtmSummary) return;
    if (dirtyAccountRef.current) return;
    const sc = mtmSummary.account.savedConfig;
    setAccountTopCfg({
      enabled: sc?.enabled ?? mtmSummary.account.protection.enabled,
      mtmTarget: sc?.mtmTarget ?? null,
      trailTrigger: sc?.trailTrigger ?? null,
      trailJump: sc?.trailJump ?? null,
      mtmSl: sc?.mtmSl ?? 0,
    });
  }, [mtmSummary]);

  const saveAccountMtm = async () => {
    setSavingAccount(true);
    setSaveAccountError(null);
    try {
      const res = await fetch('/api/v1/mtm/config', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          index: selectedIndexRef.current,
          scope: 'account',
          enabled: accountTopCfg.enabled,
          mtm_target: accountTopCfg.mtmTarget,
          trail_trigger: accountTopCfg.trailTrigger,
          trail_jump: accountTopCfg.trailJump,
          mtm_sl: accountTopCfg.mtmSl,
        }),
      });
      let data: Record<string, unknown> | null = null;
      try { data = await res.json(); } catch { /* non-JSON */ }
      if (!res.ok) {
        setSaveAccountError((data?.detail as string) || (data?.message as string) || `Save failed (${res.status})`);
        return;
      }
      dirtyAccountRef.current = false;
      refreshMtmSummary();
    } catch {
      setSaveAccountError('Network error — backend unreachable');
    } finally {
      setSavingAccount(false);
    }
  };

  const resetAccountMtm = async () => {
    setResettingAccount(true);
    try {
      const res = await fetch(`/api/v1/mtm/reset?index=${selectedIndexRef.current}&scope=account`, { method: 'POST' });
      if (res.ok) {
        dirtyAccountRef.current = false;
        setSaveAccountError(null);
        setAccountTopCfg(c => ({ ...c, mtmTarget: null, trailTrigger: null, trailJump: null, mtmSl: 0 }));
        refreshMtmSummary();
      }
    } finally {
      setResettingAccount(false);
    }
  };

  // Index summary (NIFTY / BankNifty / VIX) from the read-only market-quotes endpoint.
  // This is informational-only and intentionally independent of the strategy engine:
  // /api/v1/market/index-quotes attempts a FYERS quote refresh from pre-open (09:00)
  // onward and does NOT gate on engineRunning or the 09:15 NORMAL_OPEN boundary, so the
  // header updates during PRE_OPEN_COLLECTION / PRE_OPEN_REFERENCE. Strategy entries are
  // still blocked by the backend until 09:15 — this display changes no trading behavior.
  // Read-only loader shared by the 5s poll and the manual Refresh Market Data
  // button. Updates header summary fields only; never touches engine/trade state.
  // Phase 3: MarketProvider owns the single /market/index-quotes poll. This page
  // renders BankNifty + VIX from it (Navbar renders NIFTY from the same payload —
  // one call now serves both, where each used to poll separately).
  const quotes = useIndexQuotes();
  useEffect(() => {
    if (!quotes) return;
    const q = quotes as Record<string, { ltp?: number | null; changePercent?: number | null } | undefined>;
    setBankNiftyPrice(q.bankNifty?.ltp ?? null);
    setBankNiftyChangePercent(q.bankNifty?.changePercent ?? null);
    setVixPrice(q.vix?.ltp ?? null);
    setVixChangePercent(q.vix?.changePercent ?? null);
  }, [quotes]);

  // Manual Refresh Market Data — read-only quote refresh. Enabled regardless of
  // market state / engineRunning / warmup / active trades. Disabled only while
  // the request is in flight. Failure re-enables the button and never affects
  // trading state.
  const handleRefreshMarketData = async () => {
    setIsRefreshingMarketData(true);
    try {
      // Read-only out-of-band quote refresh (the provider keeps polling on its own
      // 5s cadence regardless). Never touches engine or trade state.
      const out = await getIndexQuotes();
      const q = (out?.data?.quotes ?? {}) as Record<string, { ltp?: number | null; changePercent?: number | null } | undefined>;
      setBankNiftyPrice(q.bankNifty?.ltp ?? null);
      setBankNiftyChangePercent(q.bankNifty?.changePercent ?? null);
      setVixPrice(q.vix?.ltp ?? null);
      setVixChangePercent(q.vix?.changePercent ?? null);
    } catch (error) {
      console.error('Refresh Market Data failed:', error);
    } finally {
      setIsRefreshingMarketData(false);
    }
  };

  // Phase 3: StrategyProvider owns the single /strategy/status poll (2s).
  const strategyStatusRaw = useStrategyStatus();
  useEffect(() => {
    try {
      const result = { status: strategyStatusRaw ? 'success' : 'none', data: strategyStatusRaw as StrategyStatusShape | null };
      if (result.status === 'success' && result.data) {
        setStrategyStatus(result.data);
        setEngineRunning(!!result.data.engineRunning);
        if (result.data.config?.timeframe_minutes) {
          setTimeframe(result.data.config.timeframe_minutes.toString());
        }
      }
    } catch (error) {
      console.error('Error applying strategy status:', error);
    }
  }, [strategyStatusRaw]);

  // QTP Draggable handlers
  const handleQtpMouseDown = (e: React.MouseEvent) => {
    if (qtpRef.current) {
      const rect = qtpRef.current.getBoundingClientRect();
      setQtpDragOffset({
        x: e.clientX - rect.left,
        y: e.clientY - rect.top
      });
      setQtpDragging(true);
    }
  };

  useEffect(() => {
    const handleMouseMove = (e: MouseEvent) => {
      if (qtpDragging) {
        setQtpPosition({
          x: e.clientX - qtpDragOffset.x,
          y: e.clientY - qtpDragOffset.y
        });
      }
    };

    const handleMouseUp = () => {
      setQtpDragging(false);
    };

    if (qtpDragging) {
      document.addEventListener('mousemove', handleMouseMove);
      document.addEventListener('mouseup', handleMouseUp);
    }

    return () => {
      document.removeEventListener('mousemove', handleMouseMove);
      document.removeEventListener('mouseup', handleMouseUp);
    };
  }, [qtpDragging, qtpDragOffset]);

  // Reset QTP position when popup opens
  const handleMouseDown = (e: React.MouseEvent) => {
    if (!isResizable) return;
    setIsDragging(true);
    e.preventDefault();
  };

  const handleMouseMove = (e: React.MouseEvent) => {
    if (!isDragging || !isResizable || !containerRef.current) return;

    const rect = containerRef.current.getBoundingClientRect();
    const newLeftWidth = ((e.clientX - rect.left) / rect.width) * 100;

    if (newLeftWidth >= 20 && newLeftWidth <= 80) {
      setLeftWidth(Math.round(newLeftWidth));
    }
  };

  const handleMouseUp = () => {
    setIsDragging(false);
  };

  const handleEngineToggle = async () => {
    const action = engineRunning ? 'stop' : 'start';
    try {
      const res = await fetch(`/api/v1/strategy/${action}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ index: selectedIndex })
      });
      const result = await res.json();
      if (result.status === 'success') {
        setEngineRunning(!engineRunning);
      } else {
        alert(`Failed to ${action} engine: ${result.message}`);
      }
    } catch (error) {
      alert(`Error ${action}ing engine: ${error}`);
    }
  };

  const handleTimeframeChange = async (newTf: string) => {
    if ((strategyStatus?.activeTrades ?? 0) > 0) {
      alert("❌ Cannot change timeframe while trades are active. Please square off first.");
      return;
    }

    const confirmRestart = confirm(`Changing timeframe to ${newTf}m will restart the engine for ${selectedIndex}. Continue?`);
    if (!confirmRestart) return;

    try {
      // Start with new config (backend handles stop if already running)
      const res = await fetch('/api/v1/strategy/start', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          index: selectedIndex,
          config: { timeframe_minutes: parseInt(newTf) }
        })
      });
      const result = await res.json();
      if (result.status === 'success') {
        setTimeframe(newTf);
        alert(`✅ Engine restarting with ${newTf}m timeframe...`);
      } else {
        alert(`Failed to change timeframe: ${result.message}`);
      }
    } catch (error) {
      alert(`Error changing timeframe: ${error}`);
    }
  };

  const handleSquareOffAll = () => {
    console.log('Square off all positions');
  };

  const [qtpSubmitting, setQtpSubmitting] = useState(false);
  const [qtpResult, setQtpResult] = useState<string | null>(null);

  const handleQTPEntry = async (direction: 'LONG' | 'SHORT') => {
    if (qtpSubmitting) return;

    if (qtpTriggerEnabled) {
      setQtpResult('❌ Trigger price PAPER simulation not implemented yet.');
      return;
    }

    // QTP-4: each selected CE/PE tile is one SINGLE_LEG trade.
    const legs = Object.values(qtpSelectedLegs);
    if (legs.length === 0) {
      setQtpResult('❌ Select at least one CE/PE leg before entering.');
      return;
    }

    const lotsVal = parseInt(qtpQty);
    if (!lotsVal || lotsVal <= 0) {
      setQtpResult('❌ Lots must be a positive integer.');
      return;
    }

    setQtpSubmitting(true);
    setQtpResult(null);
    const created: string[] = [];
    const errors: string[] = [];

    for (const { label, leg } of legs) {
      const tag = `${label} ${leg}`;
      try {
        // SINGLE_LEG payload (QTP-2 contract). symbol omitted — backend resolves
        // the exact CE/PE Fyers symbol from runtime strike state. CE prices off
        // ce_close, PE off pe_close (never combined straddle close).
        const body: Record<string, unknown> = {
          index: qtpIndex, label, direction, source: 'QTP',
          price_mode: qtpMarketPrice ? 'MARKET' : 'LIMIT',
          market_protection: qtpMarketProtection,
          lots: lotsVal,
          instrument_type: 'SINGLE_LEG',
          leg,
        };
        if (!qtpMarketPrice && qtpPrice) body.price = parseFloat(qtpPrice);
        const res = await fetch('/api/v1/manual-trades/entry', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        });
        const data = await res.json();
        if (data.status === 'success') {
          created.push(`${tag} @ ₹${data.data.entry_price}`);
        } else {
          errors.push(`${tag}: ${data.detail || data.message || 'Error'}`);
        }
      } catch {
        errors.push(`${tag}: network error`);
      }
    }

    if (created.length > 0) setQtpResult(`✅ PAPER ${direction} — ${created.join(', ')}`);
    if (errors.length > 0) setQtpResult(prev => `${prev ? prev + '\n' : ''}❌ ${errors.join('; ')}`);
    setQtpSubmitting(false);
  };

  // QTP-4B: panel LX/SX resolves each selected CE/PE leg to its matching ACTIVE
  // single-leg manual trade (fetched fresh at click time) and exits by
  // manual_trade_id. It NEVER does a label+direction close for single-leg rows,
  // and never touches STRADDLE rows.
  const handleQTPExit = async (direction: 'LONG' | 'SHORT') => {
    if (qtpSubmitting) return;
    const action = direction === 'LONG' ? 'LX' : 'SX';

    if (qtpTriggerEnabled) {
      setQtpResult('❌ Trigger price PAPER simulation not implemented yet.');
      return;
    }

    const legs = Object.values(qtpSelectedLegs);
    if (legs.length === 0) {
      setQtpResult(`❌ Select at least one CE/PE leg before ${action}.`);
      return;
    }

    setQtpSubmitting(true);
    setQtpResult(null);

    // Fetch active single-leg trades fresh so the match reflects current truth.
    let activeTrades: Array<Record<string, unknown>> = [];
    try {
      const res = await fetch(`/api/v1/manual-trades?index=${qtpIndex}`);
      const data = await res.json();
      if (data.status === 'success') {
        activeTrades = (data.data?.trades ?? []) as Array<Record<string, unknown>>;
      } else {
        setQtpResult(`❌ ${data.detail || data.message || 'Could not load active trades.'}`);
        setQtpSubmitting(false);
        return;
      }
    } catch {
      setQtpResult('❌ Network error — could not load active trades.');
      setQtpSubmitting(false);
      return;
    }

    // Match each selected leg to exactly one ACTIVE single-leg trade.
    const matchTradeId = (leg: QtpSelectedLeg): { id?: string; error?: string } => {
      const tag = `${leg.label} ${leg.leg}`;
      const matches = activeTrades.filter(t =>
        (t.status === 'ACTIVE') &&
        (t.instrument_type === 'SINGLE_LEG') &&
        (t.label === leg.label) &&
        (t.leg === leg.leg) &&
        (t.direction === direction)
      );
      if (matches.length === 0) return { error: `No active ${direction} trade found for ${tag}` };
      if (matches.length > 1) return { error: `Multiple active ${direction} trades found for ${tag}. Use the row Exit/BOOK button.` };
      return { id: String(matches[0].manual_trade_id) };
    };

    const closed: string[] = [];
    const errors: string[] = [];
    let allSucceeded = true;

    for (const leg of legs) {
      const tag = `${leg.label} ${leg.leg}`;
      const { id, error } = matchTradeId(leg);
      if (error) {
        errors.push(error);
        allSucceeded = false;
        continue;
      }
      try {
        const body: Record<string, unknown> = {
          index: qtpIndex, label: leg.label, direction,
          manual_trade_id: id, source: 'QTP',
          price_mode: qtpMarketPrice ? 'MARKET' : 'LIMIT',
        };
        if (!qtpMarketPrice && qtpPrice) body.price = parseFloat(qtpPrice);
        const res = await fetch('/api/v1/manual-trades/exit', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        });
        const data = await res.json();
        if (data.status === 'success') {
          const ct = data.data.closed_trades;
          closed.push(`${tag} @ ₹${ct[0]?.exit_price} (P&L ₹${ct[0]?.realized_pnl})`);
        } else {
          errors.push(`${tag}: ${data.detail || data.message || 'Error'}`);
          allSucceeded = false;
        }
      } catch {
        errors.push(`${tag}: network error`);
        allSucceeded = false;
      }
    }

    const parts: string[] = [];
    if (closed.length > 0) parts.push(`✅ Exited ${closed.length} trade${closed.length > 1 ? 's' : ''} — ${closed.join(', ')}`);
    if (errors.length > 0) parts.push(`❌ ${errors.join('; ')}`);
    setQtpResult(parts.join('\n'));

    // Clear selection only when every selected leg exited cleanly; otherwise keep
    // it so the user can adjust the legs that failed.
    if (allSucceeded) setQtpSelectedLegs({});
    setQtpSubmitting(false);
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
        onClick={() => setActiveTab('history')}
        className={`px-3 py-1 text-sm font-medium rounded-md transition-colors ${activeTab === 'history'
            ? 'bg-blue-600 text-white'
            : 'text-gray-300 hover:text-white hover:bg-gray-700'
          }`}
      >
        🗂 History
      </button>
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
      {/* Timeframe Selector */}
      <div className="flex items-center gap-1 bg-blue-600/20 text-blue-400 px-2 py-0.5 rounded border border-blue-600/30 font-bold">
        <span className="text-[10px] opacity-70">TF:</span>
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
      <div
        className="bg-[#0b1220] min-h-screen text-white p-1 select-none"
        onMouseMove={handleMouseMove}
        onMouseUp={handleMouseUp}
        onMouseLeave={handleMouseUp}
      >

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
                {mtmSummary?.account?.protection?.halted && (
                  <span className="text-[9px] text-red-400 font-bold">HALTED — All entries blocked</span>
                )}
              </div>
              {/* Row 1.5: saved protection config */}
              {mtmSummary?.account?.savedConfig && (
                <div className="flex flex-wrap gap-x-3 mb-1 text-[9px]">
                  <span className="text-gray-600">Saved:</span>
                  <span className="text-gray-500">Tgt <span className="text-gray-300">{mtmSummary.account.savedConfig.mtmTarget != null ? '₹' + mtmSummary.account.savedConfig.mtmTarget.toLocaleString('en-IN') : '—'}</span></span>
                  <span className="text-gray-500">Trg <span className="text-gray-300">{mtmSummary.account.savedConfig.trailTrigger != null ? '₹' + mtmSummary.account.savedConfig.trailTrigger.toLocaleString('en-IN') : '—'}</span></span>
                  <span className="text-gray-500">Jmp <span className="text-gray-300">{mtmSummary.account.savedConfig.trailJump != null ? '₹' + mtmSummary.account.savedConfig.trailJump.toLocaleString('en-IN') : '—'}</span></span>
                  <span className="text-gray-500">SL <span className="text-gray-300">{mtmSummary.account.savedConfig.mtmSl ? '₹' + mtmSummary.account.savedConfig.mtmSl.toLocaleString('en-IN') : '—'}</span></span>
                </div>
              )}
              {/* Row 2: editable config inputs + save/reset */}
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
            </div>
          </div>

          {/* RIGHT command cluster — Row 1 Start/Stop · Row 2 Square Off All · Row 3 QTP | Refresh */}
          <div className="flex flex-col items-end gap-2 flex-shrink-0">
            {/* Row 1: Start/Stop Engine (primary) */}
            <StartupOrchestrator
              compact
              selectedIndex={selectedIndex}
              onStatusChange={(running) => setEngineRunning(running)}
            />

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
                  setQtpPosition({ x: window.innerWidth / 2 - 350, y: window.innerHeight / 2 - 250 });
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
              <StartupOrchestrator
                selectedIndex={selectedIndex}
                onStatusChange={(running) => setEngineRunning(running)}
              />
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
                  setQtpPosition({ x: Math.max(8, window.innerWidth / 2 - 350), y: 80 });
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
                  <div className="seg-dark">
                    {['NIFTY', 'SENSEX', 'BANKNIFTY'].map((index) => (
                      <button
                        key={index}
                        onClick={() => setSelectedIndex(index)}
                        className={`px-3 py-1 text-sm font-medium rounded-md transition-colors ${selectedIndex === index
                            ? 'text-white'
                            : ''
                          }`}
                        style={selectedIndex === index
                          ? { background: 'var(--accent)' }
                          : { color: 'var(--text-mid)' }}
                      >
                        {index}
                      </button>
                    ))}
                  </div>
                </div>

                {/* Strike Prices Table and Account Summary - Side by Side */}
                <div className="flex gap-2 mb-2">
                  {/* Strike Prices Table - Left (60%) */}
                  <div ref={containerRef} className="w-[60%]">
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

              {activeTab === 'history' && (
                <div className="animate-in fade-in slide-in-from-bottom-4 duration-500">
                  <TradingHistory />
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

        {/* QTP Popup - Only closes on X button, Draggable */}
        {showQTPPopup && (
          <div
            ref={qtpRef}
            className="fixed w-full max-w-3xl max-h-[90vh] overflow-y-auto shadow-2xl rounded-xl"
            style={{
              left: qtpPosition.x,
              top: qtpPosition.y,
              cursor: qtpDragging ? 'grabbing' : 'default',
              background: 'var(--bg-1)',
              border: '1px solid var(--line)',
              zIndex: qtpPinned ? 200 : 50,
            }}
            onClick={(e) => e.stopPropagation()}
          >
            {/* Draggable Header */}
            <div
              className="flex justify-between items-center px-4 py-3 cursor-grab active:cursor-grabbing rounded-t-xl"
              style={{ background: 'var(--bg-2)', borderBottom: '1px solid var(--line)' }}
              onMouseDown={handleQtpMouseDown}
            >
              <div className="flex items-center gap-2">
                <span className="text-sm font-bold" style={{ color: 'var(--text-hi)', letterSpacing: '0.02em' }}>
                  Quick Trade Panel (QTP)
                </span>
                <span className="text-[10px] px-2 py-0.5 rounded font-bold uppercase tracking-wider"
                  style={{ background: 'color-mix(in oklch, var(--amber) 15%, var(--bg-2))', color: 'var(--amber)', border: '1px solid color-mix(in oklch, var(--amber) 30%, var(--line))' }}>
                  PAPER
                </span>
              </div>
              <div className="flex items-center gap-2">
                <button
                  onClick={() => setActiveTab('validation')}
                  className="px-3 py-1 rounded text-xs font-semibold transition-all"
                  style={activeTab === 'validation'
                    ? { background: 'var(--amber)', color: '#000' }
                    : { color: 'var(--text-mid)', background: 'transparent' }}
                >
                  Validation
                </button>
                {/* Pin / Always-on-top (app-level only) */}
                <button
                  onClick={() => setQtpPinned(p => !p)}
                  title={qtpPinned ? 'Unpin (app-level pin only)' : 'Pin on top (app-level z-index only — not OS always-on-top)'}
                  className="px-2 py-1 rounded text-xs font-bold transition-all"
                  style={qtpPinned
                    ? { background: 'color-mix(in oklch, var(--accent) 22%, var(--bg-2))', color: 'var(--accent)', border: '1px solid color-mix(in oklch, var(--accent) 40%, var(--line))' }
                    : { color: 'var(--text-lo)', background: 'transparent', border: '1px solid var(--line-soft)' }}
                >
                  📌 {qtpPinned ? 'Pinned' : 'Pin'}
                </button>
                <button
                  onClick={() => setShowQTPPopup(false)}
                  className="px-2 py-1 rounded text-lg font-bold leading-none transition-all"
                  style={{ color: 'var(--text-mid)', background: 'transparent' }}
                >
                  ✕
                </button>
              </div>
            </div>

            <div className="p-5">
              <div className="grid grid-cols-1 lg:grid-cols-2 gap-5">
                {/* Left Column: Actions + Config */}
                <div className="space-y-4">
                  {/* Action Buttons - LE/LX/SE/SX */}
                  <div>
                    <div className="text-[10px] font-bold uppercase tracking-wider mb-1.5" style={{ color: 'var(--text-mid)' }}>
                      Entry / Exit Action
                    </div>
                    {qtpResult && (
                      <div className="text-xs font-semibold mb-2 whitespace-pre-line px-3 py-1.5 rounded"
                        style={{ background: 'var(--bg-2)', color: 'var(--amber)', border: '1px solid var(--line)' }}>
                        {qtpResult}
                      </div>
                    )}
                    <div className="grid grid-cols-2 gap-2">
                      <button
                        onClick={() => handleQTPEntry('LONG')}
                        disabled={qtpSubmitting}
                        title="Creates a PAPER manual long entry. No broker order is placed."
                        className="py-2.5 rounded-md font-bold text-sm transition-all disabled:opacity-50 disabled:cursor-not-allowed"
                        style={{ background: 'var(--bull)', color: '#001a06', border: 'none' }}
                      >
                        LE — Long Entry
                      </button>
                      <button
                        onClick={() => handleQTPExit('LONG')}
                        disabled={qtpSubmitting}
                        title="Exits the selected CE/PE leg's active PAPER long trade by trade id at current leg LTP. No broker order."
                        className="py-2.5 rounded-md font-bold text-sm transition-all disabled:opacity-50 disabled:cursor-not-allowed"
                        style={{ background: 'color-mix(in oklch, var(--bull) 18%, var(--bg-2))', color: 'var(--bull)', border: '1px solid color-mix(in oklch, var(--bull) 35%, var(--line))' }}
                      >
                        LX — Long Exit
                      </button>
                      <button
                        onClick={() => handleQTPEntry('SHORT')}
                        disabled={qtpSubmitting}
                        title="Creates a PAPER manual short entry. No broker order is placed."
                        className="py-2.5 rounded-md font-bold text-sm transition-all disabled:opacity-50 disabled:cursor-not-allowed"
                        style={{ background: 'var(--bear)', color: '#1a0002', border: 'none' }}
                      >
                        SE — Short Entry
                      </button>
                      <button
                        onClick={() => handleQTPExit('SHORT')}
                        disabled={qtpSubmitting}
                        title="Exits the selected CE/PE leg's active PAPER short trade by trade id at current leg LTP. No broker order."
                        className="py-2.5 rounded-md font-bold text-sm transition-all disabled:opacity-50 disabled:cursor-not-allowed"
                        style={{ background: 'color-mix(in oklch, var(--bear) 18%, var(--bg-2))', color: 'var(--bear)', border: '1px solid color-mix(in oklch, var(--bear) 35%, var(--line))' }}
                      >
                        SX — Short Exit
                      </button>
                    </div>
                  </div>

                  {/* Index Selection */}
                  <div>
                    <div className="text-[10px] font-bold uppercase tracking-wider mb-1.5" style={{ color: 'var(--text-mid)' }}>
                      Index
                    </div>
                    <select
                      value={qtpIndex}
                      onChange={(e) => {
                        setQTPIndex(e.target.value);
                        setQtpSelectedLegs({});
                      }}
                      className="w-full rounded-md px-3 py-2 text-sm focus:outline-none"
                      style={{ background: 'var(--bg-3)', border: '1px solid var(--line)', color: 'var(--text-hi)' }}
                    >
                      <option value="NIFTY">NIFTY</option>
                      <option value="BANKNIFTY">BANKNIFTY</option>
                      <option value="FINNIFTY">FINNIFTY</option>
                    </select>
                  </div>

                  {/* Qty and Price Fields */}
                  <div className="grid grid-cols-2 gap-3">
                    <div>
                      <div className="text-[10px] font-bold uppercase tracking-wider mb-1.5" style={{ color: 'var(--text-mid)' }}>Lots</div>
                      <input
                        type="number"
                        value={qtpQty}
                        onChange={(e) => setQtpQty(e.target.value)}
                        min="1"
                        className="w-full rounded-md px-3 py-2 text-sm focus:outline-none"
                        style={{ background: 'var(--bg-3)', border: '1px solid var(--line)', color: 'var(--text-hi)', fontFamily: 'var(--tk-font-mono)' }}
                        placeholder="Lots"
                      />
                    </div>
                    <div>
                      <div className="text-[10px] font-bold uppercase tracking-wider mb-1.5" style={{ color: 'var(--text-mid)' }}>Price</div>
                      <input
                        type="number"
                        value={qtpPrice}
                        onChange={(e) => setQtpPrice(e.target.value)}
                        disabled={qtpMarketPrice}
                        className={`w-full rounded-md px-3 py-2 text-sm focus:outline-none${qtpMarketPrice ? ' opacity-40 cursor-not-allowed' : ''}`}
                        style={{ background: 'var(--bg-3)', border: '1px solid var(--line)', color: 'var(--text-hi)', fontFamily: 'var(--tk-font-mono)' }}
                        placeholder="Enter price"
                      />
                    </div>
                  </div>

                  {/* Checkboxes */}
                  <div className="flex flex-col gap-2">
                    {[
                      { label: 'Market Price', checked: qtpMarketPrice, onChange: (v: boolean) => setQtpMarketPrice(v), title: undefined },
                      { label: 'Market Protection', checked: qtpMarketProtection, onChange: (v: boolean) => setQtpMarketProtection(v), title: 'Paper-only flag. Broker market protection applies only in future LIVE mode.' },
                    ].map(({ label, checked, onChange, title }) => (
                      <label key={label} className="flex items-center gap-2 cursor-pointer" title={title}>
                        <input
                          type="checkbox"
                          checked={checked}
                          onChange={(e) => onChange(e.target.checked)}
                          className="w-4 h-4 rounded"
                          style={{ accentColor: 'var(--accent)' }}
                        />
                        <span className="text-sm" style={{ color: 'var(--text)' }}>{label}</span>
                      </label>
                    ))}
                  </div>

                  {/* Trigger Price */}
                  <div>
                    <label className="flex items-center gap-2 cursor-pointer mb-2">
                      <input
                        type="checkbox"
                        checked={qtpTriggerEnabled}
                        onChange={(e) => setQtpTriggerEnabled(e.target.checked)}
                        className="w-4 h-4 rounded"
                        style={{ accentColor: 'var(--accent)' }}
                      />
                      <span className="text-sm font-bold" style={{ color: 'var(--text)' }}>Trigger Price</span>
                    </label>
                    {qtpTriggerEnabled && (
                      <input
                        type="number"
                        value={qtpTriggerPrice}
                        onChange={(e) => setQtpTriggerPrice(e.target.value)}
                        className="w-full rounded-md px-3 py-2 text-sm focus:outline-none"
                        style={{ background: 'var(--bg-3)', border: '1px solid var(--line)', color: 'var(--text-hi)', fontFamily: 'var(--tk-font-mono)' }}
                        placeholder="Enter trigger price"
                      />
                    )}
                  </div>
                </div>

                {/* Right Column: Strike Selection — compact flat grid matching design */}
                <div>
                  <div className="flex items-center justify-between mb-2">
                    <div className="text-[10px] font-bold uppercase tracking-wider" style={{ color: 'var(--text-mid)' }}>
                      Legs ({Object.keys(qtpSelectedLegs).length} selected)
                    </div>
                  </div>
                  <div style={{ background: 'var(--bg-1)', border: '1px solid var(--line)', borderRadius: 6, padding: 8, maxHeight: 280, overflowY: 'auto' }}>
                    <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 5 }}>
                      {(() => {
                        const TAG_MAP: Record<string, string> = { S1: 'ITM2', S2: 'ITM1', S3: 'ATM', S4: 'OTM1', S5: 'OTM2' };
                        return (qtpConfigStrikes[qtpIndex] ?? []).flatMap((group) => {
                          const tag = TAG_MAP[group.group] ?? group.group;
                          const isAtm = group.group === 'S3';
                          return group.strikes.map((strike, si) => {
                            const leg: 'CE' | 'PE' = si === 0 ? 'CE' : 'PE';
                            const key = qtpLegKey(group.group, leg);
                            const on = !!qtpSelectedLegs[key];
                            return (
                              <div
                                key={key}
                                role="button"
                                onClick={() => setQtpSelectedLegs(prev => {
                                  const next = { ...prev };
                                  if (next[key]) delete next[key];
                                  else next[key] = { label: group.group, strike: parseFloat(strike), leg };
                                  return next;
                                })}
                                style={{
                                  display: 'flex', alignItems: 'center', justifyContent: 'space-between',
                                  padding: '6px 8px',
                                  background: on ? 'color-mix(in oklch, var(--accent) 14%, var(--bg-2))' : 'var(--bg-2)',
                                  border: `1px solid ${on ? 'color-mix(in oklch, var(--accent) 40%, var(--line))' : 'var(--line-soft)'}`,
                                  borderRadius: 5,
                                  cursor: 'pointer',
                                  userSelect: 'none',
                                }}
                              >
                                <span style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
                                  <span style={{
                                    width: 12, height: 12, borderRadius: 3, flexShrink: 0,
                                    border: `1.5px solid ${on ? 'var(--accent)' : 'var(--line)'}`,
                                    background: on ? 'var(--accent)' : 'transparent',
                                    display: 'inline-flex', alignItems: 'center', justifyContent: 'center',
                                  }}>
                                    {on && <span style={{ width: 6, height: 6, borderRadius: 1.5, background: '#fff' }} />}
                                  </span>
                                  <span style={{ fontFamily: 'var(--tk-font-mono)', fontSize: 11, color: on ? 'var(--accent)' : 'var(--text-hi)', lineHeight: 1 }}>
                                    {strike}
                                  </span>
                                  <span style={{ fontSize: 9, fontWeight: 700, color: leg === 'CE' ? 'var(--bull)' : 'var(--bear)', lineHeight: 1 }}>{leg}</span>
                                </span>
                                <span style={{ fontSize: 9, color: isAtm ? 'var(--amber)' : 'var(--text-lo)', fontWeight: 600, lineHeight: 1 }}>{tag}</span>
                              </div>
                            );
                          });
                        });
                      })()}
                    </div>
                  </div>
                  <div style={{ display: 'flex', gap: 8, marginTop: 8 }}>
                    <button
                      onClick={() => {
                        const all: Record<string, QtpSelectedLeg> = {};
                        (qtpConfigStrikes[qtpIndex] ?? []).forEach(g =>
                          g.strikes.forEach((s, si) => {
                            const leg: 'CE' | 'PE' = si === 0 ? 'CE' : 'PE';
                            all[qtpLegKey(g.group, leg)] = { label: g.group, strike: parseFloat(s), leg };
                          })
                        );
                        setQtpSelectedLegs(all);
                      }}
                      className="ghostbtn"
                      style={{ fontSize: 11, padding: '4px 10px' }}>
                      Select all
                    </button>
                    <button
                      onClick={() => setQtpSelectedLegs({})}
                      className="ghostbtn"
                      style={{ fontSize: 11, padding: '4px 10px' }}>
                      Clear
                    </button>
                  </div>
                </div>
              </div>
            </div>
          </div>
        )}
      </div>
    </MainLayout>
  );
}
