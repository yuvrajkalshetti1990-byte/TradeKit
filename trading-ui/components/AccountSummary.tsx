'use client'

import React, { useState, useEffect, useRef, useCallback } from 'react';
import { Shield } from 'lucide-react';
import { useStrategyTrades } from '@/providers/StrategyProvider';
import { getStrategyTrades } from '@/services/strategy';

// Public, masked broker account shape from GET /api/v1/broker/accounts.
// Owned by Settings > Broker Routing. No secrets/tokens are ever read here.
interface BrokerAccount {
  id: string;
  broker: string;
  accountName: string;
  clientId?: string;
  enabled?: boolean;
  tokenStatus?: string;
  lastValidatedAt?: string | null;
}

interface TradeRow {
  strike: string;
  entry: string;
  exit: string;
  lots: string;
  price: string;
  pts: string;
  pnl: string;
  trigger: string;
  s: string;
  b: string;
  slTrgt: string;
  isPositive: boolean;
  ceStrike: string;
  peStrike: string;
  cePrice: string;
  pePrice: string;
  tradeId: string | null;
  isActive: boolean;
}

interface RawTrade {
  active: boolean;
  tradeId?: string;
  floatingPnl?: number;
  realizedPnl?: number;
  direction?: string;
  entryPrice?: number | string;
  currentPrice?: number | string;
  exitPrice?: number | string;
  strikeLabel?: string;
  strikePrice?: number | string;
  entryTime?: string;
  exitTime?: string;
  lots?: number;
  exitReason?: string;
  optionType?: string;
  slSafe?: boolean;
  trailingSLLevel?: number;
}

