'use client'

import React, { useState, useEffect, useCallback, useRef } from 'react';

interface MtmSavedConfig {
  enabled: boolean;
  mtmTarget: number | null;
  trailTrigger: number | null;
  trailJump: number | null;
  mtmSl: number | null;
}

interface MtmManualData {
  realized: number;
  floating: number;
  total: number;
  activeCount: number;
  closedCount: number;
  priceReliable: boolean;
  protection: {
    enabled: boolean;
    highestMtm: number;
    activeStop: number | null;
    halted: boolean;
    haltReason: string | null;
    lastTriggerReason: string | null;
    lastTriggerTime: string | null;
    lastSquareoffStatus: string;
    lastSquareoffError: string | null;
  };
  savedConfig?: MtmSavedConfig;
}

interface ManualTrade {
  manual_trade_id: string;
  index: string;
  label: string;
  strike_price: number;
  direction: string;
  source: string;
  lots: number;
  lot_size: number;
  qty: number;
  entry_price: number;
  current_price: number;
  unrealized_pnl: number;
  entry_time: string;
  status: string;
  execution_mode: string;
  // instrument identity (QTP-1/2/3) — additive; old rows default to STRADDLE
  instrument_type?: string;
  leg?: string | null;
  symbol?: string | null;
  price_source?: string;
  // broker/data ownership (BA-3) — additive; null on pre-BA-3 rows
  execution_broker?: string | null;
  execution_role?: string | null;
  // exit fields (CLOSED trades only)
  exit_price?: number;
  exit_time?: string;
  exit_reason?: string;
  realized_pnl?: number;
}

