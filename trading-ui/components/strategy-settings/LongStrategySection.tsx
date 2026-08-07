'use client';

import React from 'react';
import PerStrikeOverrides from './PerStrikeOverrides';
import type { StrikeRow } from './StrikeSelectionSection';
import type { DaysMap, ExitTimeValue, ScopeMap } from './ShortStrategySection';

// Phase F decomposition (StrategySettingsModal §5 LONG STRATEGY). Pure
// presentational — all state and handleSave ownership stays in the parent.
interface Props {
  // Per-strike overrides live on the shared strikes state (owned by the modal).
  strikes: StrikeRow[];
  setStrikes: React.Dispatch<React.SetStateAction<StrikeRow[]>>;
  enableLong: boolean;
  setEnableLong: (v: boolean) => void;
  longLots: string;
  setLongLots: (v: string) => void;
  longDays: DaysMap;
  setLongDays: React.Dispatch<React.SetStateAction<DaysMap>>;
  maxLongTrades: string;
  setMaxLongTrades: (v: string) => void;
  longStartTime: string;
  setLongStartTime: (v: string) => void;
  ignoreLogicLong: boolean;
  setIgnoreLogicLong: (v: boolean) => void;
  longAdx: string;
  setLongAdx: (v: string) => void;
  longTimeExit: boolean;
  setLongTimeExit: (v: boolean) => void;
  longExitTime: ExitTimeValue;
  setLongExitTime: React.Dispatch<React.SetStateAction<ExitTimeValue>>;
  openingTradeModeLong: 'BOTH' | 'CE_ONLY' | 'PE_ONLY';
  setOpeningTradeModeLong: (v: 'BOTH' | 'CE_ONLY' | 'PE_ONLY') => void;
  restrictLongScope: boolean;
  setRestrictLongScope: (v: boolean) => void;
  longScope: ScopeMap;
  setLongScope: React.Dispatch<React.SetStateAction<ScopeMap>>;
  longFixedSl: string;
  setLongFixedSl: (v: string) => void;
  longFixedTgt: string;
  setLongFixedTgt: (v: string) => void;
  longTrailingSl: boolean;
  setLongTrailingSl: (v: boolean) => void;
  longTrailingAct: string;
  setLongTrailingAct: (v: string) => void;
  longTrailingDist: string;
  setLongTrailingDist: (v: string) => void;
}

