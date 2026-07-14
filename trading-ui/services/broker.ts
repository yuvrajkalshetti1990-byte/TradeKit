/**
 * Broker + Auth domain API surface (UI_ARCHITECTURE §2/§4).
 * Called only by AuthProvider / StrategyProvider.
 *
 * `connected` / `broker` come only from /auth/status — never from a
 * broker-specific endpoint (backend rule, carried into the frontend).
 */
import { getJson } from "./http";

export interface AuthStatusResponse {
  connected?: boolean;
  broker?: string | null;
  brokerCapabilities?: unknown;
  [k: string]: unknown;
}

export interface ExecutionModeResponse {
  status?: string;
  data?: { selectedMode?: string; [k: string]: unknown };
  [k: string]: unknown;
}

export function getAuthStatus() {
  return getJson<AuthStatusResponse>("/auth/status");
}

/**
 * Backend-authoritative execution mode. Each deployment persists its own
 * selectedMode — never read this from localStorage, or one environment's UI
 * preference bleeds into the other.
 */
export function getExecutionMode() {
  return getJson<ExecutionModeResponse>("/api/v1/live/execution-mode");
}
