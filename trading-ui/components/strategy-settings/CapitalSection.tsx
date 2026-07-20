'use client';

import React from 'react';

// Phase F decomposition (StrategySettingsModal §7 CAPITAL). Pure
// presentational — state ownership stays in the parent. maxCapitalPerTrade /
// riskPercentage are display-only (disabled) exactly as in the original: the
// engine does not consume them (position size is by Lots).
interface Props {
  initialCapital: string;
  setInitialCapital: (v: string) => void;
  maxCapitalPerTrade: string;
  riskPercentage: string;
}

export default function CapitalSection({
  initialCapital, setInitialCapital,
  maxCapitalPerTrade, riskPercentage,
}: Props) {
  return (
    <div>
      <div className="text-xs text-[#787b86] font-semibold uppercase mb-4">
        ========== 7. CAPITAL ==========
      </div>

      <div className="space-y-4">
        <div className="flex items-center gap-3">
          <label className="text-[#d1d4dc] min-w-[150px]">Initial Capital (₹)</label>
          <input
            type="text"
            value={initialCapital}
            onChange={(e) => setInitialCapital(e.target.value)}
            className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-32"
          />
        </div>

        <div className="flex items-center gap-3 opacity-60">
          <label className="text-[#787b86] min-w-[150px]">Max Capital Per Trade (₹)</label>
          <input
            type="text"
            value={maxCapitalPerTrade}
            disabled
            title="Not currently used. Position sizing is controlled by Lots."
            className="bg-[#23262f] border border-[#3a3e49] rounded px-3 py-1 text-[#787b86] w-32 cursor-not-allowed"
          />
        </div>

        <div className="flex items-center gap-3 opacity-60">
          <label className="text-[#787b86] min-w-[150px]">Risk per Trade (%)</label>
          <input
            type="text"
            value={riskPercentage}
            disabled
            title="Not currently used. Position sizing is controlled by Lots."
            className="bg-[#23262f] border border-[#3a3e49] rounded px-3 py-1 text-[#787b86] w-28 cursor-not-allowed"
          />
        </div>

        <div className="text-[11px] text-[#787b86] italic">
          Not currently used. Position sizing is controlled by Lots.
        </div>
      </div>
    </div>
  );
}
