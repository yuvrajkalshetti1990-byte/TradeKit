'use client';

import React from 'react';

interface TradingTabContentProps {
  maxConsecutiveLosses: string;
  setMaxConsecutiveLosses: (v: string) => void;
}

// StrategySettingsModal "trading" tab. Hosts the STRATEGY kill switches
// (config.risk.*) — distinct from the LIVE risk store at /api/v1/live/risk-config,
// which owns dailyMtmLimit / maxLotsPerOrder and has its own panel.
export default function TradingTabContent({
  maxConsecutiveLosses,
  setMaxConsecutiveLosses,
}: TradingTabContentProps) {
  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between">
        <h3 className="text-white font-semibold">⚡ Trading</h3>
      </div>

      {/* STRATEGY KILL SWITCHES */}
      <div className="bg-[#2a2e39] border border-[#3a3e49] rounded-lg p-4 space-y-4">
        <p className="text-sm font-medium text-white">Strategy kill switch</p>

        <div className="flex items-center justify-between gap-4">
          <div className="min-w-0">
            <label htmlFor="maxConsecutiveLosses" className="text-sm text-[#d1d4dc]">
              Max consecutive losses
            </label>
            <p className="text-xs text-[#787b86] mt-0.5">
              Stops the engine after this many losing trades in a row. Counts today&apos;s
              closed trades in the currently selected execution mode only — PAPER losses
              never halt LIVE, and vice versa. Resets each trading day.
            </p>
          </div>
          <input
            id="maxConsecutiveLosses"
            type="number"
            min={1}
            max={100}
            value={maxConsecutiveLosses}
            onChange={(e) => setMaxConsecutiveLosses(e.target.value)}
            className="flex-shrink-0 w-24 bg-[#1e222d] border border-[#3a3e49] rounded px-2 py-1
                       text-white text-sm text-right focus:outline-none focus:border-[#787b86]"
          />
        </div>

      </div>

      <div className="bg-[#2a2e39] border border-[#3a3e49] rounded-lg p-4 text-sm text-[#d1d4dc]">
        <p className="mb-2 font-medium">Order placement is not available from Strategy Settings.</p>
        <p className="text-[#787b86]">
          This window only configures strategy parameters. Place PAPER trades from the
          dashboard Quick Trade (QTP) / Manual Trades panel, and manage strategy
          entries/exits from the engine. No live or simulated orders are sent from here.
        </p>
      </div>
    </div>
  );
}
