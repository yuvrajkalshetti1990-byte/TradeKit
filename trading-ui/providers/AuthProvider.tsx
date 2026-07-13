'use client'

import React, { createContext, useContext, useState } from "react";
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
  /** Raw brokerCapabilities blob — shape is owned by the consumer that renders it. */
  capabilities: unknown;
  /** False until the first response lands (success or failure). */
  loaded: boolean;
}

interface AuthContextValue extends AuthState {
  subscribeAuth: Subscribe;
}

const AuthContext = createContext<AuthContextValue | null>(null);

const AUTH_POLL_MS = 5000;

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const [state, setState] = useState<AuthState>({
    connected: false,
    broker: null,
    capabilities: null,
    loaded: false,
  });
  const [subs, subscribeAuth] = useSubscribers();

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
        capabilities: json.brokerCapabilities ?? null,
        loaded: true,
      });
    },
    AUTH_POLL_MS,
    { enabled: subs > 0, deps: [subs] },
  );

  return (
    <AuthContext.Provider value={{ ...state, subscribeAuth }}>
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
