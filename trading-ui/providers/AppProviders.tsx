'use client'

import React from "react";
import { AuthProvider } from "./AuthProvider";
import { MarketProvider } from "./MarketProvider";
import { StrategyProvider } from "./StrategyProvider";
import { ValidationProvider } from "./ValidationProvider";

/**
 * Composes the four domain providers (UI_ARCHITECTURE §3) at the root.
 *
 * Nesting order matters: Strategy and Validation read `selectedIndex` from
 * Market (read-only, dependency rule 5), so Market must wrap them.
 *
 * Mounting at the root is safe because every resource is subscriber-gated —
 * a provider polls only while a mounted component consumes that fact. Routes
 * that render none of the dashboard (e.g. /backtest) poll nothing.
 */
export function AppProviders({ children }: { children: React.ReactNode }) {
  return (
    <AuthProvider>
      <MarketProvider>
        <StrategyProvider>
          <ValidationProvider>{children}</ValidationProvider>
        </StrategyProvider>
      </MarketProvider>
    </AuthProvider>
  );
}
