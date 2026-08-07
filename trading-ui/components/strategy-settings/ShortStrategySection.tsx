'use client';

import React from 'react';
import PerStrikeOverrides from './PerStrikeOverrides';
import type { StrikeRow } from './StrikeSelectionSection';

// Phase F decomposition (StrategySettingsModal §4 SHORT STRATEGY). Pure
// presentational — all state and handleSave ownership stays in the parent.
export interface DaysMap {
  mon: boolean;
  tue: boolean;
  wed: boolean;
  thu: boolean;
  fri: boolean;
}

export interface ScopeMap {
  s1: boolean;
  s2: boolean;
  s3: boolean;
  s4: boolean;
  s5: boolean;
}

export interface ExitTimeValue {
  h: string;
  m: string;
}

interface Props {
  // Per-strike overrides live on the shared strikes state (owned by the modal).
  strikes: StrikeRow[];
  setStrikes: React.Dispatch<React.SetStateAction<StrikeRow[]>>;
  enableShort: boolean;
  setEnableShort: (v: boolean) => void;
  shortLots: string;
  setShortLots: (v: string) => void;
  shortDays: DaysMap;
  setShortDays: React.Dispatch<React.SetStateAction<DaysMap>>;
  maxShortTrades: string;
  setMaxShortTrades: (v: string) => void;
  shortStartTime: string;
  setShortStartTime: (v: string) => void;
  ignoreLogicShort: boolean;
  setIgnoreLogicShort: (v: boolean) => void;
  openingTradeModeShort: 'BOTH' | 'CE_ONLY' | 'PE_ONLY';
  setOpeningTradeModeShort: (v: 'BOTH' | 'CE_ONLY' | 'PE_ONLY') => void;
  restrictShortScope: boolean;
  setRestrictShortScope: (v: boolean) => void;
  shortScope: ScopeMap;
  setShortScope: React.Dispatch<React.SetStateAction<ScopeMap>>;
  shortTimeExit: boolean;
  setShortTimeExit: (v: boolean) => void;
  shortExitTime: ExitTimeValue;
  setShortExitTime: React.Dispatch<React.SetStateAction<ExitTimeValue>>;
  shortFixedSl: string;
  setShortFixedSl: (v: string) => void;
  shortFixedTgt: string;
  setShortFixedTgt: (v: string) => void;
  smartSlDisable: boolean;
  setSmartSlDisable: (v: boolean) => void;
  smartSlPoints: string;
  setSmartSlPoints: (v: string) => void;
  shortTrailingSl: boolean;
  setShortTrailingSl: (v: boolean) => void;
  shortTrailingAct: string;
  setShortTrailingAct: (v: string) => void;
  shortTrailingDist: string;
  setShortTrailingDist: (v: string) => void;
}

