import { useEffect, useState } from "react";

/**
 * useIsMobile — single source of truth for the mobile/desktop breakpoint.
 *
 * Exists to enforce "mount one tree, never both" (UI_ARCHITECTURE §6). The
 * dashboard previously rendered the mobile tree (`lg:hidden`) AND the desktop
 * tree (`hidden lg:block`) simultaneously and hid one with CSS — React mounted
 * both, so every polling component ran twice on every screen size.
 *
 * Returns `null` until mounted. Callers MUST render neither tree while it is
 * null: the server has no viewport, so committing to a tree before mount would
 * either desync hydration or mount the wrong (and polling) tree for a frame.
 *
 * Breakpoint is Tailwind's `lg` (1024px) — the same boundary the old
 * `lg:hidden` / `hidden lg:block` classes used, so layout behavior is unchanged.
 */
const LG_BREAKPOINT_PX = 1024;

export function useIsMobile(): boolean | null {
  const [isMobile, setIsMobile] = useState<boolean | null>(null);

  useEffect(() => {
    const mql = window.matchMedia(`(max-width: ${LG_BREAKPOINT_PX - 1}px)`);
    const sync = () => setIsMobile(mql.matches);
    sync();
    mql.addEventListener("change", sync);
    return () => mql.removeEventListener("change", sync);
  }, []);

  return isMobile;
}