export default function LongStrategySection({
  strikes, setStrikes,
  enableLong, setEnableLong,
  longLots, setLongLots,
  longDays, setLongDays,
  maxLongTrades, setMaxLongTrades,
  longStartTime, setLongStartTime,
  ignoreLogicLong, setIgnoreLogicLong,
  openingTradeModeLong, setOpeningTradeModeLong,
  longAdx, setLongAdx,
  longTimeExit, setLongTimeExit,
  longExitTime, setLongExitTime,
  restrictLongScope, setRestrictLongScope,
  longScope, setLongScope,
  longFixedSl, setLongFixedSl,
  longFixedTgt, setLongFixedTgt,
  longTrailingSl, setLongTrailingSl,
  longTrailingAct, setLongTrailingAct,
  longTrailingDist, setLongTrailingDist,
}: Props) {
  return (
    <div>
      <div className="text-xs text-[#787b86] font-semibold uppercase mb-4">
        ========== 5. LONG STRATEGY ==========
      </div>

      <div className="space-y-4">
        {/* Enable Long */}
        <div className="flex items-center gap-3">
          <input
            type="checkbox"
            checked={enableLong}
            onChange={(e) => setEnableLong(e.target.checked)}
            className="w-4 h-4"
          />
          <label className="text-[#d1d4dc] min-w-[100px]">Enable Long</label>
          <label className="text-[#d1d4dc] min-w-[40px]">Lots</label>
          <input
            type="text"
            value={longLots}
            onChange={(e) => setLongLots(e.target.value)}
            className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
          />
        </div>

        {/* Long Days Selection */}
        <div className="flex items-center gap-3">
          <label className="text-[#d1d4dc] min-w-[100px]">Trade Days</label>
          {(['mon', 'tue', 'wed', 'thu', 'fri'] as const).map((day) => (
            <label key={day} className="flex items-center gap-1 cursor-pointer">
              <input
                type="checkbox"
                checked={longDays[day]}
                onChange={(e) => setLongDays({ ...longDays, [day]: e.target.checked })}
                className="w-4 h-4"
              />
              <span className="text-[#d1d4dc] text-sm capitalize">{day}</span>
            </label>
          ))}
        </div>

        {/* Max Trades */}
        <div className="flex items-center gap-3">
          <label className="text-[#d1d4dc] min-w-[140px]">Max Long Trades (0=Unl.)</label>
          <input
            type="text"
            value={maxLongTrades}
            onChange={(e) => setMaxLongTrades(e.target.value)}
            className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
          />
        </div>

        {/* Per-strike overrides of the two settings above (S1–S5). */}
        <PerStrikeOverrides
          side="long"
          strikes={strikes}
          setStrikes={setStrikes}
          legLots={longLots}
          legMaxTrades={maxLongTrades}
        />

        {/* Long Start Time & Ignore Logic */}
        <div className="flex items-center gap-3">
          <label className="text-[#d1d4dc] min-w-[100px]">Long Start Time</label>
          <input
            type="text"
            value={longStartTime}
            onChange={(e) => setLongStartTime(e.target.value)}
            className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-28"
            placeholder="HH:MM"
          />
          <input
            type="checkbox"
            checked={ignoreLogicLong}
            onChange={(e) => setIgnoreLogicLong(e.target.checked)}
            className="w-4 h-4 ml-4"
          />
          <label className="text-[#d1d4dc]">Ignore logic - Consider start time</label>
        </div>

        {/* Opening Trade Mode — visually subordinate to the Ignore Logic checkbox;
            applies ONLY to the one-shot opening trade that checkbox creates. */}
        <div
          className={`flex items-center gap-2 ml-[140px] ${ignoreLogicLong ? '' : 'opacity-45'}`}
          title={ignoreLogicLong ? 'Instrument of the opening trade only; later entries are always CE+PE' : "Enable 'Ignore logic - Consider start time' to use this"}
        >
          <span className="text-[#787b86] text-xs">Opening trade:</span>
          {(['BOTH', 'CE_ONLY', 'PE_ONLY'] as const).map((mode) => (
            <button
              key={mode}
              type="button"
              disabled={!ignoreLogicLong}
              onClick={() => setOpeningTradeModeLong(mode)}
              className={`px-2 py-0.5 text-xs rounded border ${
                openingTradeModeLong === mode
                  ? 'bg-[#2962ff] border-[#2962ff] text-white'
                  : 'bg-[#2a2e39] border-[#3a3e49] text-[#d1d4dc]'
              } ${ignoreLogicLong ? 'cursor-pointer' : 'cursor-not-allowed'}`}
            >
              {mode === 'BOTH' ? 'BOTH' : mode === 'CE_ONLY' ? 'CE' : 'PE'}
            </button>
          ))}
        </div>

        {/* ADX */}
        <div className="flex items-center gap-3">
          <label className="text-[#d1d4dc] min-w-[100px]">ADX</label>
          <input
            type="text"
            value={longAdx}
            onChange={(e) => setLongAdx(e.target.value)}
            className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
          />
        </div>

        {/* Time Exit */}
        <div className="flex items-center gap-3">
          <input
            type="checkbox"
            checked={longTimeExit}
            onChange={(e) => setLongTimeExit(e.target.checked)}
            className="w-4 h-4"
          />
          <label className="text-[#d1d4dc] min-w-[80px]">Time Exit? H</label>
          <input
            type="text"
            value={longExitTime.h}
            onChange={(e) => setLongExitTime({ ...longExitTime, h: e.target.value })}
            className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-16"
          />
          <label className="text-[#d1d4dc]">M</label>
          <input
            type="text"
            value={longExitTime.m}
            onChange={(e) => setLongExitTime({ ...longExitTime, m: e.target.value })}
            className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-16"
          />
        </div>

        {/* Restrict Scope */}
        <div className="flex items-center gap-3">
          <input
            type="checkbox"
            checked={restrictLongScope}
            onChange={(e) => setRestrictLongScope(e.target.checked)}
            className="w-4 h-4"
          />
          <label className="text-[#d1d4dc] min-w-[100px]">Restrict Scope?</label>

          {(['s1', 's2', 's3', 's4', 's5'] as const).map((scope) => (
            <div key={scope} className="flex items-center gap-1">
              <input
                type="checkbox"
                checked={longScope[scope]}
                onChange={(e) => setLongScope({ ...longScope, [scope]: e.target.checked })}
                className="w-4 h-4"
              />
              <label className="text-[#d1d4dc] text-xs">{scope.toUpperCase()}</label>
            </div>
          ))}
        </div>

        {/* Fixed SL/TGT */}
        <div className="flex items-center gap-3">
          <label className="text-[#d1d4dc] min-w-[60px]">Fixed SL</label>
          <input
            type="text"
            value={longFixedSl}
            onChange={(e) => setLongFixedSl(e.target.value)}
            className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
          />
          <label className="text-[#d1d4dc] min-w-[70px] ml-4">Fixed TGT</label>
          <input
            type="text"
            value={longFixedTgt}
            onChange={(e) => setLongFixedTgt(e.target.value)}
            className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
          />
        </div>

        {/* Trailing SL */}
        <div className="flex items-center gap-3">
          <input
            type="checkbox"
            checked={longTrailingSl}
            onChange={(e) => setLongTrailingSl(e.target.checked)}
            className="w-4 h-4"
          />
          <label className="text-[#d1d4dc] min-w-[100px]">Trailing SL | Act:</label>
          <input
            type="text"
            value={longTrailingAct}
            onChange={(e) => setLongTrailingAct(e.target.value)}
            className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
          />
          <label className="text-[#d1d4dc] min-w-[50px]">| Dist:</label>
          <input
            type="text"
            value={longTrailingDist}
            onChange={(e) => setLongTrailingDist(e.target.value)}
            className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
          />
        </div>
      </div>
    </div>
  );
}
