'use client'

import React, { createContext, useContext, useState } from "react";
import { usePolling } from "@/hooks/usePolling";
import { useResource, useSubscribers, type Subscribe } from "./subscriptions";
import { useSelectedIndex } from "./MarketProvider";
import { RequestTimeout } from "@/services/http";
import {
  getBrokerReadiness,
  getLiveReadiness,
  getSystemDiagnostics,
  getValidationSummary,
} from "@/services/validation";

/**
 * ValidationProvider — sole polling owner of the Validation domain
 * (UI_ARCHITECTURE §3). Read-only observability; never affects trading behavior.
 *
 * Lazy by construction: every resource is subscriber-gated, and the only
 * consumers live on the Validation surface — so nothing here polls until that
 * surface is open. Do not add always-mounted consumers.
 */
interface ValidationState {
  brokerReadiness: Record<string, unknown> | null;
  brokerReadinessError: string | null;
  liveReadiness: Record<string, unknown> | null;
  diagnostics: { components: unknown[]; generatedAt: string; index: string } | null;
  diagnosticsError: string | null;
  /** Raw /validation-summary payload — the consumer runs its own contract audit. */
  validationSummary: Record<string, unknown> | null;
  validationError: string | null;
  validationLoading: boolean;
  lastFetch: Date | null;
}

interface ValidationContextValue extends ValidationState {
  subscribeReadiness: Subscribe;
  subscribeDiagnostics: Subscribe;
  subscribeValidationSummary: Subscribe;
  /** Manual out-of-band refresh (the "Try Again" button) — not a poll. */
  refreshValidationSummary: () => Promise<void>;
}

const ValidationContext = createContext<ValidationContextValue | null>(null);

const READINESS_POLL_MS = 5000;
const DIAGNOSTICS_POLL_MS = 5000;
const VALIDATION_SUMMARY_POLL_MS = 30000;

export function ValidationProvider({ children }: { children: React.ReactNode }) {
  const { selectedIndex } = useSelectedIndex();

  const [brokerReadiness, setBrokerReadiness] = useState<Record<string, unknown> | null>(null);
  const [brokerReadinessError, setBrokerReadinessError] = useState<string | null>(null);
  const [liveReadiness, setLiveReadiness] = useState<Record<string, unknown> | null>(null);
  const [diagnostics, setDiagnostics] =
    useState<{ components: unknown[]; generatedAt: string; index: string } | null>(null);
  const [diagnosticsError, setDiagnosticsError] = useState<string | null>(null);
  const [lastFetch, setLastFetch] = useState<Date | null>(null);

  const [validationSummary, setValidationSummary] = useState<Record<string, unknown> | null>(null);
  const [validationError, setValidationError] = useState<string | null>(null);
  const [validationLoading, setValidationLoading] = useState(true);

  const [readinessSubs, subscribeReadiness] = useSubscribers();
  const [diagSubs, subscribeDiagnostics] = useSubscribers();
  const [summarySubs, subscribeValidationSummary] = useSubscribers();

  usePolling(
    async (isCancelled) => {
      const broker = await getBrokerReadiness(selectedIndex);
      if (isCancelled()) return;
      if (broker?.data) {
        setBrokerReadiness(broker.data);
        setBrokerReadinessError(null);
      } else {
        setBrokerReadinessError(broker?.detail ?? "fetch failed");
      }

      const live = await getLiveReadiness();
      if (isCancelled()) return;
      if (live?.data) setLiveReadiness(live.data);

      if (!isCancelled()) setLastFetch(new Date());
    },
    READINESS_POLL_MS,
    { enabled: readinessSubs > 0, deps: [readinessSubs, selectedIndex] },
  );

  usePolling(
    async (isCancelled) => {
      const json = await getSystemDiagnostics(selectedIndex);
      if (isCancelled()) return;
      if (!json) {
        setDiagnosticsError("unreachable");
        return;
      }
      const data = json.data ?? {};
      setDiagnostics({
        components: Array.isArray(data.components) ? data.components : [],
        generatedAt: data.generatedAt ?? "",
        index: data.index ?? "",
      });
      setDiagnosticsError("");
    },
    DIAGNOSTICS_POLL_MS,
    { enabled: diagSubs > 0, deps: [diagSubs, selectedIndex] },
  );

  const loadValidationSummary = async (isCancelled: () => boolean = () => false) => {
      try {
        const json = await getValidationSummary(selectedIndex);
        if (isCancelled()) return;
        if (!json) {
          setValidationError("Connection failed");
        } else if (json.status === "success" && json.data) {
          // The contract audit lives in the consumer (ValidationDashboard) — the
          // provider transports the payload, it does not judge it.
          setValidationSummary(json.data);
          setValidationError(null);
        } else {
          setValidationError((json.message as string) || "Failed to load telemetry");
        }
      } catch (e) {
        if (!isCancelled()) {
          setValidationError(e instanceof RequestTimeout ? "Request timed out" : "Connection failed");
        }
      } finally {
        if (!isCancelled()) setValidationLoading(false);
      }
  };

  usePolling(
    (isCancelled) => loadValidationSummary(isCancelled),
    VALIDATION_SUMMARY_POLL_MS,
    { enabled: summarySubs > 0, deps: [summarySubs, selectedIndex] },
  );

  const refreshValidationSummary = async () => {
    setValidationLoading(true);
    await loadValidationSummary();
  };

  return (
    <ValidationContext.Provider
      value={{
        brokerReadiness,
        brokerReadinessError,
        liveReadiness,
        diagnostics,
        diagnosticsError,
        validationSummary,
        validationError,
        validationLoading,
        lastFetch,
        subscribeReadiness,
        subscribeDiagnostics,
        subscribeValidationSummary,
        refreshValidationSummary,
      }}
    >
      {children}
    </ValidationContext.Provider>
  );
}

function useValidationContext(): ValidationContextValue {
  const ctx = useContext(ValidationContext);
  if (!ctx) throw new Error("Validation hooks must be used inside ValidationProvider");
  return ctx;
}

export function useReadiness() {
  const ctx = useValidationContext();
  useResource(ctx.subscribeReadiness);
  return {
    brokerReadiness: ctx.brokerReadiness,
    brokerReadinessError: ctx.brokerReadinessError,
    liveReadiness: ctx.liveReadiness,
    lastFetch: ctx.lastFetch,
  };
}

export function useDiagnostics() {
  const ctx = useValidationContext();
  useResource(ctx.subscribeDiagnostics);
  return { diagnostics: ctx.diagnostics, diagnosticsError: ctx.diagnosticsError };
}

export function useValidationSummary() {
  const ctx = useValidationContext();
  useResource(ctx.subscribeValidationSummary);
  return {
    summary: ctx.validationSummary,
    error: ctx.validationError,
    loading: ctx.validationLoading,
    refresh: ctx.refreshValidationSummary,
  };
}