const OngoingTradesTable = ({
  className = "",
  engineRunning = false,
  index = "NIFTY",
  mtmManual = null,
  refreshMtmSummary,
}: {
  className?: string;
  trades?: unknown[];   // kept for interface compat — ignored; component self-polls
  engineRunning?: boolean;
  index?: string;
  mtmManual?: MtmManualData | null;
  refreshMtmSummary?: () => void;
}) => {
  const [mounted, setMounted] = useState(false);
  const [trades, setTrades] = useState<ManualTrade[]>([]);
  const [closedTrades, setClosedTrades] = useState<ManualTrade[]>([]);
  const [bookingId, setBookingId] = useState<string | null>(null);
  const [bookResult, setBookResult] = useState<string | null>(null);
  const [saveMtmError, setSaveMtmError] = useState<string | null>(null);

  // MANUAL MTM protection config — editable in this section
  const [manualCfg, setManualCfg] = useState<{
    enabled: boolean;
    mtmTarget: number | null;
    trailTrigger: number | null;
    trailJump: number | null;
    mtmSl: number;
  }>({ enabled: false, mtmTarget: null, trailTrigger: null, trailJump: null, mtmSl: 0 });
  const [savingManual, setSavingManual] = useState(false);
  const [resettingManual, setResettingManual] = useState(false);
  const dirtyManualRef = useRef(false);

  useEffect(() => {
    setMounted(true);
  }, []);

  useEffect(() => {
    const fetchManualTrades = async () => {
      try {
        const res = await fetch(`/api/v1/manual-trades?index=${index}`);
        const data = await res.json();
        if (data.status === 'success') {
          setTrades(data.data.trades ?? []);
          setClosedTrades(data.data.closed_trades ?? []);
        }
      } catch {
        // preserve last known state on transient errors
      }
    };
    fetchManualTrades();
    const interval = setInterval(fetchManualTrades, 2000);
    return () => clearInterval(interval);
  }, [index]);

  // Hydrate all manual MTM config from savedConfig on poll — skip if user has unsaved changes
  useEffect(() => {
    if (!mtmManual) return;
    if (dirtyManualRef.current) return;
    const sc = mtmManual.savedConfig;
    setManualCfg({
      enabled: sc?.enabled ?? mtmManual.protection.enabled,
      mtmTarget: sc?.mtmTarget ?? null,
      trailTrigger: sc?.trailTrigger ?? null,
      trailJump: sc?.trailJump ?? null,
      mtmSl: sc?.mtmSl ?? 0,
    });
  }, [mtmManual]);

  const saveManualMtm = async () => {
    setSavingManual(true);
    setSaveMtmError(null);
    try {
      const res = await fetch('/api/v1/mtm/config', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          index,
          scope: 'manual',
          enabled: manualCfg.enabled,
          mtm_target: manualCfg.mtmTarget,
          trail_trigger: manualCfg.trailTrigger,
          trail_jump: manualCfg.trailJump,
          mtm_sl: manualCfg.mtmSl,
        }),
      });
      let data: Record<string, unknown> | null = null;
      try { data = await res.json(); } catch { /* non-JSON */ }
      if (!res.ok) {
        const msg = (data?.detail as string) || (data?.message as string) || `Save failed (${res.status})`;
        setSaveMtmError(msg);
        // dirtyManualRef stays true — user must retry
        return;
      }
      dirtyManualRef.current = false;
      refreshMtmSummary?.();
    } catch {
      setSaveMtmError('Network error — backend unreachable');
      // dirtyManualRef stays true
    } finally {
      setSavingManual(false);
    }
  };

  const resetManualMtm = async () => {
    setResettingManual(true);
    try {
      const res = await fetch(`/api/v1/mtm/reset?index=${index}&scope=manual`, { method: 'POST' });
      if (res.ok) {
        dirtyManualRef.current = false;
        setSaveMtmError(null);
        setManualCfg(c => ({ ...c, mtmTarget: null, trailTrigger: null, trailJump: null, mtmSl: 0 }));
        refreshMtmSummary?.();
      }
    } finally {
      setResettingManual(false);
    }
  };

  const handleBook = useCallback(async (trade: ManualTrade) => {
    if (bookingId) return;
    setBookingId(trade.manual_trade_id);
    setBookResult(null);
    try {
      // QTP-3/4: close by manual_trade_id — closes exactly this row and works
      // for both STRADDLE and SINGLE_LEG. Never a label+direction close, so a
      // single-leg CE row can never close its PE sibling.
      const res = await fetch('/api/v1/manual-trades/exit', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          index: trade.index,
          label: trade.label,
          direction: trade.direction,
          manual_trade_id: trade.manual_trade_id,
          source: 'ROW',
          price_mode: 'MARKET',
        }),
      });
      const data = await res.json();
      if (data.status === 'success') {
        const ct = data.data.closed_trades;
        setBookResult(`✅ ${trade.label} ${trade.direction === 'LONG' ? 'LX' : 'SX'} @ ₹${ct[0]?.exit_price} · P&L ₹${ct[0]?.realized_pnl}`);
        refreshMtmSummary?.();
      } else {
        setBookResult(`❌ ${data.detail || data.message || 'Exit failed'}`);
      }
    } catch {
      setBookResult('❌ Network error — backend unreachable');
    } finally {
      setBookingId(null);
    }
  }, [bookingId]);

  if (!mounted) return <div className="h-40 bg-gray-900 animate-pulse rounded-md" />;

  const totalMTM = trades.reduce((sum, t) => sum + t.unrealized_pnl, 0);

  // Session view: show today's closed manual/QTP trades only.
  // closedTrades (from /api/v1/manual-trades) returns ALL historical closed rows;
  // filter to today's calendar date via the entry_time prefix (matches the backend
  // manual-MTM `entry_time[:10] == today` scope). Original closedTrades state is untouched.
  const _todayStr = (() => {
    const d = new Date();
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
  })();
  const sessionClosedTrades = closedTrades.filter(
    (t) => typeof t.entry_time === 'string' && t.entry_time.slice(0, 10) === _todayStr
  );
  const totalRealizedPnl = sessionClosedTrades.reduce((sum, t) => sum + (t.realized_pnl ?? 0), 0);

  return (
    <div className={`tk-table-wrap overflow-hidden ${className}`}>
      {/* Header */}
      <div className="p-3 border-b" style={{ borderColor: 'var(--tk-border-1)', background: 'var(--tk-bg-3)' }}>
        <div className="flex items-center justify-between mb-3">
          <div className="flex items-center gap-2">
            <h3 className="font-semibold" style={{ fontSize: 13, color: 'var(--tk-fg-1)', fontFamily: 'var(--tk-font-sans)' }}>
              Manual PAPER Trades
            </h3>
            <span className="tk-pill tk-pill-dim">(QTP / row-level entries)</span>
          </div>
          <div className="flex items-center gap-4" style={{ fontSize: 12, color: 'var(--tk-fg-2)', fontFamily: 'var(--tk-font-mono)' }}>
            <span>
              Live MTM:{' '}
              <span className="font-semibold" style={{ color: totalMTM >= 0 ? 'var(--tk-up)' : 'var(--tk-down)' }}>
                ₹{totalMTM.toLocaleString('en-IN', { minimumFractionDigits: 2 })}
              </span>
            </span>
            {sessionClosedTrades.length > 0 && (
              <span>
                Session P&L:{' '}
                <span className="font-semibold" style={{ color: totalRealizedPnl >= 0 ? 'var(--tk-up)' : 'var(--tk-down)' }}>
                  {totalRealizedPnl >= 0 ? '+' : ''}₹{totalRealizedPnl.toLocaleString('en-IN', { minimumFractionDigits: 2 })}
                </span>
              </span>
            )}
          </div>
        </div>

        {/* MANUAL/QTP MTM Protection — editable controls */}
        <div className="mb-2 rounded-[6px] overflow-hidden border" style={{ background: 'var(--tk-bg-1)', borderColor: 'var(--tk-border-1)', fontSize: 10 }}>
          {/* Sub-header */}
          <div className="flex items-center justify-between px-2 py-1 border-b" style={{ borderColor: 'var(--tk-border-1)' }}>
            <div className="flex items-center gap-2">
              <span className="font-bold tracking-wider" style={{ fontSize: 9, color: 'var(--tk-fg-3)', fontFamily: 'var(--tk-font-sans)', textTransform: 'uppercase', letterSpacing: '0.06em' }}>MANUAL/QTP MTM PROTECTION</span>
              <span style={{ fontSize: 8, color: 'var(--tk-fg-4)', fontFamily: 'var(--tk-font-sans)' }}>Manual/QTP only</span>
            </div>
            <span className="tk-pill" style={mtmManual?.protection?.enabled
              ? { background: 'var(--tk-up-soft)', borderColor: 'var(--tk-up-border)', color: 'var(--tk-up)' }
              : { background: 'var(--tk-bg-3)', borderColor: 'var(--tk-border-2)', color: 'var(--tk-fg-3)' }}>
              {mtmManual?.protection?.enabled ? 'ON' : 'OFF'}
            </span>
          </div>
          {/* Halt / price warnings */}
          {mtmManual?.protection?.halted && (
            <div className="px-2 py-1 border-b font-bold" style={{ background: 'var(--tk-warn-soft)', borderColor: 'var(--tk-warn-border)', color: 'var(--tk-warn)', fontSize: 9 }}>
              TRIGGERED — {mtmManual.protection.haltReason} — Manual position squared off
            </div>
          )}
          {(['PARTIAL_FAILED', 'FAILED'] as string[]).includes(mtmManual?.protection?.lastSquareoffStatus ?? '') && (
            <div className="px-2 py-1 border-b font-bold" style={{ background: 'var(--tk-warn-soft)', borderColor: 'var(--tk-warn-border)', color: 'var(--tk-warn)', fontSize: 9 }}>
              Manual/QTP MTM triggered — square-off partially failed: {mtmManual!.protection.lastSquareoffError}
            </div>
          )}
          {mtmManual && !mtmManual.priceReliable && (
            <div className="px-2 py-1 border-b" style={{ background: 'var(--tk-warn-soft)', borderColor: 'var(--tk-warn-border)', color: 'var(--tk-warn)', fontSize: 9 }}>
              PRICE UNRELIABLE — floating partial
            </div>
          )}
          {/* Data display row */}
          <div className="px-2 py-1.5 flex flex-wrap gap-x-3 gap-y-1 border-b" style={{ borderColor: 'var(--tk-border-1)', fontFamily: 'var(--tk-font-mono)' }}>
            <span style={{ color: 'var(--tk-fg-3)' }}>Real: <span style={{ color: !mtmManual || mtmManual.realized >= 0 ? 'var(--tk-up)' : 'var(--tk-down)' }}>
              {mtmManual ? (mtmManual.realized >= 0 ? '+' : '') + '₹' + Math.round(mtmManual.realized).toLocaleString('en-IN') : '—'}
            </span></span>
            <span style={{ color: 'var(--tk-fg-3)' }}>Float: <span style={{ color: !mtmManual || mtmManual.floating >= 0 ? 'var(--tk-up)' : 'var(--tk-down)' }}>
              {mtmManual ? (mtmManual.floating >= 0 ? '+' : '') + '₹' + Math.round(mtmManual.floating).toLocaleString('en-IN') : '—'}
            </span></span>
            <span className="font-semibold" style={{ color: 'var(--tk-fg-2)' }}>MTM: <span style={{ color: !mtmManual || mtmManual.total >= 0 ? 'var(--tk-up)' : 'var(--tk-down)' }}>
              {mtmManual ? (mtmManual.total >= 0 ? '+' : '') + '₹' + Math.round(mtmManual.total).toLocaleString('en-IN') : '—'}
            </span></span>
            <span style={{ color: 'var(--tk-fg-3)' }}>Pk: <span style={{ color: 'var(--tk-accent)' }}>
              {mtmManual && mtmManual.protection.highestMtm > 0 ? '₹' + Math.round(mtmManual.protection.highestMtm).toLocaleString('en-IN') : '—'}
            </span></span>
            <span style={{ color: 'var(--tk-fg-3)' }}>Stop: <span style={{ color: mtmManual?.protection?.activeStop != null ? 'var(--tk-warn)' : 'var(--tk-fg-4)' }}>
              {mtmManual?.protection?.activeStop != null ? '₹' + Math.round(mtmManual.protection.activeStop).toLocaleString('en-IN') : '—'}
            </span></span>
          </div>
          {/* Saved Protection Config */}
          {mtmManual?.savedConfig && (
            <div className="px-2 py-1 flex flex-wrap gap-x-3 border-b" style={{ borderColor: 'var(--tk-border-1)', background: 'var(--tk-bg-2)', fontFamily: 'var(--tk-font-mono)', fontSize: 9 }}>
              <span style={{ color: 'var(--tk-fg-4)' }}>Saved:</span>
              <span style={{ color: 'var(--tk-fg-3)' }}>Tgt <span style={{ color: 'var(--tk-fg-1)' }}>{mtmManual.savedConfig.mtmTarget != null ? '₹' + mtmManual.savedConfig.mtmTarget.toLocaleString('en-IN') : '—'}</span></span>
              <span style={{ color: 'var(--tk-fg-3)' }}>Trg <span style={{ color: 'var(--tk-fg-1)' }}>{mtmManual.savedConfig.trailTrigger != null ? '₹' + mtmManual.savedConfig.trailTrigger.toLocaleString('en-IN') : '—'}</span></span>
              <span style={{ color: 'var(--tk-fg-3)' }}>Jmp <span style={{ color: 'var(--tk-fg-1)' }}>{mtmManual.savedConfig.trailJump != null ? '₹' + mtmManual.savedConfig.trailJump.toLocaleString('en-IN') : '—'}</span></span>
              <span style={{ color: 'var(--tk-fg-3)' }}>SL <span style={{ color: 'var(--tk-fg-1)' }}>{mtmManual.savedConfig.mtmSl ? '₹' + mtmManual.savedConfig.mtmSl.toLocaleString('en-IN') : '—'}</span></span>
            </div>
          )}
          {/* Editable config controls */}
          <div className="px-2 py-1.5 flex flex-wrap items-center gap-x-2 gap-y-1" style={{ fontFamily: 'var(--tk-font-sans)' }}>
            <button
              onClick={() => { dirtyManualRef.current = true; setManualCfg(c => ({ ...c, enabled: !c.enabled })); }}
              className="rounded-[4px] font-bold transition-colors"
              style={{
                fontSize: 9, padding: '2px 7px',
                background: manualCfg.enabled ? 'var(--tk-up-soft)' : 'var(--tk-bg-3)',
                color: manualCfg.enabled ? 'var(--tk-up)' : 'var(--tk-fg-4)',
                border: `1px solid ${manualCfg.enabled ? 'var(--tk-up-border)' : 'var(--tk-border-2)'}`,
              }}>
              {manualCfg.enabled ? '● ON' : '○ OFF'}
            </button>
            {[
              { label: 'Target', field: 'mtmTarget' as const, val: manualCfg.mtmTarget ?? '' },
              { label: 'Trigger', field: 'trailTrigger' as const, val: manualCfg.trailTrigger ?? '' },
              { label: 'Jump', field: 'trailJump' as const, val: manualCfg.trailJump ?? '' },
              { label: 'SL', field: 'mtmSl' as const, val: manualCfg.mtmSl },
            ].map(({ label, field, val }) => (
              <div key={field} className="flex items-center gap-1">
                <span style={{ fontSize: 9, color: 'var(--tk-fg-3)' }}>{label}</span>
                <input type="number" value={val} placeholder="—"
                  onChange={e => {
                    dirtyManualRef.current = true;
                    const raw = e.target.value;
                    const n = raw === '' ? null : Number(raw);
                    // mtmSl is non-nullable (number), nullable fields stay null when blank
                    setManualCfg(c => ({ ...c, [field]: field === 'mtmSl' ? (n ?? 0) : n }));
                  }}
                  className="outline-none rounded-[4px] text-center"
                  style={{
                    width: 52, height: 22, fontSize: 10,
                    background: 'var(--tk-bg-4)',
                    border: '1px solid var(--tk-border-2)',
                    color: 'var(--tk-fg-1)',
                    fontFamily: 'var(--tk-font-mono)',
                    paddingLeft: 4, paddingRight: 4,
                  }} />
              </div>
            ))}
            <button onClick={saveManualMtm} disabled={savingManual}
              className="rounded-[4px] font-bold disabled:opacity-50 transition-opacity"
              style={{ fontSize: 9, padding: '2px 9px', background: 'var(--tk-accent)', color: '#fff', border: 'none', cursor: 'pointer' }}>
              {savingManual ? '…' : 'SAVE'}
            </button>
            {saveMtmError && (
              <span style={{ fontSize: 9, color: 'var(--tk-down)' }}>{saveMtmError}</span>
            )}
            <button onClick={resetManualMtm} disabled={resettingManual}
              title="Reset MANUAL MTM state — clears halt, peak and active stop, and also clears the saved Target / Trigger / Jump / SL config."
              className="rounded-[4px] disabled:opacity-50 transition-opacity"
              style={{ fontSize: 9, padding: '2px 9px', background: 'var(--tk-bg-3)', color: 'var(--tk-fg-2)', border: '1px solid var(--tk-border-2)', cursor: 'pointer' }}>
              {resettingManual ? '…' : 'RESET'}
            </button>
          </div>
        </div>

        <div className="flex items-center gap-2 flex-wrap">
          <span className="tk-pill" style={engineRunning
            ? { background: 'var(--tk-up-soft)', borderColor: 'var(--tk-up-border)', color: 'var(--tk-up)' }
            : { background: 'var(--tk-down-soft)', borderColor: 'var(--tk-down-border)', color: 'var(--tk-down)' }}>
            <span style={{ width: 5, height: 5, borderRadius: '50%', display: 'inline-block', background: engineRunning ? 'var(--tk-up)' : 'var(--tk-down)' }} />
            {engineRunning ? 'RUNNING' : 'STOPPED'}
          </span>
          <span className="tk-pill tk-pill-dim">PAPER</span>
        </div>
      </div>

      {/* Book result banner */}
      {bookResult && (
        <div className="px-3 py-1.5 text-[11px] font-semibold border-b"
          style={bookResult.startsWith('✅')
            ? { background: 'var(--tk-up-soft)', color: 'var(--tk-up)', borderColor: 'var(--tk-up-border)' }
            : { background: 'var(--tk-down-soft)', color: 'var(--tk-down)', borderColor: 'var(--tk-down-border)' }}>
          {bookResult}
        </div>
      )}

      {/* Active Trades Table */}
      <div className="overflow-x-auto">
          <table className="w-full border-collapse" style={{ minWidth: 900 }}>
            <thead>
              <tr className="manual-tbl-head">
                {['TIME','INDEX','STRIKE','DIR','LOTS','ENTRY','CURRENT','PTS','P&L','SOURCE','MODE','BOOK'].map(h => (
                  <th key={h} className="tk-th">{h}</th>
                ))}
              </tr>
            </thead>

            <tbody>
              {trades.length === 0 ? (
                <tr>
                  <td colSpan={12} className="px-4 py-8 text-center">
                    <div className="manual-empty">
                      <div className="m1">No active manual PAPER trades.</div>
                      <div className="m2">Use QTP LE / SE or the row-level Trade button to create PAPER entries.</div>
                    </div>
                  </td>
                </tr>
              ) : (
                trades.map((trade) => {
                  const pts = trade.direction === 'LONG'
                    ? trade.current_price - trade.entry_price
                    : trade.entry_price - trade.current_price;
                  const isBooking = bookingId === trade.manual_trade_id;
                  return (
                    <tr key={trade.manual_trade_id} className="tk-tr" style={{ cursor: 'default' }}>
                      <td className="tk-td" style={{ color: 'var(--tk-fg-3)', fontSize: 10 }}>
                        {new Date(trade.entry_time).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}
                      </td>
                      <td className="tk-td" style={{ color: 'var(--tk-fg-2)' }}>{trade.index}</td>
                      <td className="tk-td font-semibold">
                        <span style={{ color: 'var(--tk-fg-1)' }}>{trade.label}</span>
                        {trade.strike_price > 0 && (
                          <span className="ml-1" style={{ color: 'var(--tk-fg-4)', fontSize: 9 }}>{trade.strike_price}</span>
                        )}
                        {/* QTP-4: instrument identity — CE/PE leg or STRADDLE */}
                        {trade.instrument_type === 'SINGLE_LEG' && trade.leg ? (
                          <span className="ml-1" style={{
                            fontSize: 9, fontWeight: 700,
                            color: trade.leg === 'CE' ? 'var(--tk-up)' : 'var(--tk-down)',
                          }}>{trade.leg}</span>
                        ) : (
                          <span className="ml-1" style={{ color: 'var(--tk-fg-4)', fontSize: 9 }}>STR</span>
                        )}
                      </td>
                      <td className="tk-td font-semibold"
                        style={{ color: trade.direction === 'LONG' ? 'var(--tk-up)' : 'var(--tk-down)' }}>
                        {trade.direction === 'LONG' ? 'LONG' : 'SHORT'}
                      </td>
                      <td className="tk-td" style={{ color: 'var(--tk-fg-2)' }}>{trade.lots}</td>
                      <td className="tk-td" style={{ color: 'var(--tk-accent)' }}>₹{trade.entry_price.toFixed(2)}</td>
                      <td className="tk-td font-semibold" style={{ color: 'var(--tk-warn)' }}>₹{trade.current_price.toFixed(2)}</td>
                      <td className="tk-td font-semibold" style={{ color: pts >= 0 ? 'var(--tk-up)' : 'var(--tk-down)' }}>
                        {pts >= 0 ? '+' : ''}{pts.toFixed(2)}
                      </td>
                      <td className="tk-td font-semibold" style={{ color: trade.unrealized_pnl >= 0 ? 'var(--tk-up)' : 'var(--tk-down)' }}>
                        {trade.unrealized_pnl >= 0 ? '+' : ''}₹{trade.unrealized_pnl.toFixed(2)}
                      </td>
                      <td className="tk-td">
                        <span className="tk-pill tk-pill-dim">{trade.source}</span>
                      </td>
                      <td className="tk-td">
                        <span className="tk-pill tk-pill-warn">{trade.execution_mode}</span>
                        {trade.execution_broker && (
                          <span
                            className="tk-pill tk-pill-dim"
                            style={{ marginLeft: 4 }}
                            title={`Exec: ${trade.execution_broker} ${trade.execution_mode}${trade.execution_role ? ` · ${trade.execution_role}` : ''}`}
                          >
                            {trade.execution_broker}
                          </span>
                        )}
                      </td>
                      <td className="tk-td text-right">
                        <button
                          onClick={() => handleBook(trade)}
                          disabled={!!bookingId}
                          title={`Exit this PAPER ${trade.direction} trade at current backend LTP. No broker order.`}
                          className={`book-btn disabled:opacity-50${isBooking ? ' opacity-50' : ''}`}
                          style={{ cursor: isBooking ? 'wait' : 'pointer' }}>
                          {isBooking ? '…' : 'BOOK'}
                        </button>
                      </td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>

      {/* Closed Trades (Session) — always visible below active trades */}
      <div className="border-t" style={{ borderColor: 'var(--tk-border-1)' }}>
        <div className="px-3 py-1.5 flex items-center gap-2" style={{ background: 'var(--tk-bg-3)' }}>
          <span className="font-semibold" style={{ fontSize: 11, color: 'var(--tk-fg-2)', fontFamily: 'var(--tk-font-sans)' }}>
            Closed Trades (Session)
          </span>
          {sessionClosedTrades.length > 0 && (
            <span className="tk-pill tk-pill-dim">{sessionClosedTrades.length}</span>
          )}
        </div>
        {sessionClosedTrades.length === 0 ? (
          <div className="px-4 py-6 text-center">
            <div className="manual-empty">
              <div className="m1">No closed trades this session.</div>
            </div>
          </div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full border-collapse" style={{ minWidth: 900 }}>
                <thead>
                  <tr className="manual-tbl-head">
                    {['ENTRY','EXIT','STRIKE','DIR','LOTS','ENTRY PX','EXIT PX','PTS','REALIZED P&L','REASON','SOURCE'].map(h => (
                      <th key={h} className="tk-th">{h}</th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {sessionClosedTrades.map((trade) => {
                    const pts = trade.direction === 'LONG'
                      ? (trade.exit_price ?? 0) - trade.entry_price
                      : trade.entry_price - (trade.exit_price ?? 0);
                    const pnl = trade.realized_pnl ?? 0;
                    return (
                      <tr key={trade.manual_trade_id} style={{ opacity: 0.75 }}>
                        <td className="tk-td" style={{ color: 'var(--tk-fg-4)', fontSize: 10 }}>
                          {new Date(trade.entry_time).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}
                        </td>
                        <td className="tk-td" style={{ color: 'var(--tk-fg-4)', fontSize: 10 }}>
                          {trade.exit_time
                            ? new Date(trade.exit_time).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
                            : '—'}
                        </td>
                        <td className="tk-td" style={{ color: 'var(--tk-fg-3)' }}>
                          {trade.label}
                          {trade.strike_price > 0 && <span className="ml-1" style={{ color: 'var(--tk-fg-4)', fontSize: 9 }}>{trade.strike_price}</span>}
                        </td>
                        <td className="tk-td font-semibold" style={{ color: trade.direction === 'LONG' ? 'var(--tk-up)' : 'var(--tk-down)' }}>
                          {trade.direction}
                        </td>
                        <td className="tk-td" style={{ color: 'var(--tk-fg-3)' }}>{trade.lots}</td>
                        <td className="tk-td" style={{ color: 'var(--tk-fg-3)' }}>₹{trade.entry_price.toFixed(2)}</td>
                        <td className="tk-td" style={{ color: 'var(--tk-fg-2)' }}>₹{(trade.exit_price ?? 0).toFixed(2)}</td>
                        <td className="tk-td font-semibold" style={{ color: pts >= 0 ? 'var(--tk-up)' : 'var(--tk-down)' }}>
                          {pts >= 0 ? '+' : ''}{pts.toFixed(2)}
                        </td>
                        <td className="tk-td font-semibold" style={{ color: pnl >= 0 ? 'var(--tk-up)' : 'var(--tk-down)' }}>
                          {pnl >= 0 ? '+' : ''}₹{pnl.toFixed(2)}
                        </td>
                        <td className="tk-td">
                          <span className="tk-pill tk-pill-dim">{trade.exit_reason ?? '—'}</span>
                        </td>
                        <td className="tk-td" style={{ color: 'var(--tk-fg-3)' }}>{trade.source}</td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
          </div>
        )}
      </div>

      {/* Footer */}
      <div className="manual-foot">
        <span className="font-semibold" style={{ color: 'var(--text-hi)' }}>Active: {trades.length}</span>
        <span className="font-semibold" style={{ color: totalMTM >= 0 ? 'var(--bull)' : 'var(--bear)' }}>
          Live MTM: ₹{totalMTM.toLocaleString('en-IN', { minimumFractionDigits: 2 })}
        </span>
        {sessionClosedTrades.length > 0 && (
          <span className="font-semibold" style={{ color: totalRealizedPnl >= 0 ? 'var(--bull)' : 'var(--bear)' }}>
            Closed: {sessionClosedTrades.length} · P&amp;L ₹{totalRealizedPnl.toLocaleString('en-IN', { minimumFractionDigits: 2 })}
          </span>
        )}
        <span style={{ color: 'var(--text-lo)', fontSize: 10 }}>Auto strategy trades are in the P&amp;L table above.</span>
      </div>
    </div>
  );
};

export default OngoingTradesTable;
