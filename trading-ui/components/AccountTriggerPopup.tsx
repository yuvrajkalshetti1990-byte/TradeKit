'use client'

import React from 'react';

/**
 * Phase F decomposition (AccountSummary — the draggable "trigger" popup shown
 * when a TRIG cell is clicked). All buttons here are `disabled` in current
 * main (no onClick) — this is dead/future PAPER-entry UI, not a live control
 * path. Extracted verbatim; the parent AccountSummary keeps 100% of the drag
 * state/effects (popupPosition, isDragging, dragOffset, popupRef, and the
 * mousemove/mouseup + open-position effects) and passes down only what this
 * component renders. Deliberately NOT reusing the shared useDraggablePopup
 * hook from ManualTradeTicket.tsx here — the original effect re-centers on
 * `triggerPopup?.show` (a boolean), which does NOT refire when a different
 * row's TRIG is clicked while the popup is already open (a pre-existing
 * quirk). Reusing the identity-keyed shared hook would silently change that
 * corner-case behavior, so the original state/effects stay untouched in the
 * parent instead.
 */
export interface TriggerPopupData {
  strike: string;
  price: string;
  ceStrike: string;
  peStrike: string;
  cePrice: string;
  pePrice: string;
}

interface Props {
  popup: TriggerPopupData;
  position: { x: number; y: number };
  isDragging: boolean;
  popupRef: React.RefObject<HTMLDivElement | null>;
  onMouseDownHeader: (e: React.MouseEvent) => void;
  onClose: () => void;
}

export default function AccountTriggerPopup({
  popup, position, isDragging, popupRef, onMouseDownHeader, onClose,
}: Props) {
  return (
    <div
      ref={popupRef}
      className="fixed z-50 bg-[#c0c8d4] border-2 border-blue-600 rounded shadow-xl"
      style={{
        left: position.x,
        top: position.y,
        cursor: isDragging ? 'grabbing' : 'default'
      }}
    >
      {/* Header with Trade button - Draggable */}
      <div
        className="flex items-center justify-between px-3 py-2 border-b border-gray-400 cursor-grab active:cursor-grabbing"
        onMouseDown={onMouseDownHeader}
      >
        <span className="px-4 py-1 bg-gray-400/50 text-gray-600 text-sm font-bold rounded">
          {popup.strike}
        </span>
        <button
          onClick={onClose}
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
            <span className="text-black font-semibold">{popup.ceStrike}</span>
          </div>
          <div className="flex justify-between pl-4">
            <span className="text-gray-500 text-[10px]">CE Price</span>
            <span className="text-blue-600 font-semibold">₹{popup.cePrice}</span>
          </div>
          <div className="flex justify-between">
            <span className="text-gray-600">Strike(PE)</span>
            <span className="text-black font-semibold">{popup.peStrike}</span>
          </div>
          <div className="flex justify-between pl-4">
            <span className="text-gray-500 text-[10px]">PE Price</span>
            <span className="text-red-600 font-semibold">₹{popup.pePrice}</span>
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
  );
}
