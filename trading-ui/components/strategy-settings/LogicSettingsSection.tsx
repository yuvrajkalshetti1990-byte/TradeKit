'use client';

import React from 'react';

// Phase F decomposition (StrategySettingsModal §3 LOGIC SETTINGS). Pure
// presentational — all state and handleSave ownership stays in the parent.
export interface VwapScope {
  s1: boolean;
  s2: boolean;
  s3: boolean;
  s4: boolean;
  s5: boolean;
}

interface Props {
  calcMode: string;
  setCalcMode: (v: string) => void;
  filterChop: boolean;
  setFilterChop: (v: boolean) => void;
  chopValue: string;
  setChopValue: (v: string) => void;
  breakdownWindow: string;
  setBreakdownWindow: (v: string) => void;
  useMomentum: boolean;
  setUseMomentum: (v: boolean) => void;
  useTrend: boolean;
  setUseTrend: (v: boolean) => void;
  useVwapRev: boolean;
  setUseVwapRev: (v: boolean) => void;
  minRevSize: string;
  setMinRevSize: (v: string) => void;
  restrictVwapScope: boolean;
  setRestrictVwapScope: (v: boolean) => void;
  vwapScope: VwapScope;
  setVwapScope: React.Dispatch<React.SetStateAction<VwapScope>>;
}

export default function LogicSettingsSection({
  calcMode, setCalcMode,
  filterChop, setFilterChop,
  chopValue, setChopValue,
  breakdownWindow, setBreakdownWindow,
  useMomentum, setUseMomentum,
  useTrend, setUseTrend,
  useVwapRev, setUseVwapRev,
  minRevSize, setMinRevSize,
  restrictVwapScope, setRestrictVwapScope,
  vwapScope, setVwapScope,
}: Props) {
  return (
    <div>
      <div className="text-xs text-[#787b86] font-semibold uppercase mb-4">
        ========== 3. LOGIC SETTINGS ==========
      </div>

      <div className="space-y-4">
        {/* Calc Mode */}
        <div className="flex items-center gap-3">
          <label className="text-[#d1d4dc] min-w-[120px]">Calc Mode</label>
          <select
            value={calcMode}
            onChange={(e) => setCalcMode(e.target.value)}
            className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc]"
          >
            <option>Auto</option>
            <option>Strict</option>
            <option>Simple</option>
          </select>

          <input
            type="checkbox"
            checked={filterChop}
            onChange={(e) => setFilterChop(e.target.checked)}
            className="w-4 h-4 ml-6"
          />
          <label className="text-[#d1d4dc]">Filter Chop &gt;</label>
          <input
            type="text"
            value={chopValue}
            onChange={(e) => setChopValue(e.target.value)}
            className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
          />
        </div>

        {/* Breakdown Window */}
        <div className="flex items-center gap-3">
          <label className="text-[#d1d4dc] min-w-[120px]">Breakdown Window</label>
          <input
            type="text"
            value={breakdownWindow}
            onChange={(e) => setBreakdownWindow(e.target.value)}
            className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
          />
        </div>

        {/* Toggles */}
        <div className="flex items-center gap-6">
          <div className="flex items-center gap-2">
            <input
              type="checkbox"
              checked={useMomentum}
              onChange={(e) => setUseMomentum(e.target.checked)}
              className="w-4 h-4"
            />
            <label className="text-[#d1d4dc]">Use Momentum</label>
          </div>

          <div className="flex items-center gap-2">
            <input
              type="checkbox"
              checked={useTrend}
              onChange={(e) => setUseTrend(e.target.checked)}
              className="w-4 h-4"
            />
            <label className="text-[#d1d4dc]">Use Trend</label>
          </div>

          <div className="flex items-center gap-2">
            <input
              type="checkbox"
              checked={useVwapRev}
              onChange={(e) => setUseVwapRev(e.target.checked)}
              className="w-4 h-4"
            />
            <label className="text-[#d1d4dc]">Use VWAP Rev</label>
          </div>
        </div>

        {/* Min Reversal Size */}
        <div className="flex items-center gap-3">
          <label className="text-[#d1d4dc] min-w-[120px]">Min Rev Size</label>
          <input
            type="text"
            value={minRevSize}
            onChange={(e) => setMinRevSize(e.target.value)}
            className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
          />
        </div>

        {/* VWAP Scope */}
        <div className="flex items-center gap-3">
          <input
            type="checkbox"
            checked={restrictVwapScope}
            onChange={(e) => setRestrictVwapScope(e.target.checked)}
            className="w-4 h-4"
          />
          <label className="text-[#d1d4dc] min-w-[120px]">Restrict VWAP Scope?</label>

          {(['s1', 's2', 's3', 's4', 's5'] as const).map((scope) => (
            <div key={scope} className="flex items-center gap-1">
              <input
                type="checkbox"
                checked={vwapScope[scope]}
                onChange={(e) => setVwapScope({ ...vwapScope, [scope]: e.target.checked })}
                className="w-4 h-4"
              />
              <label className="text-[#d1d4dc] text-xs">{scope.toUpperCase()}</label>
            </div>
          ))}
        </div>
      </div>
    </div>
  );
}
