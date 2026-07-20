'use client';

import React from 'react';

// Phase F decomposition (StrategySettingsModal §6 VISUALS). Pure
// presentational — all state and handleSave ownership stays in the parent.
interface Props {
  mainTable: string;
  setMainTable: (v: string) => void;
  pnlTable: string;
  setPnlTable: (v: string) => void;
  showRegime: boolean;
  setShowRegime: (v: boolean) => void;
  showIndReg: boolean;
  setShowIndReg: (v: boolean) => void;
  showTMode: boolean;
  setShowTMode: (v: boolean) => void;
  showTType: boolean;
  setShowTType: (v: boolean) => void;
  showSuperTrend: boolean;
  setShowSuperTrend: (v: boolean) => void;
  superTrendFactor: string;
  setSuperTrendFactor: (v: string) => void;
  superTrendPeriod: string;
  setSuperTrendPeriod: (v: string) => void;
  showEma20: boolean;
  setShowEma20: (v: boolean) => void;
  emaPeriod: string;
  setEmaPeriod: (v: string) => void;
  showVwap: boolean;
  setShowVwap: (v: boolean) => void;
  showVwma: boolean;
  setShowVwma: (v: boolean) => void;
  vwmaLength: string;
  setVwmaLength: (v: string) => void;
  showMomLabels: boolean;
  setShowMomLabels: (v: boolean) => void;
  showDirLabels: boolean;
  setShowDirLabels: (v: boolean) => void;
}

export default function VisualsSection({
  mainTable, setMainTable,
  pnlTable, setPnlTable,
  showRegime, setShowRegime,
  showIndReg, setShowIndReg,
  showTMode, setShowTMode,
  showTType, setShowTType,
  showSuperTrend, setShowSuperTrend,
  superTrendFactor, setSuperTrendFactor,
  superTrendPeriod, setSuperTrendPeriod,
  showEma20, setShowEma20,
  emaPeriod, setEmaPeriod,
  showVwap, setShowVwap,
  showVwma, setShowVwma,
  vwmaLength, setVwmaLength,
  showMomLabels, setShowMomLabels,
  showDirLabels, setShowDirLabels,
}: Props) {
  return (
    <div>
      <div className="text-xs text-[#787b86] font-semibold uppercase mb-4">
        ========== 6. VISUALS ==========
      </div>

      <div className="space-y-4">
        {/* Main Table */}
        <div className="flex items-center gap-3">
          <label className="text-[#d1d4dc] min-w-[80px]">Main Table</label>
          <select
            value={mainTable}
            onChange={(e) => setMainTable(e.target.value)}
            className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc]"
          >
            <option>Hide</option>
            <option>Show</option>
          </select>

          <label className="text-[#d1d4dc] min-w-[80px] ml-6">P&amp;L Table</label>
          <select
            value={pnlTable}
            onChange={(e) => setPnlTable(e.target.value)}
            className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc]"
          >
            <option>Bottom m</option>
            <option>Top</option>
            <option>Hide</option>
          </select>
        </div>

        {/* Regime & Indicators Checkboxes */}
        <div className="flex items-center gap-6">
          <div className="flex items-center gap-2">
            <input
              type="checkbox"
              checked={showRegime}
              onChange={(e) => setShowRegime(e.target.checked)}
              className="w-4 h-4"
            />
            <label className="text-[#d1d4dc]">Regime</label>
          </div>

          <div className="flex items-center gap-2">
            <input
              type="checkbox"
              checked={showIndReg}
              onChange={(e) => setShowIndReg(e.target.checked)}
              className="w-4 h-4"
            />
            <label className="text-[#d1d4dc]">Ind Reg</label>
          </div>

          <div className="flex items-center gap-2">
            <input
              type="checkbox"
              checked={showTMode}
              onChange={(e) => setShowTMode(e.target.checked)}
              className="w-4 h-4"
            />
            <label className="text-[#d1d4dc]">T mode</label>
          </div>

          <div className="flex items-center gap-2">
            <input
              type="checkbox"
              checked={showTType}
              onChange={(e) => setShowTType(e.target.checked)}
              className="w-4 h-4"
            />
            <label className="text-[#d1d4dc]">T type</label>
          </div>
        </div>

        {/* SuperTrend */}
        <div className="flex items-center gap-3">
          <input
            type="checkbox"
            checked={showSuperTrend}
            onChange={(e) => setShowSuperTrend(e.target.checked)}
            className="w-4 h-4"
          />
          <label className="text-[#d1d4dc] min-w-[80px]">SuperTrend</label>
          <label className="text-[#d1d4dc] min-w-[30px]">Fac</label>
          <input
            type="text"
            value={superTrendFactor}
            onChange={(e) => setSuperTrendFactor(e.target.value)}
            className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
          />
          <label className="text-[#d1d4dc] min-w-[30px]">Per</label>
          <input
            type="text"
            value={superTrendPeriod}
            onChange={(e) => setSuperTrendPeriod(e.target.value)}
            className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
          />
        </div>

        {/* Indicators */}
        <div className="flex items-center gap-6">
          <div className="flex items-center gap-2">
            <input
              type="checkbox"
              checked={showEma20}
              onChange={(e) => setShowEma20(e.target.checked)}
              className="w-4 h-4"
            />
            <label className="text-[#d1d4dc]">EMA Length</label>
            <input
              type="number"
              min="1"
              value={emaPeriod}
              onChange={(e) => setEmaPeriod(e.target.value)}
              className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
            />
          </div>

          <div className="flex items-center gap-2">
            <input
              type="checkbox"
              checked={showVwap}
              onChange={(e) => setShowVwap(e.target.checked)}
              className="w-4 h-4"
            />
            <label className="text-[#d1d4dc]">VWAP</label>
          </div>

          <div className="flex items-center gap-2">
            <input
              type="checkbox"
              checked={showVwma}
              onChange={(e) => setShowVwma(e.target.checked)}
              className="w-4 h-4"
            />
            <label className="text-[#d1d4dc]">VWMA</label>
            <label className="text-[#d1d4dc]">Len</label>
            <input
              type="text"
              value={vwmaLength}
              onChange={(e) => setVwmaLength(e.target.value)}
              className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-16"
            />
          </div>
        </div>

        {/* Labels */}
        <div className="flex items-center gap-6">
          <div className="flex items-center gap-2">
            <input
              type="checkbox"
              checked={showMomLabels}
              onChange={(e) => setShowMomLabels(e.target.checked)}
              className="w-4 h-4"
            />
            <label className="text-[#d1d4dc]">Show Mom. Labels</label>
          </div>

          <div className="flex items-center gap-2">
            <input
              type="checkbox"
              checked={showDirLabels}
              onChange={(e) => setShowDirLabels(e.target.checked)}
              className="w-4 h-4"
            />
            <label className="text-[#d1d4dc]">Show Dir. Labels</label>
          </div>
        </div>
      </div>
    </div>
  );
}
