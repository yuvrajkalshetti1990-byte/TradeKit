'use client'

import React, { useEffect, useRef, useState } from 'react';

/**
 * ManualTradeTicket — the shared manual-PAPER ticket core (Phase C, audit #13/#14).
 *
 * One implementation of the form state, validation guards, LIMIT-price attach rule
 * and draggable-popup behavior used by BOTH operator doors:
 *   - Row ticket (StrikePricesTable)  — STRADDLE semantics, source: 'ROW'
 *   - QTP panel  (QtpPanel)           — SINGLE_LEG semantics, source: 'QTP'
 *
 * The two doors intentionally submit DIFFERENT instruments (CLAUDE.md §11): the
 * row ticket trades the whole straddle by label (no instrument_type/leg, exit by
 * label+direction), QTP trades individual CE/PE legs (instrument_type SINGLE_LEG,
 * exit by manual_trade_id). That divergence is certified behavior — payload
 * assembly therefore stays at each call site, and this module owns only the parts
 * that are provably identical, so the certified payloads cannot drift.
 */

/** Both doors show this exact message when Trigger Price is enabled. */
export const TRIGGER_NOT_IMPLEMENTED = '❌ Trigger price PAPER simulation not implemented yet.';
/** Both doors validate lots with this exact message. */
export const LOTS_INVALID = '❌ Lots must be a positive integer.';

export interface ManualTicketForm {
  lots: string;
  setLots: (v: string) => void;
  price: string;
  setPrice: (v: string) => void;
  marketPrice: boolean;
  setMarketPrice: (v: boolean) => void;
  marketProtection: boolean;
  setMarketProtection: (v: boolean) => void;
  triggerEnabled: boolean;
  setTriggerEnabled: (v: boolean) => void;
  triggerPrice: string;
  setTriggerPrice: (v: string) => void;
  submitting: boolean;
  setSubmitting: (v: boolean) => void;
  /** parseInt(lots); null when not a positive integer — caller shows LOTS_INVALID. */
  parseLots: () => number | null;
  /** 'MARKET' | 'LIMIT' from the Market Price checkbox. */
  priceMode: () => 'MARKET' | 'LIMIT';
  /** Attach the LIMIT price exactly like both originals: only when !marketPrice && price. */
  withLimitPrice: (body: Record<string, unknown>) => Record<string, unknown>;
}

export function useManualTicketForm(): ManualTicketForm {
  const [lots, setLots] = useState('1');
  const [price, setPrice] = useState('');
  const [marketPrice, setMarketPrice] = useState(true);
  const [marketProtection, setMarketProtection] = useState(false);
  const [triggerEnabled, setTriggerEnabled] = useState(false);
  const [triggerPrice, setTriggerPrice] = useState('');
  const [submitting, setSubmitting] = useState(false);

  const parseLots = () => {
    const v = parseInt(lots);
    return !v || v <= 0 ? null : v;
  };
  const priceMode = (): 'MARKET' | 'LIMIT' => (marketPrice ? 'MARKET' : 'LIMIT');
  const withLimitPrice = (body: Record<string, unknown>) => {
    if (!marketPrice && price) body.price = parseFloat(price);
    return body;
  };

  return {
    lots, setLots, price, setPrice, marketPrice, setMarketPrice,
    marketProtection, setMarketProtection, triggerEnabled, setTriggerEnabled,
    triggerPrice, setTriggerPrice, submitting, setSubmitting,
    parseLots, priceMode, withLimitPrice,
  };
}

/**
 * Shared draggable-popup behavior — identical logic previously duplicated in
 * ManualTradePopup (StrikePricesTable) and the QTP popup (page.tsx).
 *
 * `basePosition` is the anchor: the popup renders there until dragged, and a NEW
 * basePosition object (fresh identity) re-anchors it. That reproduces both
 * originals without an effect: the row popup remounts per open (stable base for
 * its lifetime), and QtpPanel passes a fresh object per open click (re-centered
 * on open, drag preserved while open — exactly the old page-owned behavior).
 */
export function useDraggablePopup(basePosition: { x: number; y: number }) {
  const [drag, setDrag] = useState<{ base: { x: number; y: number }; pos: { x: number; y: number } } | null>(null);
  const [isDragging, setIsDragging] = useState(false);
  const [dragOffset, setDragOffset] = useState({ x: 0, y: 0 });
  const popupRef = useRef<HTMLDivElement>(null);

  const position = drag && drag.base === basePosition ? drag.pos : basePosition;

  const handleDragStart = (e: React.MouseEvent) => {
    if (popupRef.current) {
      const rect = popupRef.current.getBoundingClientRect();
      setDragOffset({ x: e.clientX - rect.left, y: e.clientY - rect.top });
      setIsDragging(true);
    }
  };

  useEffect(() => {
    const handleMouseMove = (e: MouseEvent) => {
      if (isDragging) {
        setDrag({ base: basePosition, pos: { x: e.clientX - dragOffset.x, y: e.clientY - dragOffset.y } });
      }
    };
    const handleMouseUp = () => setIsDragging(false);
    if (isDragging) {
      document.addEventListener('mousemove', handleMouseMove);
      document.addEventListener('mouseup', handleMouseUp);
    }
    return () => {
      document.removeEventListener('mousemove', handleMouseMove);
      document.removeEventListener('mouseup', handleMouseUp);
    };
  }, [isDragging, dragOffset, basePosition]);

  return { position, isDragging, popupRef, handleDragStart };
}

