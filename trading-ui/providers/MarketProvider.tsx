'use client'

import React, { createContext, useContext, useState } from "react";
import { usePolling } from "@/hooks/usePolling";
import { useResource, useSubscribers, type Subscribe } from "./subscriptions";
import {
  getIndexQuotes,
  getMarketDataHealth,
  getTableSnapshot,
  type IndexQuotesResponse,
  type MarketDataHealthResponse,
  type TableSnapshotResponse,
} from "@/services/market";

/**
 * MarketProvider — sole polling owner of the Market domain (UI_ARCHITECTURE §3):
 * table-snapshot (3s), market-data/health (5s), index-quotes (5s). It also owns
 * `selectedIndex`: the selected index is a Market fact, not a page fact (Law 3).
 *
 * The strike table's single-source rule is preserved — this provider is now the
 * single consumer of /table-snapshot, and StrikePricesTable renders what it gets.
 */
interface MarketState {
  selectedIndex: string;
  setSelectedIndex: (i: string) => void;
  snapshot: TableSnapshotResponse | null;
  health: MarketDataHealthResponse["data"] | null;
  quotes: Record<string, unknown> | null;
}

interface MarketContextValue extends MarketState {
  subscribeSnapshot: Subscribe;
  subscribeHealth: Subscribe;
  subscribeQuotes: Subscribe;
}

const MarketContext = createContext<MarketContextValue | null>(null);

const SNAPSHOT_POLL_MS = 3000;
const HEALTH_POLL_MS = 5000;
const QUOTES_POLL_MS = 5000;

/**
 * The strike table is still pinned to NIFTY — the index selector switches status
 * and P&L but NOT the strike table (audit finding F4). That defect is preserved
 * here deliberately: Phase 3 moves polling, it does not change behavior. Phase 5
 * owns the fix (wire selectedIndex, or label the table honestly if the backend
 * only serves NIFTY). Do not "fix" it by swapping in selectedIndex here.
 */
const SNAPSHOT_INDEX = "NIFTY";

export function MarketProvider({ children }: { children: React.ReactNode }) {
  const [selectedIndex, setSelectedIndex] = useState("NIFTY");
  const [snapshot, setSnapshot] = useState<TableSnapshotResponse | null>(null);
  const [health, setHealth] = useState<MarketDataHealthResponse["data"] | null>(null);
  const [quotes, setQuotes] = useState<Record<string, unknown> | null>(null);

  const [snapSubs, subscribeSnapshot] = useSubscribers();
  const [healthSubs, subscribeHealth] = useSubscribers();
  const [quoteSubs, subscribeQuotes] = useSubscribers();

  usePolling(
    async (isCancelled) => {
      const json = await getTableSnapshot(SNAPSHOT_INDEX);
      // null = transient failure: keep the last known snapshot rather than
      // blanking the table (the stale-data banner is what surfaces age).
      if (!isCancelled() && json) setSnapshot(json);
    },
    SNAPSHOT_POLL_MS,
    { enabled: snapSubs > 0, deps: [snapSubs] },
  );

  usePolling(
    async (isCancelled) => {
      const json = await getMarketDataHealth(selectedIndex);
      if (!isCancelled() && json?.data) setHealth(json.data);
    },
    HEALTH_POLL_MS,
    { enabled: healthSubs > 0, deps: [healthSubs, selectedIndex] },
  );

  usePolling(
    async (isCancelled) => {
      // One call for every consumer: Navbar wants nifty, the command bar wants
      // banknifty + vix. Omitting `indexes` returns all of them.
      const json: IndexQuotesResponse | null = await getIndexQuotes();
      if (!isCancelled() && json?.data?.quotes) setQuotes(json.data.quotes);
    },
    QUOTES_POLL_MS,
    { enabled: quoteSubs > 0, deps: [quoteSubs] },
  );

  return (
    <MarketContext.Provider
      value={{
        selectedIndex,
        setSelectedIndex,
        snapshot,
        health,
        quotes,
        subscribeSnapshot,
        subscribeHealth,
        subscribeQuotes,
      }}
    >
      {children}
    </MarketContext.Provider>
  );
}

function useMarketContext(): MarketContextValue {
  const ctx = useContext(MarketContext);
  if (!ctx) throw new Error("Market hooks must be used inside MarketProvider");
  return ctx;
}

/** Index selection only — does NOT subscribe to any poll. */
export function useSelectedIndex(): { selectedIndex: string; setSelectedIndex: (i: string) => void } {
  const { selectedIndex, setSelectedIndex } = useMarketContext();
  return { selectedIndex, setSelectedIndex };
}

export function useTableSnapshot(): TableSnapshotResponse | null {
  const ctx = useMarketContext();
  useResource(ctx.subscribeSnapshot);
  return ctx.snapshot;
}

export function useMarketHealth(): MarketDataHealthResponse["data"] | null {
  const ctx = useMarketContext();
  useResource(ctx.subscribeHealth);
  return ctx.health;
}

export function useIndexQuotes(): Record<string, unknown> | null {
  const ctx = useMarketContext();
  useResource(ctx.subscribeQuotes);
  return ctx.quotes;
}
