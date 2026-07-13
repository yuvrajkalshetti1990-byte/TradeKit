import { useCallback, useEffect, useState } from "react";

/**
 * Subscriber counting for provider-owned resources.
 *
 * A provider must not poll a resource nobody is rendering. Before Phase 3 each
 * component owned its own poll, so a resource was fetched exactly when (and
 * where) it was mounted — /backtest never polled the strike table, and the
 * Validation endpoints were only hit while the Validation tab was open. Moving
 * the polls up into app-wide providers would silently start polling everything
 * on every route unless the provider knows whether anyone is listening.
 *
 * So: each resource is gated on its subscriber count. `useResource(subscribe)`
 * registers a consumer for as long as it is mounted; the provider polls only
 * while count > 0. That reproduces the old mount-scoped behavior exactly, while
 * collapsing N components consuming the same fact down to ONE poller.
 */
export type Subscribe = () => () => void;

export function useSubscribers(): [number, Subscribe] {
  const [count, setCount] = useState(0);
  const subscribe = useCallback<Subscribe>(() => {
    setCount((c) => c + 1);
    return () => setCount((c) => c - 1);
  }, []);
  return [count, subscribe];
}

/** Consumer side: register for this resource while mounted. */
export function useResource(subscribe: Subscribe): void {
  useEffect(() => subscribe(), [subscribe]);
}
