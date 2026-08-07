'use client';

import React from 'react';

// Phase F decomposition (StrategySettingsModal §2 STRIKE SELECTION (MASTER)).
// Pure presentational — strikes array + setter are owned by the parent modal
// (handleSave / fetchConfig read and write this exact state). No behavior change.
export interface StrikeRow {
  id: number;
  enabled: boolean;
  chart: boolean;
  index: boolean;
  price: string;
  atm?: boolean;
  // Per-strike overrides of the leg-wide lots / max trades. Empty string means
  // INHERIT the leg value — which is NOT the same as "0". For max trades 0 is a
  // real value meaning unlimited, so blank and 0 must stay distinguishable all
  // the way to the backend (blank → null → inherit).
  // Edited in the Short/Long sections; stored here so the strikes payload owns them.
  shortLots?: string;
  longLots?: string;
  shortMaxTrades?: string;
  longMaxTrades?: string;
}

interface Props {
  strikes: StrikeRow[];
  setStrikes: React.Dispatch<React.SetStateAction<StrikeRow[]>>;
}

export default function StrikeSelectionSection({ strikes, setStrikes }: Props) {
  return (
    <div>
      <div className="text-xs text-[#787b86] font-semibold uppercase mb-4">
        ========== 2. STRIKE SELECTION (MASTER) ==========
      </div>

      <div className="space-y-2">
        {strikes.map((strike, idx) => (
          <div key={strike.id} className="flex items-center gap-3">
            <input
              type="checkbox"
              checked={strike.enabled}
              onChange={(e) => {
                const newStrikes = [...strikes];
                newStrikes[idx].enabled = e.target.checked;
                setStrikes(newStrikes);
              }}
              className="w-4 h-4"
            />
            <label className="text-[#d1d4dc] min-w-[20px]">En</label>

            <input
              type="checkbox"
              checked={strike.chart}
              onChange={(e) => {
                const newStrikes = [...strikes];
                newStrikes[idx].chart = e.target.checked;
                setStrikes(newStrikes);
              }}
              className="w-4 h-4"
            />
            <label className="text-[#d1d4dc] min-w-[35px]">Chart</label>

            <input
              type="checkbox"
              checked={strike.index}
              onChange={(e) => {
                const newStrikes = [...strikes];
                newStrikes[idx].index = e.target.checked;
                setStrikes(newStrikes);
              }}
              className="w-4 h-4"
            />
            <label className="text-[#d1d4dc] min-w-[30px]">Ind</label>

            <label className="text-[#d1d4dc] min-w-[50px]">
              Strike {strike.id} {strike.atm ? '(ATM)' : ''}
            </label>

            <input
              type="text"
              value={strike.price}
              onChange={(e) => {
                const newStrikes = [...strikes];
                newStrikes[idx].price = e.target.value;
                setStrikes(newStrikes);
              }}
              className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
            />
          </div>
        ))}
      </div>
    </div>
  );
}