export default function ShortStrategySection({
  strikes, setStrikes,
  enableShort, setEnableShort,
  shortLots, setShortLots,
  shortDays, setShortDays,
  maxShortTrades, setMaxShortTrades,
  shortStartTime, setShortStartTime,
  ignoreLogicShort, setIgnoreLogicShort,
  openingTradeModeShort, setOpeningTradeModeShort,
  restrictShortScope, setRestrictShortScope,
  shortScope, setShortScope,
  shortTimeExit, setShortTimeExit,
  shortExitTime, setShortExitTime,
  shortFixedSl, setShortFixedSl,
  shortFixedTgt, setShortFixedTgt,
  smartSlDisable, setSmartSlDisable,
  smartSlPoints, setSmartSlPoints,
  shortTrailingSl, setShortTrailingSl,
  shortTrailingAct, setShortTrailingAct,
  shortTrailingDist, setShortTrailingDist,
}: Props) {
  return (
    <div>
      <div className="text-xs text-[#787b86] font-semibold uppercase mb-4">
        ========== 4. SHORT STRATEGY ==========
      </div>

      <div className="space-y-4">
        {/* Enable Short */}
        <div className="flex items-center gap-3">
          <input
            type="checkbox"
            checked={enableShort}
            onChange={(e) => setEnableShort(e.target.checked)}
            className="w-4 h-4"
          />
          <label className="text-[#d1d4dc] min-w-[100px]">Enable Short</label>
          <label className="text-[#d1d4dc] min-w-[40px]">Lots</label>
          <input
            type="text"
            value={shortLots}
            onChange={(e) => setShortLots(e.target.value)}
            className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
          />
        </div>

        {/* Short Days Selection */}
        <div className="flex items-center gap-3">
          <label className="text-[#d1d4dc] min-w-[100px]">Trade Days</label>
          {(['mon', 'tue', 'wed', 'thu', 'fri'] as const).map((day) => (
            <label key={day} className="flex items-center gap-1 cursor-pointer">
              <input
                type="checkbox"
                checked={shortDays[day]}
                onChange={(e) => setShortDays({ ...shortDays, [day]: e.target.checked })}
                className="w-4 h-4"
              />
              <span className="text-[#d1d4dc] text-sm capitalize">{day}</span>
            </label>
          ))}
        </div>

        {/* Max Trades */}
        <div className="flex items-center gap-3">
          <label className="text-[#d1d4dc] min-w-[140px]">Max Short Trades (0=Unl.)</label>
          <input
            type="text"
            value={maxShortTrades}
            onChange={(e) => setMaxShortTrades(e.target.value)}
            className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
          />
        </div>

        {/* Per-strike overrides of the two settings above (S1–S5). */}
        <PerStrikeOverrides
          side="short"
          strikes={strikes}
          setStrikes={setStrikes}
          legLots={shortLots}
          legMaxTrades={maxShortTrades}
        />

        {/* Start Time Box & Ignore Logic */}
        <div className="flex items-center gap-3">
          <label className="text-[#d1d4dc] min-w-[100px]">Short Start Time</label>
          <input
            type="text"
            value={shortStartTime}
            onChange={(e) => setShortStartTime(e.target.value)}
            className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-28"
            placeholder="HH:MM"
          />
          <input
            type="checkbox"
            checked={ignoreLogicShort}
            onChange={(e) => setIgnoreLogicShort(e.target.checked)}
            className="w-4 h-4 ml-4"
          />
          <label className="text-[#d1d4dc]">Ignore logic - Consider start time</label>
        </div>

        {/* Opening Trade Mode — visually subordinate to the Ignore Logic checkbox;
            applies ONLY to the one-shot opening trade that checkbox creates. */}
        <div
          className={`flex items-center gap-2 ml-[140px] ${ignoreLogicShort ? '' : 'opacity-45'}`}
          title={ignoreLogicShort ? 'Instrument of the opening trade only; later entries are always CE+PE' : "Enable 'Ignore logic - Consider start time' to use this"}
        >
          <span className="text-[#787b86] text-xs">Opening trade:</span>
          {(['BOTH', 'CE_ONLY', 'PE_ONLY'] as const).map((mode) => (
            <button
              key={mode}
              type="button"
              disabled={!ignoreLogicShort}
              onClick={() => setOpeningTradeModeShort(mode)}
              className={`px-2 py-0.5 text-xs rounded border ${
                openingTradeModeShort === mode
                  ? 'bg-[#2962ff] border-[#2962ff] text-white'
                  : 'bg-[#2a2e39] border-[#3a3e49] text-[#d1d4dc]'
              } ${ignoreLogicShort ? 'cursor-pointer' : 'cursor-not-allowed'}`}
            >
              {mode === 'BOTH' ? 'BOTH' : mode === 'CE_ONLY' ? 'CE' : 'PE'}
            </button>
          ))}
        </div>

        {/* Restrict Scope */}
        <div className="flex items-center gap-3">
          <input
            type="checkbox"
            checked={restrictShortScope}
            onChange={(e) => setRestrictShortScope(e.target.checked)}
            className="w-4 h-4"
          />
          <label className="text-[#d1d4dc] min-w-[100px]">Restrict Scope?</label>

          {(['s1', 's2', 's3', 's4', 's5'] as const).map((scope) => (
            <div key={scope} className="flex items-center gap-1">
              <input
                type="checkbox"
                checked={shortScope[scope]}
                onChange={(e) => setShortScope({ ...shortScope, [scope]: e.target.checked })}
                className="w-4 h-4"
              />
              <label className="text-[#d1d4dc] text-xs">{scope.toUpperCase()}</label>
            </div>
          ))}
        </div>

        {/* Time Exit */}
        <div className="flex items-center gap-3">
          <input
            type="checkbox"
            checked={shortTimeExit}
            onChange={(e) => setShortTimeExit(e.target.checked)}
            className="w-4 h-4"
          />
          <label className="text-[#d1d4dc] min-w-[80px]">Time Exit? H</label>
          <input
            type="text"
            value={shortExitTime.h}
            onChange={(e) => setShortExitTime({ ...shortExitTime, h: e.target.value })}
            className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-16"
          />
          <label className="text-[#d1d4dc]">M</label>
          <input
            type="text"
            value={shortExitTime.m}
            onChange={(e) => setShortExitTime({ ...shortExitTime, m: e.target.value })}
            className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-16"
          />
        </div>

        {/* Fixed SL/TGT */}
        <div className="flex items-center gap-3">
          <label className="text-[#d1d4dc] min-w-[60px]">Fixed SL</label>
          <input
            type="text"
            value={shortFixedSl}
            onChange={(e) => setShortFixedSl(e.target.value)}
            className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
          />
          <label className="text-[#d1d4dc] min-w-[70px] ml-4">Fixed TGT</label>
          <input
            type="text"
            value={shortFixedTgt}
            onChange={(e) => setShortFixedTgt(e.target.value)}
            className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
          />
        </div>

        {/* Smart SL */}
        <div className="flex items-center gap-3">
          <input
            type="checkbox"
            checked={smartSlDisable}
            onChange={(e) => setSmartSlDisable(e.target.checked)}
            className="w-4 h-4"
          />
          <label className="text-[#d1d4dc] min-w-[120px]">Smart SL Disable &gt;</label>
          <label className="text-[#d1d4dc] min-w-[30px]">Pts</label>
          <input
            type="text"
            value={smartSlPoints}
            onChange={(e) => setSmartSlPoints(e.target.value)}
            className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
          />
        </div>

        {/* Trailing SL */}
        <div className="flex items-center gap-3">
          <input
            type="checkbox"
            checked={shortTrailingSl}
            onChange={(e) => setShortTrailingSl(e.target.checked)}
            className="w-4 h-4"
          />
          <label className="text-[#d1d4dc] min-w-[100px]">Trailing SL | Act:</label>
          <input
            type="text"
            value={shortTrailingAct}
            onChange={(e) => setShortTrailingAct(e.target.value)}
            className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
          />
          <label className="text-[#d1d4dc] min-w-[50px]">| Dist:</label>
          <input
            type="text"
            value={shortTrailingDist}
            onChange={(e) => setShortTrailingDist(e.target.value)}
            className="bg-[#2a2e39] border border-[#3a3e49] rounded px-3 py-1 text-[#d1d4dc] w-24"
          />
        </div>
      </div>
    </div>
  );
}
