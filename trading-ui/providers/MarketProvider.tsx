'use client'

import React, { createContext, useContext, useState } from "react";
import { usePolling } from "@/hooks/usePolling";
import { useResource, useSubscribers, type Subscribe } from "./subscriptions";
import {
  getIndexQuotes,
  getMarketDataHealth,
  getTableSnapshot,
  type IndexQuoteSession,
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
  /** Error string when market-data/health returns non-OK / unreachable (else null). */
  healthError: string | null;
  quotes: Record<string, unknown> | null;
  /** NSE session block from the SAME /index-quotes response as `quotes` — no extra
   *  request. Previously discarded; retained so the header can label PRE_OPEN
   *  honestly instead of falling back to "(closed)" whenever a quote is not fresh. */
  session: IndexQuoteSession | null;
}

interface MarketContextValue extends MarketState {
  subscribeSnapshot: Subscribe;
  subscribeHealth: Subscribe;
  subscribeQuotes: Subscribe;
  /** Out-of-band quote refresh (the manual "Refresh Market Data" button) — not a
   *  poll; mirrors StrategyProvider.refreshMtm. Read-only, never touches engine state. */
  refreshQuotes: () => Promise<void>;
}

const MarketContext = createContext<MarketContextValue | null>(null);

const SNAPSHOT_POLL_MS = 3000;
const HEALTH_POLL_MS = 5000;
const QUOTES_POLL_MS = 5000;

export function MarketProvider({ children }: { children: React.ReactNode }) {
  const [selectedIndex, setSelectedIndex] = useState("NIFTY");
  const [snapshot, setSnapshot] = useState<TableSnapshotResponse | null>(null);
  const [health, setHealth] = useState<MarketDataHealthResponse["data"] | null>(null);
  const [healthError, setHealthError] = useState<string | null>(null);
  const [quotes, setQuotes] = useState<Record<string, unknown> | null>(null);
  const [session, setSession] = useState<IndexQuoteSession | null>(null);

  const [snapSubs, subscribeSnapshot] = useSubscribers();
  const [healthSubs, subscribeHealth] = useSubscribers();
  const [quoteSubs, subscribeQuotes] = useSubscribers();

  usePolling(
    async (isCancelled) => {
      // F4 fix (Phase 5): the snapshot follows the selected index. Selecting an
      // index with no running engine now honestly shows engine_down instead of
      // silently rendering NIFTY data under a SENSEX header.
      const json = await getTableSnapshot(selectedIndex);
      // null = transient failure: keep the last known snapshot rather than
      // blanking the table (the stale-data banner is what surfaces age).
      if (!isCancelled() && json) setSnapshot(json);
    },
    SNAPSHOT_POLL_MS,
    { enabled: snapSubs > 0, deps: [snapSubs, selectedIndex] },
  );

  usePolling(
    async (isCancelled) => {
      const json = await getMarketDataHealth(selectedIndex);
      if (isCancelled()) return;
      if (json?.data) { setHealth(json.data); setHealthError(null); }
      else { setHealthError(json?.detail ?? "fetch failed"); }
    },
    HEALTH_POLL_MS,
    { enabled: healthSubs > 0, deps: [healthSubs, selectedIndex] },
  );

  usePolling(
    async (isCancelled) => {
      // One call for every consumer: Navbar wants nifty, the command bar wants
      // banknifty + vix. Omitting `indexes` returns all of them.
      const json: IndexQuotesResponse | null = await getIndexQuotes();
      if (isCancelled()) return;
      if (json?.data?.quotes) setQuotes(json.data.quotes);
      // Session is set independently of quotes: a failed quote fetch must not
      // strand a stale session label, and a missing session must not blank the
      // quotes. Null session => consumers fall back to prior behavior.
      setSession(json?.data?.session ?? null);
    },
    QUOTES_POLL_MS,
    { enabled: quoteSubs > 0, deps: [quoteSubs] },
  );

  const refreshQuotes = async () => {
    const json: IndexQuotesResponse | null = await getIndexQuotes();
    if (json?.data?.quotes) setQuotes(json.data.quotes);
    setSession(json?.data?.session ?? null);
  };

  return (
    <MarketContext.Provider
      value={{
        selectedIndex,
        setSelectedIndex,
        snapshot,
        health,
        healthError,
        quotes,
        session,
        subscribeSnapshot,
        subscribeHealth,
        subscribeQuotes,
        refreshQuotes,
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

/** Error string for the health endpoint. Reads context WITHOUT adding a second
 *  subscription — callers already subscribe via useMarketHealth(). */
export function useMarketHealthError(): string | null {
  return useMarketContext().healthError;
}

export function useIndexQuotes(): Record<string, unknown> | null {
  const ctx = useMarketContext();
  useResource(ctx.subscribeQuotes);
  return ctx.quotes;
}

/** NSE session block from the index-quotes payload. Reads context WITHOUT adding a
 *  subscription — callers already subscribe via useIndexQuotes(). Returns null until
 *  the first successful poll, or when the backend omits the block. */
export function useMarketSession(): IndexQuoteSession | null {
  return useMarketContext().session;
}

/** Manual out-of-band quote refresh. Reads context WITHOUT adding a subscription —
 *  callers already subscribe via useIndexQuotes(). */
export function useRefreshQuotes(): () => Promise<void> {
  return useMarketContext().refreshQuotes;
}
