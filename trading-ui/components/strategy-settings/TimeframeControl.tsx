'use client'

import React from 'react';
import { useSelectedIndex } from '@/providers/MarketProvider';
import { useStrategyStatus } from '@/providers/StrategyProvider';
import { startEngine } from '@/services/strategy';

/**
 * Engine timeframe control.
 *
 * Relocated here from the dashboard header (page.tsx `navSummary`). This is NOT a
 * cosmetic dropdown: changing it calls startEngine with a new timeframe_minutes,
 * which RESTARTS the engine for the selected index, and it is refused while trades
 * are active. Sitting unlabelled in the top bar it read as a display toggle — a
 * mis-affordance for a destructive action. The header now shows a read-only chip
 * and this is the only place the value can be changed.
 *
 * The handler is a verbatim move: same activeTrades guard, same confirm(), same
 * startEngine payload, same alerts. Nothing about the restart path changed.
 *
 * Reads the providers directly rather than taking props, because the modal is
 * mounted by MainLayout (not by the dashboard page) and everything sits inside
 * AppProviders. The displayed value follows the backend config echo on the next
 * /strategy/status tick — never an optimistic local set.
 */
export default function TimeframeControl() {
  const { selectedIndex } = useSelectedIndex();
  const strategyStatus = useStrategyStatus() as {
    activeTrades?: number;
    config?: { timeframe_minutes?: number };
  } | null;

  const timeframe = strategyStatus?.config?.timeframe_minutes?.toString() ?? '3';
  const activeTrades = strategyStatus?.activeTrades ?? 0;

  const handleTimeframeChange = async (newTf: string) => {
    if (activeTrades > 0) {
      alert("❌ Cannot change timeframe while trades are active. Please square off first.");
      return;
    }

    const confirmRestart = confirm(`Changing timeframe to ${newTf}m will restart the engine for ${selectedIndex}. Continue?`);
    if (!confirmRestart) return;

    try {
      const res = await startEngine({
        index: selectedIndex,
        config: { timeframe_minutes: parseInt(newTf) }
      });
      const result = await res.json();
      if (result.status === 'success') {
        alert(`✅ Engine restarting with ${newTf}m timeframe...`);
      } else {
        alert(`Failed to change timeframe: ${result.message}`);
      }
    } catch (error) {
      alert(`Error changing timeframe: ${error}`);
    }
  };

  return (
    <div className="rounded-lg border border-amber-600/40 bg-amber-600/10 p-3">
      <div className="flex items-center justify-between gap-3 flex-wrap">
        <div className="min-w-0">
          <div className="text-xs font-bold uppercase tracking-widest text-amber-400">
            ⚠ Engine timeframe
          </div>
          <div className="text-[11px] text-amber-200/70 mt-0.5">
            Restarts the engine for {selectedIndex}. Blocked while trades are active.
          </div>
        </div>
        <select
          value={timeframe}
          onChange={(e) => handleTimeframeChange(e.target.value)}
          disabled={activeTrades > 0}
          title={activeTrades > 0
            ? 'Blocked — square off active trades before changing the timeframe'
            : 'Changing the timeframe RESTARTS the engine for the selected index'}
          className="bg-gray-800 border border-amber-600/40 rounded px-2 py-1 text-sm text-amber-200 focus:outline-none disabled:opacity-50 disabled:cursor-not-allowed"
        >
          <option value="1" className="bg-[#1e293b]">1m</option>
          <option value="3" className="bg-[#1e293b]">3m</option>
          <option value="5" className="bg-[#1e293b]">5m</option>
          <option value="15" className="bg-[#1e293b]">15m</option>
        </select>
      </div>
      {activeTrades > 0 && (
        <div className="text-[11px] text-amber-300 mt-2">
          {activeTrades} active trade{activeTrades === 1 ? '' : 's'} — square off first.
        </div>
      )}
    </div>
  );
}
