import { useEffect } from "react";

/**
 * usePolling — shared replacement for the hand-rolled
 *   `useEffect(() => { fn(); const id = setInterval(fn, ms); return () => clearInterval(id); }, deps)`
 * pattern used across the dashboard.
 *
 * Semantics are intentionally identical to that pattern so migration is
 * behavior-preserving:
 *   - `cb` is invoked once immediately when the effect (re)subscribes, then
 *     every `delayMs` while `enabled`.
 *   - The interval is cleared on unmount and whenever `delayMs`, `enabled`, or
 *     any value in `opts.deps` changes (which also re-fires `cb` immediately,
 *     exactly like re-running the original effect).
 *   - `cb` is captured at subscribe time (NOT via a latest-ref). With `deps: []`
 *     this preserves the original stale-closure behavior; pass the same deps the
 *     original effect used to keep identical re-subscription timing.
 *   - `cb` receives `isCancelled()` — true after this subscription has been torn
 *     down — so async callbacks can guard `setState` after unmount. This replaces
 *     the ad-hoc `let cancelled = false` flags some pollers used.
 */
export interface UsePollingOptions {
  /** When false, no polling runs (and no immediate call). Default true. */
  enabled?: boolean;
  /** Re-subscribe (and immediately re-fire) when any of these change. Default []. */
  deps?: unknown[];
  /**
   * When false, skip the immediate call on (re)subscribe — the first fire
   * happens after `delayMs`. Matches the legacy interval-only pattern
   * `useEffect(() => { const id = setInterval(fn, ms); ... })` used by pollers
   * whose initial load is owned elsewhere. Default true.
   */
  immediate?: boolean;
}

export function usePolling(
  cb: (isCancelled: () => boolean) => void | Promise<void>,
  delayMs: number,
  opts: UsePollingOptions = {},
): void {
  const { enabled = true, deps = [], immediate = true } = opts;

  useEffect(() => {
    if (!enabled) return;
    let cancelled = false;
    const isCancelled = () => cancelled;
    if (immediate) void cb(isCancelled);
    const id = setInterval(() => {
      void cb(isCancelled);
    }, delayMs);
    return () => {
      cancelled = true;
      clearInterval(id);
    };
    // cb is intentionally captured at subscribe time; callers control
    // re-subscription via `deps` (matches the original effect semantics).
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [enabled, delayMs, ...deps]);
}
