import { useEffect, useRef, useState } from "react";
import { resetMtm, saveMtmConfig } from "@/services/strategy";

/**
 * useMtmProtection — THE single implementation of the MTM-protection form logic
 * (Phase 5; audit finding F3: this exact state + dirty-ref + hydrate + save +
 * reset block existed three times, in page.tsx (ACCOUNT), AccountSummary
 * (STRATEGY) and OngoingTradesTable (MANUAL), and had already drifted).
 *
 * The JSX stays in each site — the three panels are visually different on
 * purpose (header pill vs section cards), and restyling visible UI needs
 * explicit owner approval (CLAUDE.md §10). Only the logic is unified.
 *
 * Behavior contract (identical to all three originals):
 * - Hydrates cfg from savedConfig on every poll, SKIPPED while dirtyRef is set
 *   (the user's unsaved edits are never overwritten by the 5s MTM poll).
 * - Save POSTs the scope config; on failure the error is surfaced and dirty
 *   STAYS true so the user can retry; on success dirty clears and the shared
 *   MTM summary is refreshed out-of-band.
 * - Reset clears halt/peak/stop server-side AND the saved config; locally it
 *   nulls the form values (keeping `enabled` as-is), clears dirty + error.
 */
export interface MtmScopeCfg {
  enabled: boolean;
  mtmTarget: number | null;
  trailTrigger: number | null;
  trailJump: number | null;
  mtmSl: number;
}

export interface MtmSavedCfgSlice {
  enabled?: boolean;
  mtmTarget?: number | null;
  trailTrigger?: number | null;
  trailJump?: number | null;
  mtmSl?: number | null;
}

export function useMtmProtection(opts: {
  scope: "account" | "strategy" | "manual";
  /** Read at call time so a stale closure can never save to the wrong index. */
  getIndex: () => string;
  /** savedConfig slice from the shared MTM summary (null/undefined = not loaded). */
  saved: MtmSavedCfgSlice | null | undefined;
  /** protection.enabled fallback when savedConfig has no `enabled`. */
  protectionEnabled: boolean | undefined;
  /** True while the parent has no MTM payload yet — hydration is skipped. */
  hasData: boolean;
  initial: MtmScopeCfg;
  refresh: () => void;
}) {
  const { scope, getIndex, saved, protectionEnabled, hasData, initial, refresh } = opts;

  const [cfg, setCfg] = useState<MtmScopeCfg>(initial);
  const [saving, setSaving] = useState(false);
  const [resetting, setResetting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const dirtyRef = useRef(false);

  // Hydrate from savedConfig on poll — skip if the user has unsaved changes.
  useEffect(() => {
    if (!hasData) return;
    if (dirtyRef.current) return;
    setCfg({
      enabled: saved?.enabled ?? protectionEnabled ?? false,
      mtmTarget: saved?.mtmTarget ?? null,
      trailTrigger: saved?.trailTrigger ?? null,
      trailJump: saved?.trailJump ?? null,
      mtmSl: saved?.mtmSl ?? 0,
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [hasData, saved, protectionEnabled]);

  const save = async () => {
    setSaving(true);
    setError(null);
    try {
      const res = await saveMtmConfig({
        index: getIndex(),
        scope,
        enabled: cfg.enabled,
        mtm_target: cfg.mtmTarget,
        trail_trigger: cfg.trailTrigger,
        trail_jump: cfg.trailJump,
        mtm_sl: cfg.mtmSl,
      });
      let data: Record<string, unknown> | null = null;
      try { data = await res.json(); } catch { /* non-JSON */ }
      if (!res.ok) {
        setError((data?.detail as string) || (data?.message as string) || `Save failed (${res.status})`);
        return; // dirty stays true — user must retry
      }
      dirtyRef.current = false;
      refresh();
    } catch {
      setError("Network error — backend unreachable"); // dirty stays true
    } finally {
      setSaving(false);
    }
  };

  const reset = async () => {
    setResetting(true);
    try {
      const res = await resetMtm(getIndex(), scope);
      if (res.ok) {
        dirtyRef.current = false;
        setError(null);
        setCfg((c) => ({ ...c, mtmTarget: null, trailTrigger: null, trailJump: null, mtmSl: 0 }));
        refresh();
      }
    } finally {
      setResetting(false);
    }
  };

  return { cfg, setCfg, dirtyRef, saving, resetting, error, save, reset };
}
