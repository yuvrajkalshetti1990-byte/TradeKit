'use client';

import React from 'react';

// Phase F decomposition (StrategySettingsModal "trading" tab). Static
// informational content — no state, no props. Extracted for tab-content
// symmetry with the other sections; verbatim from the original inline block.
export default function TradingTabContent() {
  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between">
        <h3 className="text-white font-semibold">⚡ Trading</h3>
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
