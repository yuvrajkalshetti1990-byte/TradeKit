'use client'

import { useState, useRef, useEffect } from "react";
import MainLayout from "@/components/layout/MainLayout";
import StrikePricesTable from "@/components/StrikePricesTable";
import OngoingTradesTable from "@/components/OngoingTradesTable";
import AccountSummary from "@/components/AccountSummary";
import ValidationDashboard from '@/components/ValidationDashboard';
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
  };
  account: {
    realized: number;
    floating: number;
    totalMtm: number;
    priceReliable: boolean;
    protection: MtmScopedProtection;
  };
  warnings: string[];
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
  const [engineRunning, setEngineRunning] = useState(false);
  const [showQTPPopup, setShowQTPPopup] = useState(false);
  const [qtpIndex, setQTPIndex] = useState('NIFTY');
  const [strategyStatus, setStrategyStatus] = useState<any>(null);
  const [timeframe, setTimeframe] = useState('3');

  // Strike prices per index (10 strikes each, in S1-S5 groups)
  const strikesByIndex: Record<string, { group: string; strikes: string[] }[]> = {
    NIFTY: [
      { group: 'S1', strikes: ['25600', '25650'] },
      { group: 'S2', strikes: ['25700', '25750'] },
      { group: 'S3', strikes: ['25800', '25850'] },
      { group: 'S4', strikes: ['25900', '25950'] },
      { group: 'S5', strikes: ['26000', '26050'] },
    ],
    BANKNIFTY: [
      { group: 'S1', strikes: ['53000', '53100'] },
      { group: 'S2', strikes: ['53200', '53300'] },
      { group: 'S3', strikes: ['53400', '53500'] },
      { group: 'S4', strikes: ['53600', '53700'] },
      { group: 'S5', strikes: ['53800', '53900'] },
    ],
    FINNIFTY: [
      { group: 'S1', strikes: ['24800', '24850'] },
      { group: 'S2', strikes: ['24900', '24950'] },
      { group: 'S3', strikes: ['25000', '25050'] },
      { group: 'S4', strikes: ['25100', '25150'] },
      { group: 'S5', strikes: ['25200', '25250'] },
    ],
  };

  const [qtpSelectedStrikes, setQtpSelectedStrikes] = useState<Record<string, boolean>>({});
  const [qtpQty, setQtpQty] = useState('1');
  const [qtpPrice, setQtpPrice] = useState('');
  const [qtpMarketPrice, setQtpMarketPrice] = useState(true);
  const [qtpMarketProtection, setQtpMarketProtection] = useState(false);
  const [qtpTriggerEnabled, setQtpTriggerEnabled] = useState(false);
  const [qtpTriggerPrice, setQtpTriggerPrice] = useState('');
  const [qtpPosition, setQtpPosition] = useState({ x: 0, y: 0 });
  const [qtpDragging, setQtpDragging] = useState(false);
  const [qtpDragOffset, setQtpDragOffset] = useState({ x: 0, y: 0 });
  const qtpRef = useRef<HTMLDivElement>(null);
  const [mounted, setMounted] = useState(false);

  useEffect(() => {
    setMounted(true);
  }, []);

  const containerRef = useRef<HTMLDivElement>(null);
  const [killSwitchActive, setKillSwitchActive] = useState(false);
  const [selectedIndex, setSelectedIndex] = useState('NIFTY');

  // Single MTM summary owner — passed down to AccountSummary and OngoingTradesTable
  const [mtmSummary, setMtmSummary] = useState<MtmSummaryData | null>(null);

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
  const dirtyAccountRef = useRef(false);

  // Live index prices — sourced from table-snapshot (single source of truth per CLAUDE.md)
  const [niftyPrice, setNiftyPrice] = useState<number | null>(null);
  const [niftyChangePercent, setNiftyChangePercent] = useState<number | null>(null);
  const [bankNiftyPrice, setBankNiftyPrice] = useState<number | null>(null);
  const [bankNiftyChangePercent, setBankNiftyChangePercent] = useState<number | null>(null);
  const [vixPrice, setVixPrice] = useState<number | null>(null);
  const [vixChangePercent, setVixChangePercent] = useState<number | null>(null);
  const [connected, setConnected] = useState(false);

  // Handle HDFC Sky OAuth callback: ?requestToken=xxx lands on this page
  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const requestToken = params.get('requestToken') || params.get('request_token');
    if (!requestToken) return;

    // Clean the URL immediately so it doesn't re-trigger on refresh
    window.history.replaceState({}, '', window.location.pathname);

    // Use relative URL so it goes through nginx → backend (works in both dev and prod)
    fetch(`/auth/exchange?token=${encodeURIComponent(requestToken)}`)
      .then((res) => res.json())
      .then((data) => {
        if (data.status === 'success') {
          console.log('HDFC Sky connected successfully');
          setConnected(true);
        } else {
          console.error('Token exchange failed:', data.message);
        }
      })
      .catch((err) => console.error('Token exchange error:', err));
  }, []);

  // Check broker auth connection — single source of truth, 5s poll matches Navbar
  useEffect(() => {
    const checkAuthStatus = async () => {
      try {
        const res = await fetch('/auth/status');
        const result = await res.json();
        setConnected(result.connected ?? false);
      } catch (error) {
        console.error('Error checking auth status:', error);
        setConnected(false);
      }
    };
    checkAuthStatus();
    const interval = setInterval(checkAuthStatus, 5000);
    return () => clearInterval(interval);
  }, []);

  // Single MTM summary fetch — shared by top bar, AccountSummary, OngoingTradesTable
  const refreshMtmSummary = async () => {
    try {
      const res = await fetch('/api/v1/mtm/summary?index=NIFTY');
      const data = await res.json();
      if (data.status === 'success') setMtmSummary(data.data);
    } catch { /* non-fatal */ }
  };

  useEffect(() => {
    refreshMtmSummary();
    const id = setInterval(refreshMtmSummary, 5000);
    return () => clearInterval(id);
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  // Sync account enabled toggle from shared snapshot — skip if user has unsaved changes
  useEffect(() => {
    if (!mtmSummary) return;
    if (dirtyAccountRef.current) return;
    setAccountTopCfg(c => ({ ...c, enabled: mtmSummary.account.protection.enabled }));
  }, [mtmSummary]);

  const saveAccountMtm = async () => {
    setSavingAccount(true);
    try {
      await fetch('/api/v1/mtm/config', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          index: 'NIFTY',
          scope: 'account',
          enabled: accountTopCfg.enabled,
          mtm_target: accountTopCfg.mtmTarget,
          trail_trigger: accountTopCfg.trailTrigger,
          trail_jump: accountTopCfg.trailJump,
          mtm_sl: accountTopCfg.mtmSl,
        }),
      });
      dirtyAccountRef.current = false;
      refreshMtmSummary();
    } finally {
      setSavingAccount(false);
    }
  };

  const resetAccountMtm = async () => {
    setResettingAccount(true);
    try {
      await fetch('/api/v1/mtm/reset?index=NIFTY&scope=account', { method: 'POST' });
      refreshMtmSummary();
    } finally {
      setResettingAccount(false);
    }
  };

  // Fetch index prices from table-snapshot — the single source of truth per CLAUDE.md.
  // NIFTY, BANKNIFTY, and VIX are all fetched by the backend and returned in the snapshot.
  useEffect(() => {
    const fetchNiftySpot = async () => {
      try {
        const res = await fetch('/api/v1/strategy/table-snapshot?index=NIFTY');
        const snap = await res.json();
        if (snap.status === 'success') {
          if (snap.data?.niftySpot != null) {
            setNiftyPrice(snap.data.niftySpot);
            setNiftyChangePercent(snap.data.niftyChangePercent ?? null);
          }
          setBankNiftyPrice(snap.data?.bankNiftySpot ?? null);
          setBankNiftyChangePercent(snap.data?.bankNiftyChangePercent ?? null);
          setVixPrice(snap.data?.vixPrice ?? null);
          setVixChangePercent(snap.data?.vixChangePercent ?? null);
        }
      } catch (error) {
        console.error('Error fetching index prices:', error);
      }
    };
    fetchNiftySpot();
    const interval = setInterval(fetchNiftySpot, 5000);
    return () => clearInterval(interval);
  }, []);

  // Fetch Strategy Status
  useEffect(() => {
    const fetchStatus = async () => {
      try {
        const res = await fetch(`/api/v1/strategy/status?index=${selectedIndex}`);
        const result = await res.json();
        if (result.status === 'success') {
          setStrategyStatus(result.data);
          setEngineRunning(result.data.engineRunning);
          if (result.data.config?.timeframe_minutes) {
            setTimeframe(result.data.config.timeframe_minutes.toString());
          }
        }
      } catch (error) {
        console.error('Error fetching strategy status:', error);
      }
    };
    fetchStatus();
    const interval = setInterval(fetchStatus, 2000);
    return () => clearInterval(interval);
  }, [selectedIndex]);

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
    if (strategyStatus?.activeTrades > 0) {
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

  const _qtpSelectedGroups = () => {
    const groups = strikesByIndex[qtpIndex] ?? [];
    const selected = new Set<string>();
    for (const group of groups) {
      if (group.strikes.some(s => qtpSelectedStrikes[s])) selected.add(group.group);
    }
    return selected;
  };

  const handleQTPEntry = async (direction: 'LONG' | 'SHORT') => {
    if (qtpSubmitting) return;

    if (qtpTriggerEnabled) {
      setQtpResult('❌ Trigger price PAPER simulation not implemented yet.');
      return;
    }

    const selectedGroups = _qtpSelectedGroups();
    if (selectedGroups.size === 0) {
      setQtpResult('❌ Select at least one strike before entering.');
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

    for (const label of selectedGroups) {
      try {
        const body: Record<string, unknown> = {
          index: qtpIndex, label, direction, source: 'QTP',
          price_mode: qtpMarketPrice ? 'MARKET' : 'LIMIT',
          market_protection: qtpMarketProtection,
          lots: lotsVal,
        };
        if (!qtpMarketPrice && qtpPrice) body.price = parseFloat(qtpPrice);
        const res = await fetch('/api/v1/manual-trades/entry', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        });
        const data = await res.json();
        if (data.status === 'success') {
          created.push(`${label} @ ₹${data.data.entry_price}`);
        } else {
          errors.push(`${label}: ${data.detail || data.message || 'Error'}`);
        }
      } catch {
        errors.push(`${label}: network error`);
      }
    }

    if (created.length > 0) setQtpResult(`✅ PAPER ${direction} — ${created.join(', ')}`);
    if (errors.length > 0) setQtpResult(prev => `${prev ? prev + '\n' : ''}❌ ${errors.join('; ')}`);
    setQtpSubmitting(false);
  };

  const handleQTPExit = async (direction: 'LONG' | 'SHORT') => {
    if (qtpSubmitting) return;

    if (qtpTriggerEnabled) {
      setQtpResult('❌ Trigger price PAPER simulation not implemented yet.');
      return;
    }

    const selectedGroups = _qtpSelectedGroups();
    if (selectedGroups.size === 0) {
      setQtpResult(`❌ Select at least one strike before ${direction === 'LONG' ? 'LX' : 'SX'}.`);
      return;
    }

    setQtpSubmitting(true);
    setQtpResult(null);
    const closed: string[] = [];
    const errors: string[] = [];

    for (const label of selectedGroups) {
      try {
        const body: Record<string, unknown> = {
          index: qtpIndex, label, direction, source: 'QTP',
          price_mode: qtpMarketPrice ? 'MARKET' : 'LIMIT',
          market_protection: qtpMarketProtection,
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
          closed.push(`${label} @ ₹${ct[0]?.exit_price} (P&L ₹${ct[0]?.realized_pnl})`);
        } else {
          errors.push(`${label}: ${data.detail || data.message || 'Error'}`);
        }
      } catch {
        errors.push(`${label}: network error`);
      }
    }

    if (closed.length > 0) setQtpResult(`✅ PAPER ${direction === 'LONG' ? 'LX' : 'SX'} — ${closed.join(', ')}`);
    if (errors.length > 0) setQtpResult(prev => `${prev ? prev + '\n' : ''}❌ ${errors.join('; ')}`);
    setQtpSubmitting(false);
  };

  if (!mounted) {
    return null; // Prevent hydration mismatch
  }

  return (
    <MainLayout>
      <div
        className="bg-[#0b1220] min-h-screen text-white p-1 select-none"
        onMouseMove={handleMouseMove}
        onMouseUp={handleMouseUp}
        onMouseLeave={handleMouseUp}
      >

        {/* Header Controls */}
        <div className="mb-2 flex flex-wrap gap-3 items-center justify-between">
          <div className="flex items-center gap-4">
            {/* Status Bar - moved from bottom */}
            <div className="flex items-center gap-4 text-xs text-gray-400">
              <span>📅 {mounted ? new Date().toLocaleDateString('en-GB') : '--'}</span>
              <span>🕐 Last Data: {strategyStatus === null ? '--:--:--' : formatLastData(strategyStatus?.lastDataReceivedAt)}</span>
              <div className="flex items-center gap-1">
                <div className={`w-2 h-2 rounded-full ${connected ? 'bg-green-500' : 'bg-red-500'}`}></div>
                <span className={connected ? 'text-green-400' : 'text-red-400'}>
                  {connected ? 'Connected' : 'Disconnected'}
                </span>
              </div>
            </div>
            <div className="hidden lg:flex items-center gap-4 text-xs">
              <span className="text-white">NIFTY:{' '}
                {niftyPrice ? (
                  <span className={niftyChangePercent !== null && niftyChangePercent >= 0 ? 'text-green-400' : 'text-red-400'}>
                    {niftyPrice.toLocaleString('en-IN')} ({niftyChangePercent !== null && niftyChangePercent >= 0 ? '+' : ''}{niftyChangePercent ?? 0}%)
                  </span>
                ) : (
                  <span className="text-gray-500">--</span>
                )}
              </span>

              {/* Status Badge */}
              <div className="flex items-center gap-2">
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
                    <span className="flex items-center gap-1 bg-green-600/20 text-green-400 px-2 py-0.5 rounded border border-green-600/30 font-bold" title="Engine active — PAPER simulation with live market data. No real broker orders are placed.">
                      ● PAPER · Live Data
                    </span>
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
              </div>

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

              <span className="text-white">BANK NIFTY: <span className={bankNiftyPrice ? "text-blue-400 font-bold" : "text-gray-500"}>{bankNiftyPrice?.toLocaleString('en-IN') || '--'}</span></span>
              <span className="text-white">VIX: <span className={vixPrice ? "text-orange-400 font-bold" : "text-gray-500"}>{vixPrice?.toFixed(2) || '--'}</span></span>
            </div>

            {/* View Switcher */}
            <div className="hidden lg:flex gap-1 bg-gray-800 rounded-lg p-1">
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
          </div>
        </div>

        {/* NEW Startup Orchestrator - One-Click Beginner Flow */}
        <div className="mb-6">
          <StartupOrchestrator
            selectedIndex={selectedIndex}
            onStatusChange={(running) => setEngineRunning(running)}
          />
        </div>

        {/* Auto Action Buttons - Desktop (below header) */}
        <div className="hidden lg:flex flex-wrap gap-2 mb-2 items-center">
          {/* Index Selector */}
          <div className="flex gap-1 bg-gray-800 rounded-lg p-1">
            {['NIFTY', 'SENSEX', 'BANKNIFTY'].map((index) => (
              <button
                key={index}
                onClick={() => setSelectedIndex(index)}
                className={`px-3 py-1 text-sm font-medium rounded-md transition-colors ${selectedIndex === index
                    ? 'bg-blue-600 text-white'
                    : 'text-gray-300 hover:text-white hover:bg-gray-700'
                  }`}
              >
                {index}
              </button>
            ))}
          </div>


          {/* Square Off All */}
          <button
            disabled
            title="Paper square-off backend ownership pending. No broker orders are placed."
            className="px-4 py-2 bg-orange-600/40 text-orange-300/60 rounded text-sm flex items-center gap-2 cursor-not-allowed opacity-50"
          >
            ⚡ Square Off All
          </button>

          {/* ACCOUNT MTM Protection — editable; Strategy+Manual/QTP combined */}
          <div className="px-3 py-2 bg-gray-700 rounded text-xs min-w-0">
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
                className="px-2 py-0.5 bg-blue-700 hover:bg-blue-600 text-white rounded text-[9px] font-bold disabled:opacity-50"
              >
                {savingAccount ? '…' : 'SAVE'}
              </button>
              <button
                onClick={resetAccountMtm}
                disabled={resettingAccount}
                className="px-2 py-0.5 bg-gray-600 hover:bg-gray-500 text-gray-300 rounded text-[9px] disabled:opacity-50"
                title="Reset ACCOUNT MTM state (clears halt, peak, stop)"
              >
                {resettingAccount ? '…' : 'RESET'}
              </button>
            </div>
          </div>

          {/* QTP Button */}
          <button
            onClick={() => {
              setQtpPosition({ x: window.innerWidth / 2 - 350, y: window.innerHeight / 2 - 250 });
              setShowQTPPopup(true);
            }}
            title="Future PAPER manual entry panel. LIVE orders are not supported yet."
            className="px-4 py-2 bg-purple-600 hover:bg-purple-700 text-white rounded text-sm transition-colors flex items-center gap-2"
          >
            🎯 QTP
          </button>

          <button
            disabled
            title="Future action: requests fresh backend market-data snapshot. Does not restart engine or change trades."
            className="px-4 py-2 bg-gray-600/40 text-gray-400/60 rounded text-sm flex items-center gap-2 cursor-not-allowed opacity-50"
          >
            🔄 Refresh Market Data
          </button>
        </div>

        {/* Mobile Dashboard Component */}
        <MobileTradingDashboard />

        {/* Desktop Layout */}
        <div className="hidden lg:block">
          {activeTab === 'dashboard' ? (
            <>
              {/* Trading Tables Section */}
              <div>
                {/* Strike Prices Table and Account Summary - Side by Side */}
                <div className="flex gap-2 mb-2">
                  {/* Strike Prices Table - Left (60%) */}
                  <div ref={containerRef} className="w-[60%]">
                    <StrikePricesTable />
                  </div>

                  {/* Account Summary - Right (40%) */}
                  <div className="w-[40%]">
                    <AccountSummary
                      mtmSummary={mtmSummary}
                      refreshMtmSummary={refreshMtmSummary}
                    />
                  </div>
                </div>

                {/* Ongoing Trades Table */}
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
                <div className="animate-in fade-in slide-in-from-bottom-4 duration-500">
                  <ValidationDashboard indexName={selectedIndex} />
                </div>
              )}
            </>
          )}
        </div>

        {/* QTP Popup - Only closes on X button, Draggable */}
        {showQTPPopup && (
          <div
            ref={qtpRef}
            className="fixed bg-gray-800 border border-gray-600 rounded-lg w-full max-w-3xl max-h-[90vh] overflow-y-auto z-50 shadow-2xl"
            style={{
              left: qtpPosition.x,
              top: qtpPosition.y,
              cursor: qtpDragging ? 'grabbing' : 'default'
            }}
            onClick={(e) => e.stopPropagation()}
          >
            {/* Draggable Header */}
            <div
              className="flex justify-between items-center p-4 border-b border-gray-600 cursor-grab active:cursor-grabbing bg-gray-700 rounded-t-lg"
              onMouseDown={handleQtpMouseDown}
            >
              <h3 className="text-white font-bold text-lg">🎯 Quick Trade Panel (QTP)</h3>
              <div className="flex gap-2">
                <button
                  onClick={() => setActiveTab('validation')}
                  className={`px-4 py-2 rounded-lg text-sm font-medium transition-all ${activeTab === 'validation' ? 'bg-orange-600 text-white shadow-lg shadow-orange-900/20' : 'text-gray-400 hover:text-white'}`}
                >
                  Validation
                </button>
                <button
                  onClick={() => setShowQTPPopup(false)}
                  className="text-gray-400 hover:text-white text-2xl font-bold px-2 py-1 hover:bg-gray-600 rounded"
                >
                  ✕
                </button>
              </div>
            </div>

            <div className="p-6">
              <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
                {/* Left Column: Strategy Configuration */}
                <div className="space-y-4">
                  {/* Action Buttons - LE/LX/SE/SX */}
                  <div>
                    <label className="block text-sm text-gray-300 mb-2 font-bold">Select Entry/Exit Action</label>
                    <p className="text-xs text-amber-400/80 mb-2">PAPER entry — no broker order is placed.</p>
                    {qtpResult && (
                      <p className="text-xs font-semibold mb-2 whitespace-pre-line">{qtpResult}</p>
                    )}
                    <div className="grid grid-cols-2 gap-2">
                      <button
                        onClick={() => handleQTPEntry('LONG')}
                        disabled={qtpSubmitting}
                        title="Creates a PAPER manual long entry. No broker order is placed."
                        className="bg-green-600 hover:bg-green-700 disabled:opacity-50 disabled:cursor-not-allowed text-white py-3 rounded font-bold text-sm transition-colors"
                      >
                        🟢 LE (Long Entry)
                      </button>
                      <button
                        onClick={() => handleQTPExit('LONG')}
                        disabled={qtpSubmitting}
                        title="Closes active PAPER long trade at current backend LTP. No broker order is placed."
                        className="bg-green-700/60 hover:bg-green-700 disabled:opacity-50 disabled:cursor-not-allowed text-white py-3 rounded font-bold text-sm transition-colors"
                      >
                        🟢 LX (Long Exit)
                      </button>
                      <button
                        onClick={() => handleQTPEntry('SHORT')}
                        disabled={qtpSubmitting}
                        title="Creates a PAPER manual short entry. No broker order is placed."
                        className="bg-red-600 hover:bg-red-700 disabled:opacity-50 disabled:cursor-not-allowed text-white py-3 rounded font-bold text-sm transition-colors"
                      >
                        🔴 SE (Short Entry)
                      </button>
                      <button
                        onClick={() => handleQTPExit('SHORT')}
                        disabled={qtpSubmitting}
                        title="Closes active PAPER short trade at current backend LTP. No broker order is placed."
                        className="bg-red-700/60 hover:bg-red-700 disabled:opacity-50 disabled:cursor-not-allowed text-white py-3 rounded font-bold text-sm transition-colors"
                      >
                        🔴 SX (Short Exit)
                      </button>
                    </div>
                  </div>

                  {/* Index Selection */}
                  <div>
                    <label className="block text-sm text-gray-300 mb-2 font-bold">Select Index</label>
                    <select
                      value={qtpIndex}
                      onChange={(e) => {
                        setQTPIndex(e.target.value);
                        setQtpSelectedStrikes({});
                      }}
                      className="w-full bg-gray-700 border border-gray-600 rounded px-3 py-2 text-white focus:outline-none focus:border-blue-400"
                    >
                      <option value="NIFTY">NIFTY</option>
                      <option value="BANKNIFTY">BANKNIFTY</option>
                      <option value="FINNIFTY">FINNIFTY</option>
                    </select>
                  </div>

                  {/* Qty and Price Fields */}
                  <div className="grid grid-cols-2 gap-3">
                    <div>
                      <label className="block text-sm text-gray-300 mb-2 font-bold">Lots</label>
                      <input
                        type="number"
                        value={qtpQty}
                        onChange={(e) => setQtpQty(e.target.value)}
                        min="1"
                        className="w-full bg-gray-700 border border-gray-600 rounded px-3 py-2 text-white focus:outline-none focus:border-blue-400"
                        placeholder="Lots"
                      />
                    </div>
                    <div>
                      <label className="block text-sm text-gray-300 mb-2 font-bold">Price</label>
                      <input
                        type="number"
                        value={qtpPrice}
                        onChange={(e) => setQtpPrice(e.target.value)}
                        disabled={qtpMarketPrice}
                        className={`w-full bg-gray-700 border border-gray-600 rounded px-3 py-2 text-white focus:outline-none focus:border-blue-400 ${qtpMarketPrice ? 'opacity-50 cursor-not-allowed' : ''}`}
                        placeholder="Enter price"
                      />
                    </div>
                  </div>

                  {/* Market Price & Market Protection Checkboxes */}
                  <div className="flex flex-col gap-2">
                    <label className="flex items-center space-x-2 cursor-pointer">
                      <input
                        type="checkbox"
                        checked={qtpMarketPrice}
                        onChange={(e) => setQtpMarketPrice(e.target.checked)}
                        className="w-4 h-4 accent-blue-500"
                      />
                      <span className="text-sm text-gray-300">Market Price</span>
                    </label>
                    <label className="flex items-center space-x-2 cursor-pointer" title="Paper-only flag. Broker market protection applies only in future LIVE mode.">
                      <input
                        type="checkbox"
                        checked={qtpMarketProtection}
                        onChange={(e) => setQtpMarketProtection(e.target.checked)}
                        className="w-4 h-4 accent-blue-500"
                      />
                      <span className="text-sm text-gray-300">Market Protection</span>
                    </label>
                  </div>

                  {/* Trigger Price Checkbox and Input */}
                  <div>
                    <label className="flex items-center space-x-2 cursor-pointer mb-2">
                      <input
                        type="checkbox"
                        checked={qtpTriggerEnabled}
                        onChange={(e) => setQtpTriggerEnabled(e.target.checked)}
                        className="w-4 h-4 accent-blue-500"
                      />
                      <span className="text-sm text-gray-300 font-bold">Trigger Price</span>
                    </label>
                    {qtpTriggerEnabled && (
                      <input
                        type="number"
                        value={qtpTriggerPrice}
                        onChange={(e) => setQtpTriggerPrice(e.target.value)}
                        className="w-full bg-gray-700 border border-gray-600 rounded px-3 py-2 text-white focus:outline-none focus:border-blue-400"
                        placeholder="Enter trigger price"
                      />
                    )}
                  </div>
                </div>

                {/* Right Column: Strike Selection (10 strikes in S1-S5 groups) */}
                <div>
                  <label className="block text-sm text-gray-300 mb-2 font-bold">Select Strike Prices ({qtpIndex}) - S1 to S5</label>
                  <div className="bg-gray-700 p-3 rounded max-h-64 overflow-y-auto space-y-3">
                    {strikesByIndex[qtpIndex]?.map((group) => (
                      <div key={group.group} className="border-b border-gray-600 pb-2 last:border-b-0">
                        <div className="text-xs text-blue-400 font-bold mb-1">{group.group}</div>
                        <div className="grid grid-cols-2 gap-2">
                          {group.strikes.map((strike) => (
                            <label
                              key={strike}
                              className={`flex items-center space-x-2 p-2 rounded cursor-pointer transition-colors ${qtpSelectedStrikes[strike] ? 'bg-blue-600' : 'bg-gray-600 hover:bg-gray-500'
                                }`}
                            >
                              <input
                                type="checkbox"
                                checked={qtpSelectedStrikes[strike] || false}
                                onChange={(e) => setQtpSelectedStrikes(prev => ({ ...prev, [strike]: e.target.checked }))}
                                className="w-4 h-4 accent-blue-500"
                              />
                              <span className="text-sm text-white font-mono">{strike}</span>
                            </label>
                          ))}
                        </div>
                      </div>
                    ))}
                  </div>
                  <div className="text-xs text-gray-400 mt-2">
                    Selected: {Object.values(qtpSelectedStrikes).filter(v => v).length} / 10 strikes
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
