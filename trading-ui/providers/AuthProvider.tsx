'use client'

import React, { createContext, useCallback, useContext, useState } from "react";
import { usePolling } from "@/hooks/usePolling";
import { useResource, useSubscribers, type Subscribe } from "./subscriptions";
import { getAuthStatus } from "@/services/broker";

/**
 * AuthProvider — sole polling owner of /auth/status (UI_ARCHITECTURE §3).
 *
 * Before Phase 3 this endpoint was polled by three components independently
 * (page.tsx, Navbar, BrokerAuthCapabilities). It is one fact; it gets one poller.
 * `connected` / `broker` come only from here — never from a broker-specific endpoint.
 */
interface AuthState {
  connected: boolean;
  broker: string | null;
  /** Per-broker connectivity, from the SAME /auth/status response as `connected`
   *  — no extra request. Retained so the header can colour a Fyers and a Zerodha
   *  chip independently; `connected` alone cannot say which broker is dead.
   *  Asymmetric semantics — see AuthStatusResponse in services/broker.ts. */
  fyersConnected: boolean;
  zerodhaConnected: boolean;
  /** Zerodha login session exists but may lack trading authorization (LIVE-17). */
  zerodhaLoginSessionValid: boolean;
  /** Raw brokerCapabilities blob — shape is owned by the consumer that renders it. */
  capabilities: unknown;
  /** False until the first response lands (success or failure). */
  loaded: boolean;
}

interface AuthContextValue extends AuthState {
  subscribeAuth: Subscribe;
  /** Force an immediate /auth/status refetch (e.g. right after a login/token action)
   * so connection status reflects in ~1s instead of on the next poll tick. */
  refreshAuth: () => void;
}

const AuthContext = createContext<AuthContextValue | null>(null);

// 2s (was 5s) so a fresh login reflects quickly; the refreshAuth() nonce below makes a
// completed login reflect near-immediately without depending on this cadence.
const AUTH_POLL_MS = 2000;

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [state, setState] = useState<AuthState>({
    connected: false,
    broker: null,
    fyersConnected: false,
    zerodhaConnected: false,
    zerodhaLoginSessionValid: false,
    capabilities: null,
    loaded: false,
  });
  const [subs, subscribeAuth] = useSubscribers();
  // Bumping this re-subscribes usePolling → an IMMEDIATE refetch + a fresh interval.
  // usePolling's cleanup clears the previous interval on re-subscribe, so this never
  // leaves a duplicate timer or overlapping request.
  const [refreshNonce, setRefreshNonce] = useState(0);
  const refreshAuth = useCallback(() => setRefreshNonce((n) => n + 1), []);

  usePolling(
    async (isCancelled) => {
      const json = await getAuthStatus();
      if (isCancelled()) return;
      if (!json) {
        // Unreachable backend = not connected. This mirrors the pre-Phase-3
        // behavior of every /auth/status poller (all set connected=false on error).
        setState((s) => ({ ...s, connected: false, loaded: true }));
        return;
      }
      setState({
        connected: json.connected ?? false,
        broker: json.broker ?? null,
        fyersConnected: json.fyersConnected ?? false,
        zerodhaConnected: json.zerodhaConnected ?? false,
        zerodhaLoginSessionValid: json.zerodhaLoginSessionValid ?? false,
        capabilities: json.brokerCapabilities ?? null,
        loaded: true,
      });
    },
    AUTH_POLL_MS,
    { enabled: subs > 0, deps: [subs, refreshNonce] },
  );

  return (
    <AuthContext.Provider value={{ ...state, subscribeAuth, refreshAuth }}>
      {children}
    </AuthContext.Provider>
  );
}

function useAuthContext(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth must be used inside AuthProvider");
  return ctx;
}

/** Consume auth state. Subscribing here is what makes the provider poll. */
export function useAuth(): AuthState {
  const ctx = useAuthContext();
  useResource(ctx.subscribeAuth);
  return ctx;
}

/** Get the imperative auth refresh WITHOUT subscribing to the poll. Call after a
 * login / token-save success so /auth/status updates immediately. */
export function useAuthRefresh(): () => void {
  return useAuthContext().refreshAuth;
}
