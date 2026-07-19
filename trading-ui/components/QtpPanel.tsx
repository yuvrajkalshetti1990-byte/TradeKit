'use client'

import React, { useEffect, useState } from 'react';
import { getManualTradesRaw, getStrategyConfigRaw, manualTradeEntry, manualTradeExit } from '@/services/strategy';
import {
  LOTS_INVALID, TRIGGER_NOT_IMPLEMENTED, TicketFormFields,
  useDraggablePopup, useManualTicketForm,
} from '@/components/ManualTradeTicket';

/**
 * QtpPanel — the Quick Trade Panel, extracted from app/page.tsx (Phase C,
 * audit #13). SINGLE_LEG semantics (source: 'QTP'): each selected CE/PE tile is
 * one single-leg PAPER trade; exits resolve to an ACTIVE trade by
 * manual_trade_id (QTP-4/QTP-4B — moved verbatim). Popup UI preserved exactly
 * (CLAUDE.md §11). The shared ticket core (ManualTradeTicket) owns the form
 * state, guards and drag behavior; payload assembly stays here because QTP's
 * instrument semantics are certified and door-specific.
 *
 * Keep this component MOUNTED (it returns null when closed) — selections, lots
 * and results persist across close/open, as they did when page.tsx owned them.
 */

// QTP-4: leg-aware selection. CE and PE are independent legs keyed by
// `${label}:${leg}` — selecting a CE tile never auto-selects its PE tile.
type QtpSelectedLeg = { label: string; strike: number; leg: 'CE' | 'PE' };

