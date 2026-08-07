'use client';

import React from 'react';
import type { StrikeRow } from './StrikeSelectionSection';

/**
 * Per-strike overrides of the leg-wide Lots / Max Trades (5 rows, S1–S5).
 *
 * Rendered inside the Short and Long sections, but the values live on the shared
 * `strikes` state in StrategySettingsModal — that is what the save payload sends,
 * and it is what keeps a single strikes list as the owner of per-strike data.
 *
 * The one rule this UI must never blur: BLANK means "inherit the leg value" and is
 * NOT the same as 0. For Max Trades, 0 is a real setting meaning UNLIMITED. So the
 * placeholder shows the inherited leg value and a blank box stays blank — we never
 * pre-fill the leg value into the input, because that would silently convert an
 * inherit into a hard-coded override on the next save.
 */
interface Props {
  side: 'short' | 'long';
  strikes: StrikeRow[];
  setStrikes: React.Dispatch<React.SetStateAction<StrikeRow[]>>;
  legLots: string;        // leg-wide default, shown as placeholder
  legMaxTrades: string;   // leg-wide default, shown as placeholder
}

const PerStrikeOverrides: React.FC<Props> = ({
  side, strikes, setStrikes, legLots, legMaxTrades,
}) => {
  const lotsKey = side === 'short' ? 'shortLots' : 'longLots';
  const maxKey = side === 'short' ? 'shortMaxTrades' : 'longMaxTrades';

  const update = (idx: number, key: 'shortLots' | 'longLots' | 'shortMaxTrades' | 'longMaxTrades', value: string) => {
    setStrikes(prev => prev.map((s, i) => (i === idx ? { ...s, [key]: value } : s)));
  };

  const cell =
    'bg-[#2a2e39] border border-[#3a3e49] rounded px-2 py-1 text-[#d1d4dc] w-20 ' +
    'placeholder:text-[#5a5e69] placeholder:italic';

  return (
    <div className="flex flex-col gap-2 pl-2 border-l-2 border-[#3a3e49]">
      <div className="text-[#d1d4dc] text-sm">
        Per-Strike Overrides
        <span className="text-[#787b86] text-xs ml-2">
          blank = inherit the leg value above · 0 max trades = unlimited
        </span>
      </div>

      <div className="flex items-center gap-3 text-xs text-[#787b86]">
        <span className="min-w-[40px]">Strike</span>
        <span className="w-20">Lots</span>
        <span className="w-20">Max Trades</span>
      </div>

      {strikes.map((s, idx) => (
        <div key={s.id} className="flex items-center gap-3">
          <span className="text-[#d1d4dc] min-w-[40px] text-sm">
            S{s.id}{s.atm ? ' *' : ''}
          </span>
          <input
            type="text"
            inputMode="numeric"
            value={s[lotsKey] ?? ''}
            placeholder={legLots || '—'}
            onChange={(e) => update(idx, lotsKey, e.target.value)}
            className={cell}
            title={`Lots for S${s.id} ${side} entries. Blank inherits the leg value (${legLots || '—'}).`}
          />
          <input
            type="text"
            inputMode="numeric"
            value={s[maxKey] ?? ''}
            placeholder={legMaxTrades || '—'}
            onChange={(e) => update(idx, maxKey, e.target.value)}
            className={cell}
            title={`Max ${side} trades for S${s.id}. Blank inherits the leg value (${legMaxTrades || '—'}). 0 = unlimited.`}
          />
        </div>
      ))}
    </div>
  );
};

export default PerStrikeOverrides;
