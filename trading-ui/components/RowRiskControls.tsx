'use client'

import React from 'react';

/**
 * Phase F decomposition (AccountSummary — the row risk-controls UI/dialog,
 * PNL-B: per-row trade-keyed PAPER SL/TARGET controls). Pure presentational —
 * the parent AccountSummary keeps ALL state (rowRisk, rowRiskErr,
 * rowRiskSaving, dirtyRowRiskRef) and the save/clear API calls. Extracting
 * this cell does not change BOOK, risk-control, MTM, or trade-management
 * behavior — it renders the exact original markup off props.
 */
interface Props {
  sl: string;
  target: string;
  error: string | undefined;
  saving: boolean;
  onChangeSl: (value: string) => void;
  onChangeTarget: (value: string) => void;
  onSave: () => void;
  onClear: () => void;
}

export default function RowRiskControls({
  sl, target, error, saving,
  onChangeSl, onChangeTarget, onSave, onClear,
}: Props) {
  return (
    <div className="flex flex-col gap-0.5">
      <div className="flex items-center gap-0.5">
        <input
          type="number"
          step="any"
          placeholder="SL"
          title="Row SL in ₹ (compared to floating P&L). Empty = no SL."
          value={sl}
          onChange={(e) => onChangeSl(e.target.value)}
          className="w-12 bg-gray-600 border border-gray-500 rounded px-1 py-0.5 text-gray-100 text-[9px]"
        />
        <input
          type="number"
          step="any"
          min="0"
          placeholder="TGT"
          title="Row Target in ₹ (>0, compared to floating P&L). Empty = no target."
          value={target}
          onChange={(e) => onChangeTarget(e.target.value)}
          className="w-12 bg-gray-600 border border-gray-500 rounded px-1 py-0.5 text-gray-100 text-[9px]"
        />
      </div>
      <div className="flex items-center gap-0.5">
        <button
          onClick={onSave}
          disabled={saving}
          className="px-1 py-0.5 text-[8px] font-bold rounded bg-blue-600 hover:bg-blue-700 text-white disabled:opacity-50"
        >
          {saving ? '…' : 'Save'}
        </button>
        <button
          onClick={onClear}
          disabled={saving}
          className="px-1 py-0.5 text-[8px] font-bold rounded bg-gray-700 hover:bg-gray-600 text-gray-200 disabled:opacity-50"
        >
          Clear
        </button>
      </div>
      {error && (
        <span className="text-red-400 text-[8px] whitespace-nowrap">{error}</span>
      )}
    </div>
  );
}