const QtpPanel = ({
  isOpen,
  onClose,
  initialPosition,
  validationActive,
  onOpenValidation,
}: {
  isOpen: boolean;
  onClose: () => void;
  /** Fresh object per open click — re-anchors the popup exactly like the old page-owned position state. */
  initialPosition: { x: number; y: number };
  validationActive: boolean;
  onOpenValidation: () => void;
}) => {
  const [qtpIndex, setQTPIndex] = useState('NIFTY');

  // QTP strike groups populated from saved Settings config per index — not hardcoded.
  const [qtpConfigStrikes, setQtpConfigStrikes] = useState<Record<string, { group: string; strikes: string[] }[]>>({});

  const fetchQtpConfigStrikes = async (idx: string) => {
    try {
      const res = await getStrategyConfigRaw(idx);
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
    if (!isOpen) return;
    fetchQtpConfigStrikes(qtpIndex);
  }, [isOpen, qtpIndex]);

  const [qtpSelectedLegs, setQtpSelectedLegs] = useState<Record<string, QtpSelectedLeg>>({});
  const qtpLegKey = (label: string, leg: 'CE' | 'PE') => `${label}:${leg}`;

  // Shared ticket core: lots/price/market/protection/trigger/submitting.
  const form = useManualTicketForm();
  const [qtpPinned, setQtpPinned] = useState(false);
  const [qtpResult, setQtpResult] = useState<string | null>(null);

  const { position, isDragging, popupRef, handleDragStart } = useDraggablePopup(initialPosition);

  const handleQTPEntry = async (direction: 'LONG' | 'SHORT') => {
    if (form.submitting) return;

    if (form.triggerEnabled) {
      setQtpResult(TRIGGER_NOT_IMPLEMENTED);
      return;
    }

    // QTP-4: each selected CE/PE tile is one SINGLE_LEG trade.
    const legs = Object.values(qtpSelectedLegs);
    if (legs.length === 0) {
      setQtpResult('❌ Select at least one CE/PE leg before entering.');
      return;
    }

    const lotsVal = form.parseLots();
    if (lotsVal === null) {
      setQtpResult(LOTS_INVALID);
      return;
    }

    form.setSubmitting(true);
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
          price_mode: form.priceMode(),
          market_protection: form.marketProtection,
          lots: lotsVal,
          instrument_type: 'SINGLE_LEG',
          leg,
        };
        form.withLimitPrice(body);
        const res = await manualTradeEntry(body);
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
    form.setSubmitting(false);
  };

  // QTP-4B: panel LX/SX resolves each selected CE/PE leg to its matching ACTIVE
  // single-leg manual trade (fetched fresh at click time) and exits by
  // manual_trade_id. It NEVER does a label+direction close for single-leg rows,
  // and never touches STRADDLE rows.
  const handleQTPExit = async (direction: 'LONG' | 'SHORT') => {
    if (form.submitting) return;
    const action = direction === 'LONG' ? 'LX' : 'SX';

    if (form.triggerEnabled) {
      setQtpResult(TRIGGER_NOT_IMPLEMENTED);
      return;
    }

    const legs = Object.values(qtpSelectedLegs);
    if (legs.length === 0) {
      setQtpResult(`❌ Select at least one CE/PE leg before ${action}.`);
      return;
    }

    form.setSubmitting(true);
    setQtpResult(null);

    // Fetch active single-leg trades fresh so the match reflects current truth.
    let activeTrades: Array<Record<string, unknown>> = [];
    try {
      const res = await getManualTradesRaw(qtpIndex);
      const data = await res.json();
      if (data.status === 'success') {
        activeTrades = (data.data?.trades ?? []) as Array<Record<string, unknown>>;
      } else {
        setQtpResult(`❌ ${data.detail || data.message || 'Could not load active trades.'}`);
        form.setSubmitting(false);
        return;
      }
    } catch {
      setQtpResult('❌ Network error — could not load active trades.');
      form.setSubmitting(false);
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
          price_mode: form.priceMode(),
        };
        form.withLimitPrice(body);
        const res = await manualTradeExit(body);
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
    form.setSubmitting(false);
  };

  if (!isOpen) return null;

  return (
    <div
      ref={popupRef}
      className="fixed w-full max-w-3xl max-h-[90vh] overflow-y-auto shadow-2xl rounded-xl"
      style={{
        left: position.x,
        top: position.y,
        cursor: isDragging ? 'grabbing' : 'default',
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
        onMouseDown={handleDragStart}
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
            onClick={onOpenValidation}
            className="px-3 py-1 rounded text-xs font-semibold transition-all"
            style={validationActive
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
            onClick={onClose}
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
                  disabled={form.submitting}
                  title="Creates a PAPER manual long entry. No broker order is placed."
                  className="py-2.5 rounded-md font-bold text-sm transition-all disabled:opacity-50 disabled:cursor-not-allowed"
                  style={{ background: 'var(--bull)', color: '#001a06', border: 'none' }}
                >
                  LE — Long Entry
                </button>
                <button
                  onClick={() => handleQTPExit('LONG')}
                  disabled={form.submitting}
                  title="Exits the selected CE/PE leg's active PAPER long trade by trade id at current leg LTP. No broker order."
                  className="py-2.5 rounded-md font-bold text-sm transition-all disabled:opacity-50 disabled:cursor-not-allowed"
                  style={{ background: 'color-mix(in oklch, var(--bull) 18%, var(--bg-2))', color: 'var(--bull)', border: '1px solid color-mix(in oklch, var(--bull) 35%, var(--line))' }}
                >
                  LX — Long Exit
                </button>
                <button
                  onClick={() => handleQTPEntry('SHORT')}
                  disabled={form.submitting}
                  title="Creates a PAPER manual short entry. No broker order is placed."
                  className="py-2.5 rounded-md font-bold text-sm transition-all disabled:opacity-50 disabled:cursor-not-allowed"
                  style={{ background: 'var(--bear)', color: '#1a0002', border: 'none' }}
                >
                  SE — Short Entry
                </button>
                <button
                  onClick={() => handleQTPExit('SHORT')}
                  disabled={form.submitting}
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

            {/* Lots / Price / Market / Protection / Trigger — shared ticket fields */}
            <TicketFormFields form={form} variant="qtp" />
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
  );
};

export default QtpPanel;
