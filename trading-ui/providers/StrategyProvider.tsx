'use client'

import React, { createContext, useContext, useState } from "react";
import { usePolling } from "@/hooks/usePolling";
import { useResource, useSubscribers, type Subscribe } from "./subscriptions";
import { useSelectedIndex } from "./MarketProvider";
import { getExecutionMode } from "@/services/broker";
import {
  getManualTrades,
  getMtmSummary,
  getStrategyStatus,
  getStrategyTrades,
} from "@/services/strategy";

/**
 * StrategyProvider — sole polling owner of the Strategy domain (UI_ARCHITECTURE §3):
 * strategy/status (2s), live/execution-mode (4s), mtm/summary (5s),
 * strategy/trades (5s), manual-trades (2s).
 *
 * Before Phase 3, /strategy/status had 2 owners (page.tsx + StartupOrchestrator)
 * and /live/execution-mode had 4 fetch sites (Navbar, StartupOrchestrator ×2,
 * SystemHealthPanel). One fact, one poller.
 *
 * It reads `selectedIndex` from MarketProvider read-only (dependency rule 5) —
 * it never re-fetches another domain's fact.
 */
interface StrategyState {
  /** Raw /strategy/status `data` — consumers own their own narrowing. */
  status: Record<string, unknown> | null;
  /** Raw /live/execution-mode `data`. */
  executionMode: Record<string, unknown> | null;
  /** Raw /mtm/summary `data`. */
  mtm: Record<string, unknown> | null;
  /** Raw /strategy/trades `data.trades`. */
  trades: unknown[] | null;
  /** Raw /manual-trades `data`. */
  manualTrades: { trades: unknown[]; closed: unknown[] } | null;
}

interface StrategyContextValue extends StrategyState {
  subscribeStatus: Subscribe;
  subscribeExecMode: Subscribe;
  subscribeMtm: Subscribe;
  subscribeTrades: Subscribe;
  subscribeManualTrades: Subscribe;
  /** Force an out-of-band MTM refresh after a save/reset (was `refreshMtmSummary`). */
  refreshMtm: () => Promise<void>;
}

const StrategyContext = createContext<StrategyContextValue | null>(null);

const STATUS_POLL_MS = 2000;
const EXEC_MODE_POLL_MS = 4000;
const MTM_POLL_MS = 5000;
const TRADES_POLL_MS = 5000;
const MANUAL_TRADES_POLL_MS = 2000;

export function StrategyProvider({ children }: { children: React.ReactNode }) {
  const { selectedIndex } = useSelectedIndex();

  const [status, setStatus] = useState<Record<string, unknown> | null>(null);
  const [executionMode, setExecutionMode] = useState<Record<string, unknown> | null>(null);
  const [mtm, setMtm] = useState<Record<string, unknown> | null>(null);
  const [trades, setTrades] = useState<unknown[] | null>(null);
  const [manualTrades, setManualTrades] =
    useState<{ trades: unknown[]; closed: unknown[] } | null>(null);

  const [statusSubs, subscribeStatus] = useSubscribers();
  const [execSubs, subscribeExecMode] = useSubscribers();
  const [mtmSubs, subscribeMtm] = useSubscribers();
  const [tradeSubs, subscribeTrades] = useSubscribers();
  const [manualSubs, subscribeManualTrades] = useSubscribers();

  usePolling(
    async (isCancelled) => {
      const json = await getStrategyStatus(selectedIndex);
      if (isCancelled()) return;
      if (json?.status === "success" && json.data) setStatus(json.data);
    },
    STATUS_POLL_MS,
    { enabled: statusSubs > 0, deps: [statusSubs, selectedIndex] },
  );

  usePolling(
    async (isCancelled) => {
      const json = await getExecutionMode();
      if (isCancelled()) return;
      if (json?.status === "success" && json.data) setExecutionMode(json.data);
    },
    EXEC_MODE_POLL_MS,
    { enabled: execSubs > 0, deps: [execSubs] },
  );

  const refreshMtm = async () => {
    const json = await getMtmSummary(selectedIndex);
    if (json?.status === "success" && json.data) setMtm(json.data);
  };

  usePolling(
    async (isCancelled) => {
      const json = await getMtmSummary(selectedIndex);
      if (isCancelled()) return;
      if (json?.status === "success" && json.data) setMtm(json.data);
    },
    MTM_POLL_MS,
    { enabled: mtmSubs > 0, deps: [mtmSubs, selectedIndex] },
  );

  usePolling(
    async (isCancelled) => {
      const json = await getStrategyTrades(selectedIndex);
      if (isCancelled()) return;
      if (json?.status === "success") setTrades(json.data?.trades ?? []);
    },
    TRADES_POLL_MS,
    { enabled: tradeSubs > 0, deps: [tradeSubs, selectedIndex] },
  );

  usePolling(
    async (isCancelled) => {
      const json = await getManualTrades(selectedIndex);
      if (isCancelled()) return;
      if (json?.status === "success") {
        setManualTrades({
          trades: json.data?.trades ?? [],
          closed: json.data?.closed_trades ?? [],
        });
      }
    },
    MANUAL_TRADES_POLL_MS,
    { enabled: manualSubs > 0, deps: [manualSubs, selectedIndex] },
  );

  return (
    <StrategyContext.Provider
      value={{
        status,
        executionMode,
        mtm,
        trades,
        manualTrades,
        subscribeStatus,
        subscribeExecMode,
        subscribeMtm,
        subscribeTrades,
        subscribeManualTrades,
        refreshMtm,
      }}
    >
      {children}
    </StrategyContext.Provider>
  );
}

function useStrategyContext(): StrategyContextValue {
  const ctx = useContext(StrategyContext);
  if (!ctx) throw new Error("Strategy hooks must be used inside StrategyProvider");
  return ctx;
}

export function useStrategyStatus(): Record<string, unknown> | null {
  const ctx = useStrategyContext();
  useResource(ctx.subscribeStatus);
  return ctx.status;
}

export function useExecutionMode(): Record<string, unknown> | null {
  const ctx = useStrategyContext();
  useResource(ctx.subscribeExecMode);
  return ctx.executionMode;
}

export function useMtmSummary(): {
  mtm: Record<string, unknown> | null;
  refreshMtm: () => Promise<void>;
} {
  const ctx = useStrategyContext();
  useResource(ctx.subscribeMtm);
  return { mtm: ctx.mtm, refreshMtm: ctx.refreshMtm };
}

export function useStrategyTrades(): unknown[] | null {
  const ctx = useStrategyContext();
  useResource(ctx.subscribeTrades);
  return ctx.trades;
}

export function useManualTrades(): { trades: unknown[]; closed: unknown[] } | null {
  const ctx = useStrategyContext();
  useResource(ctx.subscribeManualTrades);
  return ctx.manualTrades;
}
