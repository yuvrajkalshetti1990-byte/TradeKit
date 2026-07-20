'use client';

import React from 'react';

// Phase F decomposition (StrategySettingsModal §1 SETUP: INDEX & TIME).
// Pure presentational — the parent modal remains the state/save owner; this
// component receives the raw setState functions and calls them exactly as the
// original inline JSX did. No behavior change.
export interface ExpiryDateValue {
  dd: string;
  mm: string;
  yy: string;
}

interface Props {
  indexSelection: string;
  setIndexSelection: (v: string) => void;
  expiryDate: ExpiryDateValue;
  setExpiryDate: React.Dispatch<React.SetStateAction<ExpiryDateValue>>;
}

export default function SetupIndexTimeSection({
  indexSelection,
  setIndexSelection,
  expiryDate,
  setExpiryDate,
}: Props) {
  return (
    <div>
      <div className="text-xs text-[#787b86] font-semibold uppercase mb-4">
        ========== 1. SETUP: INDEX &amp; TIME ==========
      </div>

      <div className="space-y-4">
        {/* Index Selection */}
        <div className="flex items-center gap-3">
          <label className="text-[#d1d4dc] min-w-[120px]">Index Selection</label>
          <select
            value={indexSelection}
            onChange={(e) => setIndexSelection(e.target.value)}
            className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] min-w-[80px]"
          >
            <option>NIFTY</option>
            <option>BANKNIFTY</option>
          </select>
        </div>

        {/* Expiry Date */}
        <div className="flex items-center gap-3">
          <label className="text-[#d1d4dc] min-w-[120px]">Expiry Date</label>
          <input
            type="text"
            value={expiryDate.dd}
            onChange={(e) => setExpiryDate({ ...expiryDate, dd: e.target.value })}
            className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-16"
            placeholder="DD"
          />
          <span className="text-[#787b86]">-</span>
          <input
            type="text"
            value={expiryDate.mm}
            onChange={(e) => setExpiryDate({ ...expiryDate, mm: e.target.value })}
            className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-16"
            placeholder="MM"
          />
          <span className="text-[#787b86]">-</span>
          <input
            type="text"
            value={expiryDate.yy}
            onChange={(e) => setExpiryDate({ ...expiryDate, yy: e.target.value })}
            className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-16"
            placeholder="YY"
          />
        </div>
      </div>
    </div>
  );
}
