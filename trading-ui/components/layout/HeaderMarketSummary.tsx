'use client'

import React from 'react';
import { useIndexQuotes } from '@/providers/MarketProvider';
import { useStrategyStatus } from '@/providers/StrategyProvider';

/**
 * HeaderMarketSummary — BankNifty / VIX / engine status / timeframe, appended
 * after NIFTY in the Navbar's centre pill.
 *
 * Extracted from app/page.tsx so it renders on EVERY page. Previously only the
 * dashboard passed `headerSummary`, so navigating to /trades or /backtest dropped
 * the market context and the engine badge — you could be on the trades page with
 * no indication the engine had stopped.
 *
 * Reads the domain providers directly. These are ref-counted singletons, so
 * mounting this on more pages adds SUBSCRIBERS, not polls — the request cadence
 * for /market/index-quotes and /strategy/status is unchanged.
 */
export default function HeaderMarketSummary() {
  const quotes = useIndexQuotes() as Record<string, { ltp?: number | null } | undefined> | null;
  const bankNiftyPrice = quotes?.bankNifty?.ltp ?? null;
  const vixPrice = quotes?.vix?.ltp ?? null;

  const strategyStatus = useStrategyStatus() as {
    engineRunning?: boolean; isWarmingUp?: boolean; marketOpen?: boolean;
    invariant_breach?: boolean; executionMode?: string;
    config?: { timeframe_minutes?: number };
  } | null;

  const timeframe = strategyStatus?.config?.timeframe_minutes?.toString() ?? '3';

  return (
    <>
      <div>
        <span style={{ color: 'var(--text-mid)' }}>BANK NIFTY: </span>
        <span style={{ color: bankNiftyPrice ? 'var(--accent)' : 'var(--text-lo)', fontFamily: 'JetBrains Mono, monospace', fontWeight: bankNiftyPrice ? 600 : 400 }}>
          {bankNiftyPrice?.toLocaleString('en-IN') || '--'}
        </span>
      </div>
      <span style={{ color: 'var(--line)' }}>|</span>
      <div>
        <span style={{ color: 'var(--text-mid)' }}>VIX: </span>
        <span style={{ color: vixPrice ? 'var(--amber)' : 'var(--text-lo)', fontFamily: 'JetBrains Mono, monospace', fontWeight: vixPrice ? 600 : 400 }}>
          {vixPrice?.toFixed(2) || '--'}
        </span>
      </div>
      <span style={{ color: 'var(--line)' }}>|</span>
      {/* Engine Status Badge — safety-critical, colour-coded.

          Colour hierarchy (round 2). Red is NOT one bucket:
            ● ON       green,  solid           — running, healthy
            ● LIVE     red,    solid           — LIVE routing authority (loudest fact)
            ■ OFF      red,    MUTED, no pulse — deliberately stopped, expected
            ● HALTED   red,    saturated+PULSE — invariant breach, something is wrong
          OFF and HALTED are both red as requested, but differ in glyph (■ vs ●),
          saturation and motion. That keeps the CLAUDE.md rule intact — an
          intentional stop must never read as a breach — and the square/round
          distinction survives red-green colour blindness, which colour alone
          would not. */}
      {strategyStatus === null ? (
        <span className="flex items-center gap-1 bg-gray-600/20 text-gray-400 px-2 py-0.5 rounded border border-gray-600/30 font-bold" title="Loading engine status">
          ◌ LOADING
        </span>
      ) : strategyStatus.engineRunning ? (
        strategyStatus.isWarmingUp ? (
          <span className="flex items-center gap-1 bg-orange-600/20 text-orange-400 px-2 py-0.5 rounded border border-orange-600/30 font-bold animate-pulse" title="Engine is gathering data bars">
            ⏳ WARMING UP
          </span>
        ) : strategyStatus.marketOpen ? (
          strategyStatus.executionMode === 'LIVE' ? (
            <span className="flex items-center gap-1 bg-red-600/25 text-red-400 px-2 py-0.5 rounded border border-red-600/40 font-bold" title="LIVE selected — routing authority. Signals place real broker orders when readiness is met, otherwise are rejected (never paper-traded).">
              ● LIVE
            </span>
          ) : (
            <span className="flex items-center gap-1 bg-green-600/20 text-green-400 px-2 py-0.5 rounded border border-green-600/30 font-bold" title="Engine ON — PAPER simulation with live market data. No real broker orders are placed.">
              ● ON · PAPER
            </span>
          )
        ) : (
          <span className="flex items-center gap-1 bg-green-600/15 text-green-500/80 px-2 py-0.5 rounded border border-green-600/25 font-bold" title="Engine ON, but the market is currently closed">
            ● ON · MARKET CLOSED
          </span>
        )
      ) : strategyStatus.invariant_breach ? (
        <span className="flex items-center gap-1 bg-red-600/25 text-red-400 px-2 py-0.5 rounded border border-red-500/50 font-bold animate-pulse" title="Engine HALTED — invariant breach. This is NOT a user-initiated stop.">
          ● HALTED
        </span>
      ) : (
        <span className="flex items-center gap-1 bg-red-900/20 text-red-400/70 px-2 py-0.5 rounded border border-red-800/30 font-bold" title="Engine is stopped (user-initiated). Start it from the ON/OFF toggle in the dashboard rail.">
          ■ OFF
        </span>
      )}
      <span style={{ color: 'var(--line)' }}>|</span>
      {/* Timeframe — READ-ONLY chip. The selector moved to Strategy Settings →
          Inputs because changing it restarts the engine; a bare dropdown in the
          header was a mis-affordance for a destructive action. */}
      <span
        className="flex items-center gap-1 text-gray-400 px-2 py-0.5 rounded border border-gray-700 font-bold"
        title="Engine timeframe. Change it in Strategy Settings → Inputs — it restarts the engine."
      >
        TF {timeframe}m
      </span>
    </>
  );
}