/**
 * Shared form fields: Lots + Price inputs, Market Price / Market Protection
 * checkboxes, Trigger Price checkbox + input. One structure, two skins — the
 * 'row' variant keeps the gray Tailwind styling of the original ManualTradePopup,
 * the 'qtp' variant keeps the CSS-var styling of the original QTP popup.
 */
export function TicketFormFields({ form, variant }: { form: ManualTicketForm; variant: 'row' | 'qtp' }) {
  if (variant === 'row') {
    return (
      <>
        {/* Qty and Price Fields */}
        <div className="grid grid-cols-2 gap-3">
          <div>
            <label className="block text-xs text-gray-300 mb-1 font-bold">Lots</label>
            <input
              type="number"
              value={form.lots}
              onChange={(e) => form.setLots(e.target.value)}
              min="1"
              className="w-full bg-gray-700 border border-gray-600 rounded px-3 py-2 text-white text-sm focus:outline-none focus:border-blue-400"
              placeholder="Lots"
            />
          </div>
          <div>
            <label className="block text-xs text-gray-300 mb-1 font-bold">Price</label>
            <input
              type="number"
              value={form.price}
              onChange={(e) => form.setPrice(e.target.value)}
              disabled={form.marketPrice}
              className={`w-full bg-gray-700 border border-gray-600 rounded px-3 py-2 text-white text-sm focus:outline-none focus:border-blue-400 ${form.marketPrice ? 'opacity-50 cursor-not-allowed' : ''}`}
              placeholder="Enter price"
            />
          </div>
        </div>

        {/* Market Price & Market Protection Checkboxes */}
        <div className="flex flex-col gap-2">
          <label className="flex items-center space-x-2 cursor-pointer">
            <input
              type="checkbox"
              checked={form.marketPrice}
              onChange={(e) => form.setMarketPrice(e.target.checked)}
              className="w-4 h-4 accent-blue-500"
            />
            <span className="text-sm text-gray-300">Market Price</span>
          </label>
          <label className="flex items-center space-x-2 cursor-pointer" title="Paper-only flag. Broker market protection applies only in future LIVE mode.">
            <input
              type="checkbox"
              checked={form.marketProtection}
              onChange={(e) => form.setMarketProtection(e.target.checked)}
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
              checked={form.triggerEnabled}
              onChange={(e) => form.setTriggerEnabled(e.target.checked)}
              className="w-4 h-4 accent-blue-500"
            />
            <span className="text-sm text-gray-300 font-bold">Trigger Price</span>
          </label>
          {form.triggerEnabled && (
            <input
              type="number"
              value={form.triggerPrice}
              onChange={(e) => form.setTriggerPrice(e.target.value)}
              className="w-full bg-gray-700 border border-gray-600 rounded px-3 py-2 text-white text-sm focus:outline-none focus:border-blue-400"
              placeholder="Enter trigger price"
            />
          )}
        </div>
      </>
    );
  }

  // 'qtp' variant — CSS-var styling from the original QTP popup, unchanged.
  return (
    <>
      {/* Qty and Price Fields */}
      <div className="grid grid-cols-2 gap-3">
        <div>
          <div className="text-[10px] font-bold uppercase tracking-wider mb-1.5" style={{ color: 'var(--text-mid)' }}>Lots</div>
          <input
            type="number"
            value={form.lots}
            onChange={(e) => form.setLots(e.target.value)}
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
            value={form.price}
            onChange={(e) => form.setPrice(e.target.value)}
            disabled={form.marketPrice}
            className={`w-full rounded-md px-3 py-2 text-sm focus:outline-none${form.marketPrice ? ' opacity-40 cursor-not-allowed' : ''}`}
            style={{ background: 'var(--bg-3)', border: '1px solid var(--line)', color: 'var(--text-hi)', fontFamily: 'var(--tk-font-mono)' }}
            placeholder="Enter price"
          />
        </div>
      </div>

      {/* Checkboxes */}
      <div className="flex flex-col gap-2">
        {[
          { label: 'Market Price', checked: form.marketPrice, onChange: (v: boolean) => form.setMarketPrice(v), title: undefined },
          { label: 'Market Protection', checked: form.marketProtection, onChange: (v: boolean) => form.setMarketProtection(v), title: 'Paper-only flag. Broker market protection applies only in future LIVE mode.' },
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
            checked={form.triggerEnabled}
            onChange={(e) => form.setTriggerEnabled(e.target.checked)}
            className="w-4 h-4 rounded"
            style={{ accentColor: 'var(--accent)' }}
          />
          <span className="text-sm font-bold" style={{ color: 'var(--text)' }}>Trigger Price</span>
        </label>
        {form.triggerEnabled && (
          <input
            type="number"
            value={form.triggerPrice}
            onChange={(e) => form.setTriggerPrice(e.target.value)}
            className="w-full rounded-md px-3 py-2 text-sm focus:outline-none"
            style={{ background: 'var(--bg-3)', border: '1px solid var(--line)', color: 'var(--text-hi)', fontFamily: 'var(--tk-font-mono)' }}
            placeholder="Enter trigger price"
          />
        )}
      </div>
    </>
  );
}