interface ScopedProtection {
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

interface MtmStrategyBucket {
  realized: number;
  floating: number;
  total: number;
  activeCount: number;
  priceReliable: boolean;
  protection: ScopedProtection;
  savedConfig: MtmSavedConfig;
}

interface MtmManualBucket {
  realized: number;
  floating: number;
  total: number;
  activeCount: number;
  closedCount: number;
  storage: string;
  restartSafe: boolean;
  priceReliable: boolean;
  protection: ScopedProtection;
}

interface MtmAccountBucket {
  realized: number;
  floating: number;
  totalMtm: number;
  priceReliable: boolean;
  protection: ScopedProtection;
}

interface MtmSummary {
  index: string;
  date: string;
  executionMode: string;
  strategy: MtmStrategyBucket;
  manual: MtmManualBucket;
  account: MtmAccountBucket;
  warnings: string[];
}

interface MtmSavedConfig {
  enabled: boolean;
  mtmTarget: number | null;
  trailTrigger: number | null;
  trailJump: number | null;
  mtmSl: number | null;
}

interface ScopedMtmCfg {
  enabled: boolean;
  mtmTarget: number | null;
  trailTrigger: number | null;
  trailJump: number | null;
  mtmSl: number;
}

const defaultScopeCfg = (): ScopedMtmCfg => ({
  enabled: false,
  mtmTarget: null,
  trailTrigger: null,
  trailJump: null,
  mtmSl: 0,
});

const TRIG_LABELS: Record<string, string> = {
  LIVE: 'Running',
  STRUCTURE_BREAK: 'Trend Broken',
  SIGNAL_EXIT: 'Signal Reversal',
  FIXED_SL: 'Stop Loss Hit',
  FIXED_TARGET: 'Target Hit',
  TRAILING_SL: 'Trailing Stop Hit',
  TIME_EXIT: 'Time Exit',
  MANUAL_EXIT: 'Manual Exit',
  KILL_SWITCH: 'Emergency Exit',
};

function formatTrig(raw: string | null | undefined): string {
  if (!raw) return '-';
  return TRIG_LABELS[raw] ?? raw;
}

function getPnlValue(value: string | number | null | undefined): number {
  const n = typeof value === 'number' ? value : parseFloat(String(value ?? '0'));
  return Number.isFinite(n) ? n : 0;
}

function getPnlClass(value: string | number | null | undefined): 'bull' | 'bear' | 'neutral' {
  const n = getPnlValue(value);
  if (n > 0) return 'bull';
  if (n < 0) return 'bear';
  return 'neutral';
}

function getPnlTextClass(value: string | number | null | undefined): string {
  const tone = getPnlClass(value);
  if (tone === 'bull') return 'text-green-400';
  if (tone === 'bear') return 'text-red-400';
  return 'text-gray-400';
}

function formatPnlCurrency(value: string | number | null | undefined): string {
  const n = getPnlValue(value);
  const formatted = Math.abs(n).toLocaleString('en-IN', { maximumFractionDigits: 2 });
  if (n > 0) return `+₹${formatted}`;
  if (n < 0) return `-₹${formatted}`;
  return `₹${formatted}`;
}

// Minimal shape of /api/v1/strategy/status consumed for capital/day-P&L stats.
// Provided by the parent (page.tsx) which already polls /strategy/status, so this
// component no longer polls that endpoint itself (SPEC-5 Change B).
interface StrategyStatusLite {
  engineRunning?: boolean;
  account?: {
    initialCapital?: number;
    totalPnl?: number;
    currentCapital?: number;
    historicalPnl?: string[];
  };
  daily?: {
    realizedPnl?: number;
    floatingPnl?: number;
  };
}

const AccountSummary = ({
  className = "",
  index = "NIFTY",
  mtmSummary = null,
  refreshMtmSummary = () => {},
  strategyStatus = null,
}: {
  className?: string;
  index?: string;
  mtmSummary?: MtmSummary | null;
  refreshMtmSummary?: () => void;
  strategyStatus?: StrategyStatusLite | null;
}) => {
  const [mounted, setMounted] = useState(false);
  const [strategyCfg, setStrategyCfg] = useState<ScopedMtmCfg>(defaultScopeCfg());
  const [savingScope, setSavingScope] = useState<string | null>(null);
  const [resettingScope, setResettingScope] = useState<string | null>(null);
  const [saveStrategyError, setSaveStrategyError] = useState<string | null>(null);
  const dirtyStrategyRef = useRef(false);
  // Broker accounts are owned by Settings > Broker Routing. This component only
  // READS the masked/public list from /api/v1/broker/accounts — it never creates,
  // edits, or stores broker accounts (and never holds any secret/token).
  const [accounts, setAccounts] = useState<BrokerAccount[]>([]);
  const [accountsLoaded, setAccountsLoaded] = useState(false);
  const [activeAccountId, setActiveAccountId] = useState<string>('');
  
  // Trigger popup state
  const [triggerPopup, setTriggerPopup] = useState<{
    show: boolean;
    index: number;
    trigger: string;
    strike: string;
    price: string;
    ceStrike: string;
    peStrike: string;
    cePrice: string;
    pePrice: string;
    position: { x: number; y: number };
  } | null>(null);
  const [triggerCallPut, setTriggerCallPut] = useState({ call: true, put: false });
  
  // Draggable popup state
  const [popupPosition, setPopupPosition] = useState({ x: 0, y: 0 });
  const [isDragging, setIsDragging] = useState(false);
  const [dragOffset, setDragOffset] = useState({ x: 0, y: 0 });
  const popupRef = useRef<HTMLDivElement>(null);
  
  // Handle dragging
  const handleMouseDown = (e: React.MouseEvent) => {
    if (popupRef.current) {
      const rect = popupRef.current.getBoundingClientRect();
      setDragOffset({
        x: e.clientX - rect.left,
        y: e.clientY - rect.top
      });
      setIsDragging(true);
    }
  };

  useEffect(() => {
    const handleMouseMove = (e: MouseEvent) => {
      if (isDragging) {
        setPopupPosition({
          x: e.clientX - dragOffset.x,
          y: e.clientY - dragOffset.y
        });
      }
    };

    const handleMouseUp = () => {
      setIsDragging(false);
    };

    if (isDragging) {
      document.addEventListener('mousemove', handleMouseMove);
      document.addEventListener('mouseup', handleMouseUp);
    }

    return () => {
      document.removeEventListener('mousemove', handleMouseMove);
      document.removeEventListener('mouseup', handleMouseUp);
    };
  }, [isDragging, dragOffset]);

  // Set initial popup position when it opens
  useEffect(() => {
    if (triggerPopup?.show) {
      setPopupPosition(triggerPopup.position);
    }
  }, [triggerPopup?.show]);
  
  useEffect(() => {
    setMounted(true);
  }, []);

  const [tradeData, setTradeData] = useState<TradeRow[]>([]);
  const [bookingId, setBookingId] = useState<string | null>(null);
  const [bookResult, setBookResult] = useState<string | null>(null);

  // PNL-B: per-row (trade-keyed) PAPER SL/TARGET controls. Backend is source of
  // truth; dirty ref prevents the 5s poll from clobbering unsaved edits.
  const [rowRisk, setRowRisk] = useState<Record<string, { sl: string; target: string }>>({});
  const [rowRiskErr, setRowRiskErr] = useState<Record<string, string>>({});
  const [rowRiskSaving, setRowRiskSaving] = useState<string | null>(null);
  const dirtyRowRiskRef = useRef<Set<string>>(new Set());
  const [stats, setStats] = useState({
    capital: '0',
    dayPnl: '0',
    totalPnl: '0',
    margin: '0',
    hist: [] as string[]
  });
  const [engineRunning, setEngineRunning] = useState(false);
  const [isProcessing, setIsProcessing] = useState(false);

  // Hydrate all strategy MTM config from savedConfig on poll — skip if user has unsaved changes
  useEffect(() => {
    if (!mtmSummary) return;
    if (dirtyStrategyRef.current) return;
    const sc = mtmSummary.strategy.savedConfig;
    setStrategyCfg({
      enabled: sc?.enabled ?? mtmSummary.strategy.protection.enabled,
      mtmTarget: sc?.mtmTarget ?? null,
      trailTrigger: sc?.trailTrigger ?? null,
      trailJump: sc?.trailJump ?? null,
      mtmSl: sc?.mtmSl ?? 0,
    });
  }, [mtmSummary]);

  const saveMtmConfig = async (scope: string, cfg: ScopedMtmCfg) => {
    setSavingScope(scope);
    setSaveStrategyError(null);
    try {
      const res = await fetch('/api/v1/mtm/config', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          index,
          scope,
          enabled: cfg.enabled,
          mtm_target: cfg.mtmTarget,
          trail_trigger: cfg.trailTrigger,
          trail_jump: cfg.trailJump,
          mtm_sl: cfg.mtmSl,
        }),
      });
      let data: Record<string, unknown> | null = null;
      try { data = await res.json(); } catch { /* non-JSON */ }
      if (!res.ok) {
        setSaveStrategyError((data?.detail as string) || (data?.message as string) || `Save failed (${res.status})`);
        return;
      }
      dirtyStrategyRef.current = false;
      refreshMtmSummary();
    } catch {
      setSaveStrategyError('Network error — backend unreachable');
    } finally {
      setSavingScope(null);
    }
  };

  const resetMtm = async (scope: string) => {
    setResettingScope(scope);
    try {
      const res = await fetch(`/api/v1/mtm/reset?index=${index}&scope=${scope}`, { method: 'POST' });
      if (res.ok) {
        dirtyStrategyRef.current = false;
        setSaveStrategyError(null);
        setStrategyCfg((c: ScopedMtmCfg) => ({ ...c, mtmTarget: null, trailTrigger: null, trailJump: null, mtmSl: 0 }));
        refreshMtmSummary();
      }
    } finally {
      setResettingScope(null);
    }
  };

  // Phase 3: the trades poll moved to StrategyProvider (single 5s owner). This
  // maps whatever rows it receives — the mapping is unchanged. `fetchLiveTrades`
  // below survives only as the immediate post-mutation refresh (BOOK / save),
  // and it now goes through the strategy service rather than a raw fetch.
  const applyTrades = useCallback(async (rawTrades: RawTrade[]) => {
    try {
        const mapped = (rawTrades || []).map((t: RawTrade) => {
          const pnl = t.active ? (t.floatingPnl || 0) : (t.realizedPnl || 0);
          const ptsVal = t.active
            ? (t.direction === 'SHORT'
                ? (Number(t.entryPrice) - Number(t.currentPrice))
                : (Number(t.currentPrice) - Number(t.entryPrice)))
            : (t.direction === 'SHORT'
                ? (Number(t.entryPrice) - Number(t.exitPrice))
                : (Number(t.exitPrice) - Number(t.entryPrice)));
          return {
            strike: `${t.strikeLabel || t.strikePrice || '-'} ${t.direction || ''}`.trim(),
            entry: t.entryTime ? t.entryTime.split('T')[1]?.substring(0, 8) : '-',
            exit: t.exitTime ? t.exitTime.split('T')[1]?.substring(0, 8) : (t.active ? 'OPEN' : '-'),
            lots: String(t.lots || 1),
            price: t.entryPrice != null ? Number(t.entryPrice).toFixed(2) : '0.00',
            pts: ptsVal >= 0 ? `+${ptsVal.toFixed(1)}` : ptsVal.toFixed(1),
            pnl: pnl > 0 ? `+${Math.round(pnl)}` : String(Math.round(pnl)),
            trigger: formatTrig(t.exitReason || (t.active ? 'LIVE' : undefined)),
            s: t.direction === 'SHORT' ? '1' : '0',
            b: t.direction === 'LONG' ? '1' : '0',
            slTrgt: `${t.slSafe ? 'SL✓' : '-'}/${(t.trailingSLLevel ?? 0) > 0 ? Number(t.trailingSLLevel).toFixed(0) : '-'}`,
            isPositive: pnl >= 0,
            ceStrike: t.optionType === 'CE' ? String(t.strikePrice) : '-',
            peStrike: t.optionType === 'PE' ? String(t.strikePrice) : '-',
            cePrice: t.optionType === 'CE' ? Number(t.entryPrice).toFixed(2) : '-',
            pePrice: t.optionType === 'PE' ? Number(t.entryPrice).toFixed(2) : '-',
            tradeId: t.tradeId || null,
            isActive: t.active || false,
          };
        });
        setTradeData(mapped);

        // PNL-B: hydrate per-row SL/TARGET for ACTIVE trades from backend.
        // Skip rows the user is currently editing (dirty ref) so the poll
        // never overwrites unsaved input.
        const activeIds: string[] = mapped
          .filter((m: TradeRow) => m.isActive && m.tradeId)
          .map((m: TradeRow) => m.tradeId as string);
        if (activeIds.length > 0) {
          const results = await Promise.all(
            activeIds.map(async (id: string) => {
              try {
                const r = await fetch(`/api/v1/strategy/trades/${id}/risk-controls`);
                if (!r.ok) return null;
                const j = await r.json();
                return { id, sl: j.sl, target: j.target };
              } catch {
                return null;
              }
            })
          );
          setRowRisk((prev) => {
            const next = { ...prev };
            for (const res of results) {
              if (!res) continue;
              if (dirtyRowRiskRef.current.has(res.id)) continue; // don't clobber edits
              next[res.id] = {
                sl: res.sl != null ? String(res.sl) : '',
                target: res.target != null ? String(res.target) : '',
              };
            }
            // Drop entries for trades no longer active.
            for (const key of Object.keys(next)) {
              if (!activeIds.includes(key)) delete next[key];
            }
            return next;
          });
        }
    } catch (err) {
      console.error('Error mapping trade data:', err);
    }
  }, []);

  // Provider owns the poll; this component renders what arrives.
  const providerTrades = useStrategyTrades();
  useEffect(() => {
    if (!providerTrades) return;
    void applyTrades(providerTrades as RawTrade[]);
  }, [providerTrades, applyTrades]);

  /** Immediate refresh after a mutation (BOOK / save) — not a poll. */
  const fetchLiveTrades = async () => {
    const json = await getStrategyTrades(index);
    if (json?.status === 'success') {
      await applyTrades((json.data?.trades ?? []) as RawTrade[]);
    }
  };

  // SPEC-5 Change B: capital/day-P&L stats + engineRunning are derived from the
  // strategyStatus prop (page.tsx already polls /api/v1/strategy/status) instead
  // of a second poll of the same endpoint here.
  useEffect(() => {
    if (!strategyStatus) return;
    const acc = strategyStatus.account || {};
    const daily = strategyStatus.daily || {};
    setStats({
      capital: String(acc.initialCapital || '0'),
      dayPnl: String(((daily.realizedPnl || 0) + (daily.floatingPnl || 0)).toFixed(0)),
      totalPnl: String((acc.totalPnl || 0).toFixed(0)),
      margin: String(acc.currentCapital || acc.initialCapital || '0'),
      hist: acc.historicalPnl || []
    });
    setEngineRunning(strategyStatus.engineRunning || false);
  }, [strategyStatus]);

  // Read-only: load masked broker accounts from Broker Routing. No creation,
  // no secrets, no broker order calls. Falls back cleanly if the selected
  // account disappears or none are configured. Must run BEFORE the `!mounted`
  // early return below — otherwise hook order changes between renders (React #310).
  useEffect(() => {
    let cancelled = false;
    fetch('/api/v1/broker/accounts')
      .then((r) => r.json())
      .then((j) => {
        if (cancelled) return;
        const list: BrokerAccount[] = Array.isArray(j?.data) ? j.data : [];
        setAccounts(list);
        setActiveAccountId((prev) =>
          list.some((a) => a.id === prev) ? prev : (list[0]?.id ?? '')
        );
        setAccountsLoaded(true);
      })
      .catch(() => {
        if (!cancelled) setAccountsLoaded(true);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  const handleBook = async (tradeId: string, label: string) => {
    if (bookingId) return;
    setBookingId(tradeId);
    setBookResult(null);
    try {
      const res = await fetch(`/api/v1/strategy/trades/${tradeId}/book`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ index }),
      });
      const data = await res.json();
      if (data.status === 'success') {
        const d = data.data;
        setBookResult(`✅ ${label} booked @ ₹${d.exit_price} · P&L ₹${d.realized_pnl}`);
        await fetchLiveTrades();
      } else {
        setBookResult(`❌ ${data.detail || data.message || 'Book failed'}`);
      }
    } catch {
      setBookResult('❌ Network error — backend unreachable');
    } finally {
      setBookingId(null);
    }
  };

  // PNL-B handlers — backend is source of truth (no frontend-only persistence).
  const setRowRiskField = (tradeId: string, field: 'sl' | 'target', value: string) => {
    dirtyRowRiskRef.current.add(tradeId);
    setRowRisk((prev) => ({
      ...prev,
      [tradeId]: { sl: prev[tradeId]?.sl ?? '', target: prev[tradeId]?.target ?? '', [field]: value },
    }));
  };

  const saveRowRisk = async (tradeId: string) => {
    if (rowRiskSaving) return;
    const row = rowRisk[tradeId] || { sl: '', target: '' };
    const slStr = row.sl.trim();
    const tgtStr = row.target.trim();

    // SL: empty = clear (null); else any finite number (neg/zero/pos allowed).
    let sl: number | null = null;
    if (slStr !== '') {
      const v = Number(slStr);
      if (!Number.isFinite(v)) {
        setRowRiskErr((e) => ({ ...e, [tradeId]: 'SL must be a number' }));
        return;
      }
      sl = v;
    }
    // TARGET: empty = clear (null); else must be > 0.
    let target: number | null = null;
    if (tgtStr !== '') {
      const v = Number(tgtStr);
      if (!Number.isFinite(v)) {
        setRowRiskErr((e) => ({ ...e, [tradeId]: 'Target must be a number' }));
        return;
      }
      if (v <= 0) {
        setRowRiskErr((e) => ({ ...e, [tradeId]: 'Target must be > 0' }));
        return;
      }
      target = v;
    }

    setRowRiskErr((e) => ({ ...e, [tradeId]: '' }));
    setRowRiskSaving(tradeId);
    try {
      const res = await fetch(`/api/v1/strategy/trades/${tradeId}/risk-controls`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ sl, target }),
      });
      const data = await res.json();
      if (res.ok) {
        dirtyRowRiskRef.current.delete(tradeId);
        setRowRisk((prev) => ({
          ...prev,
          [tradeId]: {
            sl: data.sl != null ? String(data.sl) : '',
            target: data.target != null ? String(data.target) : '',
          },
        }));
      } else {
        setRowRiskErr((e) => ({ ...e, [tradeId]: data.detail || 'Save failed' }));
      }
    } catch {
      setRowRiskErr((e) => ({ ...e, [tradeId]: 'Network error' }));
    } finally {
      setRowRiskSaving(null);
    }
  };

  const clearRowRisk = async (tradeId: string) => {
    if (rowRiskSaving) return;
    setRowRiskErr((e) => ({ ...e, [tradeId]: '' }));
    setRowRiskSaving(tradeId);
    try {
      const res = await fetch(`/api/v1/strategy/trades/${tradeId}/risk-controls`, { method: 'DELETE' });
      if (res.ok) {
        dirtyRowRiskRef.current.delete(tradeId);
        setRowRisk((prev) => ({ ...prev, [tradeId]: { sl: '', target: '' } }));
      } else {
        const data = await res.json();
        setRowRiskErr((e) => ({ ...e, [tradeId]: data.detail || 'Clear failed' }));
      }
    } catch {
      setRowRiskErr((e) => ({ ...e, [tradeId]: 'Network error' }));
    } finally {
      setRowRiskSaving(null);
    }
  };

  if (!mounted) {
    return (
      <div className={`bg-gray-800 text-white p-4 rounded-lg shadow-lg ${className}`}>
        <div className="animate-pulse">
          <div className="h-6 bg-gray-700 rounded mb-4"></div>
          <div className="space-y-2">
            <div className="h-4 bg-gray-700 rounded"></div>
            <div className="h-4 bg-gray-700 rounded w-3/4"></div>
          </div>
        </div>
      </div>
    );
  }

  const handleBookTrade = (index: number, event: React.MouseEvent, trade: typeof tradeData[0]) => {
    event.stopPropagation();
    const rect = (event.target as HTMLElement).getBoundingClientRect();
    
    // Toggle popup - if same trigger clicked, close it
    if (triggerPopup?.index === index) {
      setTriggerPopup(null);
      return;
    }
    
    setTriggerPopup({
      show: true,
      index,
      trigger: trade.trigger,
      strike: trade.strike,
      price: trade.price,
      ceStrike: trade.ceStrike,
      peStrike: trade.peStrike,
      cePrice: trade.cePrice,
      pePrice: trade.pePrice,
      position: { x: rect.left, y: rect.bottom + 5 }
    });
  };
  
  const executeTriggerAction = (action: 'LE' | 'LX' | 'SX' | 'SE') => {
    const actionNames: Record<string, string> = {
      'LE': 'Long Entry',
      'LX': 'Long Exit',
      'SX': 'Short Exit',
      'SE': 'Short Entry'
    };
    const types = [];
    if (triggerCallPut.call) types.push('CALL');
    if (triggerCallPut.put) types.push('PUT');
    
    alert(`✅ ${actionNames[action]} executed!\nStrike: ${triggerPopup?.strike}\nType(s): ${types.join(', ')}\nPrice: ${triggerPopup?.price}`);
  };

  const toggleStrategy = async () => {
    setIsProcessing(true);
    try {
      const endpoint = engineRunning ? '/api/v1/strategy/stop' : '/api/v1/strategy/start';
      const res = await fetch(endpoint, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ index })
      });
      const data = await res.json();
      if (data.status === 'success') {
        setEngineRunning(!engineRunning);
        fetchLiveTrades(); // Refresh immediately
      } else {
        alert(`Error: ${data.data?.message || 'Unknown error'}`);
      }
    } catch (err) {
      console.error('Error toggling strategy:', err);
    } finally {
      setIsProcessing(false);
    }
  };

  return (
    <div className={`tk-table-wrap ${className}`}>
      {/* Account Selector Section */}
      <div className="bg-[#1f2937] border-b border-gray-700 px-3 py-2">
        <div className="flex items-center justify-between gap-2 flex-wrap mb-2">
          <div className="flex items-center gap-2 flex-wrap">
            <span className="text-xs text-gray-400">Account:</span>
            {accountsLoaded && accounts.length === 0 ? (
              <span className="text-xs text-gray-400 italic">
                No broker accounts configured · Add account in Broker Routing
              </span>
            ) : (
              <select
                value={activeAccountId}
                onChange={(e) => setActiveAccountId(e.target.value)}
                disabled={accounts.length === 0}
                className="bg-gray-700 border border-gray-600 rounded px-2 py-1 text-xs text-white focus:outline-none focus:border-blue-400 disabled:opacity-50"
              >
                {accounts.map(acc => (
                  <option key={acc.id} value={acc.id}>
                    {acc.accountName} ({acc.broker})
                  </option>
                ))}
              </select>
            )}
            <span className="text-[10px] text-gray-500 border border-gray-700 rounded px-1.5 py-0.5">
              Execution: PAPER
            </span>
          </div>

          <div className="flex gap-2">
            <button
              disabled={true}
              className="px-3 py-1.5 rounded-md text-xs font-bold bg-gray-700/50 text-gray-500 border border-gray-600/30 cursor-not-allowed flex items-center gap-2"
              title="Real broker order execution is not yet implemented in the current shadow-validation phase."
            >
              <Shield size={12} />
              Live Execution Pending
            </button>
            <button
              disabled
              title="Add accounts from Settings > Broker Routing"
              className="bg-green-600/40 text-green-300/50 px-3 py-1.5 rounded-md text-xs font-bold flex items-center gap-1 cursor-not-allowed opacity-50"
            >
              <span className="text-lg">+</span> Add Account
            </button>
            <button
              disabled
              title="Manage/remove accounts from Settings > Broker Routing"
              className="bg-red-600/40 text-red-300/50 px-3 py-1.5 rounded-md text-xs font-bold cursor-not-allowed opacity-50"
            >
              Remove
            </button>
          </div>
          </div>
        </div>

        {/* Account List (when multiple) — read-only broker accounts */}
        {accounts.length > 1 && (
          <div className="mt-2 flex flex-wrap gap-1">
            {accounts.map(acc => (
              <div
                key={acc.id}
                onClick={() => setActiveAccountId(acc.id)}
                className={`px-2 py-1 rounded text-[10px] cursor-pointer transition-colors ${
                  acc.id === activeAccountId
                    ? 'bg-blue-600 text-white'
                    : 'bg-gray-700 text-gray-300 hover:bg-gray-600'
                }`}
              >
                {acc.accountName}
                <span className="ml-1 text-gray-400">{acc.broker}</span>
              </div>
            ))}
          </div>
        )}

      {bookResult && (
        <div className={`px-3 py-1.5 text-[11px] font-semibold border-b border-gray-800 ${
          bookResult.startsWith('✅') ? 'bg-green-900/30 text-green-300' : 'bg-red-900/30 text-red-300'
        }`}>
          {bookResult}
        </div>
      )}

      <div className="overflow-x-auto">
        <table className="w-full text-[10px] border-collapse">
          <thead className="bg-[#1f2937]">
            <tr>
              {["STRIKE", "ENTRY", "EXIT", "LOTS", "PRICE", "PTS", "P&L", "SL/TRGT", "TRIG", "S", "B", "BOOK"].map(h => (
                <th key={h} className="px-1 py-1 text-left font-bold text-gray-300 border-r border-gray-700 whitespace-nowrap">
                  {h}
                </th>
              ))}
            </tr>
          </thead>

          <tbody>
            {tradeData.map((trade, i) => (
              <tr key={i} className={`${i === 0 ? 'bg-[#020617]' : 'border-t border-gray-800'} hover:bg-gray-800/30 transition-colors`}>
                <td className="px-1 py-1 font-bold text-yellow-400">{trade.strike}</td>
                <td className="px-1 py-1 text-gray-300">{trade.entry}</td>
                <td className="px-1 py-1 text-gray-300">{trade.exit}</td>
                <td className="px-1 py-1 text-gray-300">{trade.lots}</td>
                <td className="px-1 py-1 font-semibold text-white">{trade.price}</td>
                <td className={`px-1 py-1 font-semibold ${trade.pts.startsWith('+') ? 'text-green-400' : 'text-red-400'}`}>
                  {trade.pts}
                </td>
                <td className={`px-1 py-1 font-bold ${trade.isPositive ? 'text-green-400' : 'text-red-400'}`}>
                  {trade.pnl}
                </td>
                <td className="px-1 py-1 text-gray-300 font-mono text-[9px]">
                  {trade.isActive && trade.tradeId ? (
                    <div className="flex flex-col gap-0.5">
                      <div className="flex items-center gap-0.5">
                        <input
                          type="number"
                          step="any"
                          placeholder="SL"
                          title="Row SL in ₹ (compared to floating P&L). Empty = no SL."
                          value={rowRisk[trade.tradeId]?.sl ?? ''}
                          onChange={(e) => setRowRiskField(trade.tradeId!, 'sl', e.target.value)}
                          className="w-12 bg-gray-600 border border-gray-500 rounded px-1 py-0.5 text-gray-100 text-[9px]"
                        />
                        <input
                          type="number"
                          step="any"
                          min="0"
                          placeholder="TGT"
                          title="Row Target in ₹ (>0, compared to floating P&L). Empty = no target."
                          value={rowRisk[trade.tradeId]?.target ?? ''}
                          onChange={(e) => setRowRiskField(trade.tradeId!, 'target', e.target.value)}
                          className="w-12 bg-gray-600 border border-gray-500 rounded px-1 py-0.5 text-gray-100 text-[9px]"
                        />
                      </div>
                      <div className="flex items-center gap-0.5">
                        <button
                          onClick={() => saveRowRisk(trade.tradeId!)}
                          disabled={rowRiskSaving === trade.tradeId}
                          className="px-1 py-0.5 text-[8px] font-bold rounded bg-blue-600 hover:bg-blue-700 text-white disabled:opacity-50"
                        >
                          {rowRiskSaving === trade.tradeId ? '…' : 'Save'}
                        </button>
                        <button
                          onClick={() => clearRowRisk(trade.tradeId!)}
                          disabled={rowRiskSaving === trade.tradeId}
                          className="px-1 py-0.5 text-[8px] font-bold rounded bg-gray-700 hover:bg-gray-600 text-gray-200 disabled:opacity-50"
                        >
                          Clear
                        </button>
                      </div>
                      {rowRiskErr[trade.tradeId] && (
                        <span className="text-red-400 text-[8px] whitespace-nowrap">{rowRiskErr[trade.tradeId]}</span>
                      )}
                    </div>
                  ) : (
                    <span className="text-gray-700 text-[9px]">—</span>
                  )}
                </td>
                <td className="px-1 py-1 relative">
                  <div className={`font-bold text-black text-center rounded-sm cursor-pointer ${
                    trade.trigger === 'OLD' ? 'bg-yellow-500' : 'bg-blue-500 text-white'
                  }`}>
                    <button
                      onClick={(e) => handleBookTrade(i, e, trade)}
                      className="w-full px-1 py-0.5 hover:opacity-80"
                      title="Click to open trade panel"
                    >
                      {trade.trigger}
                    </button>
                  </div>
                </td>
                <td className="px-1 py-1 text-center text-gray-300">{trade.s}</td>
                <td className="px-1 py-1 text-center text-gray-300">{trade.b}</td>
                <td className="px-1 py-1 text-center">
                  {trade.isActive && trade.tradeId ? (
                    <button
                      onClick={() => handleBook(trade.tradeId!, trade.strike)}
                      disabled={!!bookingId}
                      className={`px-2 py-0.5 text-white text-[9px] font-bold rounded transition-colors ${
                        bookingId === trade.tradeId
                          ? 'bg-gray-600 opacity-60 cursor-wait'
                          : 'bg-orange-600 hover:bg-orange-700 disabled:opacity-50 disabled:cursor-not-allowed'
                      }`}
                    >
                      {bookingId === trade.tradeId ? '…' : 'BOOK'}
                    </button>
                  ) : (
                    <span className="text-gray-700 text-[9px]">—</span>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>

        {/* Strategy MTM Protection Panel — auto trades only */}
        <div className="border-t border-gray-700 bg-[#0a0f1a]">
          {/* Header */}
          <div className="flex items-center justify-between px-3 py-1.5 border-b border-gray-800">
            <span className="text-[11px] font-bold text-gray-300 tracking-wide">STRATEGY MTM PROTECTION</span>
            <span className="text-[9px] text-gray-500">Auto trades only</span>
          </div>

          {/* Halt banners — account halt also blocks strategy */}
          {mtmSummary?.account?.protection?.halted && (
            <div className="px-3 py-1 bg-red-900/50 border-b border-red-800 text-red-300 text-[10px] font-bold">
              ACCOUNT MTM HALTED — strategy entries blocked (see top bar)
            </div>
          )}
          {!mtmSummary?.account?.protection?.halted && mtmSummary?.strategy?.protection?.halted && (
            <div className="px-3 py-1 bg-orange-900/40 border-b border-orange-800 text-orange-300 text-[10px] font-bold">
              STRATEGY MTM TRIGGERED — {mtmSummary.strategy.protection.haltReason}
              {mtmSummary.strategy.protection.haltTime && (
                <span className="ml-1 font-normal text-orange-400">@ {new Date(mtmSummary.strategy.protection.haltTime).toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false })}</span>
              )}
              <span className="ml-1 text-orange-500 font-normal">— Strategy position squared off</span>
            </div>
          )}
          {(['PARTIAL_FAILED', 'FAILED'] as string[]).includes(mtmSummary?.strategy?.protection?.lastSquareoffStatus ?? '') && (
            <div className="px-3 py-1 bg-yellow-900/30 border-b border-yellow-800/50 text-yellow-300 text-[10px] font-bold">
              Strategy MTM triggered — square-off partially failed: {mtmSummary!.strategy.protection.lastSquareoffError}
            </div>
          )}
          {mtmSummary?.warnings?.includes('STRATEGY_PRICE_UNRELIABLE') && (
            <div className="px-3 py-1 bg-yellow-900/20 border-b border-yellow-800/50 text-yellow-400 text-[10px]">
              STRATEGY_PRICE_UNRELIABLE — floating partial
            </div>
          )}

          {/* Strategy P&L data display */}
          <div className="px-3 py-2 text-[10px] flex flex-wrap gap-x-4 gap-y-1 bg-[#0a0f1a] border-b border-gray-800">
            <span className="text-gray-500">Real: <span className={(mtmSummary?.strategy?.realized ?? 0) >= 0 ? 'text-green-400' : 'text-red-400'}>
              {mtmSummary ? (mtmSummary.strategy.realized >= 0 ? '+' : '') + '₹' + Math.round(mtmSummary.strategy.realized).toLocaleString() : '—'}
            </span></span>
            <span className="text-gray-500">Float: <span className={!mtmSummary || mtmSummary.strategy.floating >= 0 ? 'text-green-400' : 'text-red-400'}>
              {mtmSummary ? (mtmSummary.strategy.floating >= 0 ? '+' : '') + '₹' + Math.round(mtmSummary.strategy.floating).toLocaleString() : '—'}
            </span></span>
            <span className="text-gray-500 font-bold">MTM: <span className={!mtmSummary || mtmSummary.strategy.total >= 0 ? 'text-green-300' : 'text-red-300'}>
              {mtmSummary ? (mtmSummary.strategy.total >= 0 ? '+' : '') + '₹' + Math.round(mtmSummary.strategy.total).toLocaleString() : '—'}
            </span></span>
            <span className="text-gray-500">Pk: <span className="text-blue-400">
              {mtmSummary ? '₹' + Math.round(mtmSummary.strategy.protection.highestMtm).toLocaleString() : '—'}
            </span></span>
            <span className="text-gray-500">Stop: <span className={mtmSummary?.strategy?.protection?.activeStop != null ? 'text-orange-400' : 'text-gray-600'}>
              {mtmSummary?.strategy?.protection?.activeStop != null ? '₹' + Math.round(mtmSummary.strategy.protection.activeStop).toLocaleString() : '—'}
            </span></span>
            <span className={`px-1.5 py-0.5 rounded font-bold text-[9px] ${
              mtmSummary?.strategy?.protection?.enabled ? 'bg-green-900/50 text-green-400' : 'bg-gray-800 text-gray-500'
            }`}>
              {mtmSummary?.strategy?.protection?.enabled ? 'ON' : 'OFF'}
            </span>
          </div>

          {/* Saved Protection Config */}
          {mtmSummary?.strategy?.savedConfig && (
            <div className="px-3 py-1 flex flex-wrap gap-x-3 border-b border-gray-800 bg-[#080d17] text-[9px]">
              <span className="text-gray-600">Saved:</span>
              <span className="text-gray-500">Tgt <span className="text-gray-300">{mtmSummary.strategy.savedConfig.mtmTarget != null ? '₹' + mtmSummary.strategy.savedConfig.mtmTarget.toLocaleString() : '—'}</span></span>
              <span className="text-gray-500">Trg <span className="text-gray-300">{mtmSummary.strategy.savedConfig.trailTrigger != null ? '₹' + mtmSummary.strategy.savedConfig.trailTrigger.toLocaleString() : '—'}</span></span>
              <span className="text-gray-500">Jmp <span className="text-gray-300">{mtmSummary.strategy.savedConfig.trailJump != null ? '₹' + mtmSummary.strategy.savedConfig.trailJump.toLocaleString() : '—'}</span></span>
              <span className="text-gray-500">SL <span className="text-gray-300">{mtmSummary.strategy.savedConfig.mtmSl ? '₹' + mtmSummary.strategy.savedConfig.mtmSl.toLocaleString() : '—'}</span></span>
            </div>
          )}

          {/* Strategy editable controls */}
          <div className="px-3 py-2 text-[10px]">
            <div className="flex items-center gap-2 mb-1.5 flex-wrap">
              <button
                onClick={() => { dirtyStrategyRef.current = true; setStrategyCfg((c: ScopedMtmCfg) => ({ ...c, enabled: !c.enabled })); }}
                className={`text-[9px] px-1.5 py-0.5 rounded font-bold transition-colors ${
                  strategyCfg.enabled ? 'bg-green-700 text-green-200' : 'bg-gray-700 text-gray-500'
                }`}
              >
                {strategyCfg.enabled ? '● ON' : '○ OFF'}
              </button>
              <div className="flex gap-1 ml-auto">
                <button
                  onClick={() => saveMtmConfig('strategy', strategyCfg)}
                  disabled={savingScope === 'strategy'}
                  className="px-2 py-0.5 bg-blue-700 hover:bg-blue-600 text-white rounded text-[9px] font-bold disabled:opacity-50"
                >
                  {savingScope === 'strategy' ? '…' : 'SAVE'}
                </button>
                <button
                  onClick={() => resetMtm('strategy')}
                  disabled={resettingScope === 'strategy'}
                  className="px-2 py-0.5 bg-gray-700 hover:bg-gray-600 text-gray-300 rounded text-[9px] disabled:opacity-50"
                  title="Reset STRATEGY MTM state — clears halt, peak and active stop, and also clears the saved Target / Trigger / Jump / SL config."
                >
                  {resettingScope === 'strategy' ? '…' : 'RESET'}
                </button>
                {saveStrategyError && (
                  <span className="text-[9px] text-red-400">{saveStrategyError}</span>
                )}
              </div>
            </div>
            <div className="flex flex-wrap gap-x-2 gap-y-1 items-center">
              <div className="flex items-center gap-1">
                <span className="text-gray-500">Target</span>
                <input type="number" value={strategyCfg.mtmTarget ?? ''} placeholder="—"
                  onChange={e => { dirtyStrategyRef.current = true; setStrategyCfg((c: ScopedMtmCfg) => ({ ...c, mtmTarget: e.target.value === '' ? null : Number(e.target.value) })); }}
                  className="w-16 bg-gray-800 border border-gray-600 rounded px-1 py-0.5 text-gray-100 text-[10px]" />
              </div>
              <div className="flex items-center gap-1">
                <span className="text-gray-500">Trigger</span>
                <input type="number" value={strategyCfg.trailTrigger ?? ''} placeholder="—"
                  onChange={e => { dirtyStrategyRef.current = true; setStrategyCfg((c: ScopedMtmCfg) => ({ ...c, trailTrigger: e.target.value === '' ? null : Number(e.target.value) })); }}
                  className="w-16 bg-gray-800 border border-gray-600 rounded px-1 py-0.5 text-gray-100 text-[10px]" />
              </div>
              <div className="flex items-center gap-1">
                <span className="text-gray-500">Jump</span>
                <input type="number" value={strategyCfg.trailJump ?? ''} placeholder="—"
                  onChange={e => { dirtyStrategyRef.current = true; setStrategyCfg((c: ScopedMtmCfg) => ({ ...c, trailJump: e.target.value === '' ? null : Number(e.target.value) })); }}
                  className="w-16 bg-gray-800 border border-gray-600 rounded px-1 py-0.5 text-gray-100 text-[10px]" />
              </div>
              <div className="flex items-center gap-1">
                <span className="text-gray-500">SL</span>
                <input type="number" value={strategyCfg.mtmSl}
                  onChange={e => { dirtyStrategyRef.current = true; setStrategyCfg((c: ScopedMtmCfg) => ({ ...c, mtmSl: Number(e.target.value) })); }}
                  className="w-16 bg-gray-800 border border-gray-600 rounded px-1 py-0.5 text-gray-100 text-[10px]" />
              </div>
            </div>
          </div>
        </div>

        {/* Account Summary Footer */}
        <div className="border-t" style={{ borderColor: 'var(--tk-border-1)' }}>
          <div className="acct-kpi-row">
            <div className="acct-kpi-cell">
              <span className="k">CAPITAL</span>
              <span className="v">₹{parseFloat(stats.capital).toLocaleString()}</span>
            </div>
            <div className="acct-kpi-cell">
              <span className="k">DAY P&amp;L</span>
              <span className={`v ${getPnlClass(stats.dayPnl)}`}>
                {formatPnlCurrency(stats.dayPnl)}
              </span>
            </div>
            <div className="acct-kpi-cell">
              <span className="k">TOTAL P&amp;L</span>
              <span className={`v ${getPnlClass(stats.totalPnl)}`}>
                {formatPnlCurrency(stats.totalPnl)}
              </span>
            </div>
            <div className="acct-kpi-cell">
              <span className="k">AVAILABLE MARGIN</span>
              <span className="v accent">₹{parseFloat(stats.margin).toLocaleString()}</span>
            </div>
          </div>

          <div className="pnl-hist">
            <span className="l">HIST</span>
            <span style={{ color: 'var(--text-mid)' }}>{stats.hist.length > 0 ? stats.hist.map(v => `₹${v}`).join(' | ') : 'No history'}</span>
          </div>
        </div>
      </div>

      {/* Trigger Popup (no background overlay) */}
      {triggerPopup?.show && (
        <div 
          ref={popupRef}
          className="fixed z-50 bg-[#c0c8d4] border-2 border-blue-600 rounded shadow-xl"
          style={{ 
            left: popupPosition.x,
            top: popupPosition.y,
            cursor: isDragging ? 'grabbing' : 'default'
          }}
        >
          {/* Header with Trade button - Draggable */}
          <div
            className="flex items-center justify-between px-3 py-2 border-b border-gray-400 cursor-grab active:cursor-grabbing"
            onMouseDown={handleMouseDown}
          >
            <span className="px-4 py-1 bg-gray-400/50 text-gray-600 text-sm font-bold rounded">
              {triggerPopup?.strike}
            </span>
            <button
              onClick={() => setTriggerPopup(null)}
              className="text-gray-600 hover:text-black text-lg font-bold leading-none ml-2"
            >
              ×
            </button>
          </div>

          {/* Action Buttons */}
          <div className="p-3 space-y-2">
            <p className="text-[10px] text-amber-600/80 mb-1">⚠ Future PAPER manual entry. Uses same ownership path as QTP.</p>
            <div className="grid grid-cols-2 gap-2">
              <button
                disabled
                title="Future PAPER manual entry. Uses same ownership path as QTP."
                className="px-4 py-2 bg-gray-200 text-blue-300/50 font-bold text-sm border border-gray-300 rounded cursor-not-allowed opacity-50"
              >
                LE
              </button>
              <button
                disabled
                title="Future PAPER manual entry. Uses same ownership path as QTP."
                className="px-4 py-2 bg-gray-200 text-blue-300/50 font-bold text-sm border border-gray-300 rounded cursor-not-allowed opacity-50"
              >
                LX
              </button>
              <button
                disabled
                title="Future PAPER manual entry. Uses same ownership path as QTP."
                className="px-4 py-2 bg-gray-200 text-red-300/50 font-bold text-sm border border-gray-300 rounded cursor-not-allowed opacity-50"
              >
                SX
              </button>
              <button
                disabled
                title="Future PAPER manual entry. Uses same ownership path as QTP."
                className="px-4 py-2 bg-gray-200 text-red-300/50 font-bold text-sm border border-gray-300 rounded cursor-not-allowed opacity-50"
              >
                SE
              </button>
            </div>

            {/* Price Info */}
            <div className="bg-white rounded p-2 mt-2 space-y-1 text-xs border border-gray-300">
              <div className="flex justify-between">
                <span className="text-gray-600">Strike(CE)</span>
                <span className="text-black font-semibold">{triggerPopup?.ceStrike}</span>
              </div>
              <div className="flex justify-between pl-4">
                <span className="text-gray-500 text-[10px]">CE Price</span>
                <span className="text-blue-600 font-semibold">₹{triggerPopup?.cePrice}</span>
              </div>
              <div className="flex justify-between">
                <span className="text-gray-600">Strike(PE)</span>
                <span className="text-black font-semibold">{triggerPopup?.peStrike}</span>
              </div>
              <div className="flex justify-between pl-4">
                <span className="text-gray-500 text-[10px]">PE Price</span>
                <span className="text-red-600 font-semibold">₹{triggerPopup?.pePrice}</span>
              </div>
            </div>

            {/* Exit All Button */}
            <button
              disabled
              title="Future PAPER manual entry. Uses same ownership path as QTP."
              className="w-full px-3 py-2 bg-[#4a6fa5]/40 text-white/50 text-sm font-bold rounded cursor-not-allowed opacity-50 mt-2"
            >
              Exit All
            </button>
          </div>
        </div>
      )}
    </div>
  );
};

export default AccountSummary;
