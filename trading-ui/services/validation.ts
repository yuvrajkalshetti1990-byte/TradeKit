/** Validation domain API surface (UI_ARCHITECTURE §2/§4). Called only by ValidationProvider. */
import { getJson } from "./http";

export interface BrokerReadinessResponse {
  data?: Record<string, unknown>;
  detail?: string;
  [k: string]: unknown;
}

export interface LiveReadinessResponse {
  data?: Record<string, unknown>;
  [k: string]: unknown;
}

export interface DiagnosticsResponse {
  data?: { components?: unknown[]; generatedAt?: string; index?: string };
  [k: string]: unknown;
}

export function getBrokerReadiness(index: string) {
  return getJson<BrokerReadinessResponse>(
    `/api/v1/broker/readiness?index=${encodeURIComponent(index)}`,
  );
}

/** Read-only; defaults to NO-GO. Never mutates anything. */
export function getLiveReadiness() {
  return getJson<LiveReadinessResponse>("/api/v1/live/readiness");
}

export function getSystemDiagnostics(index: string) {
  return getJson<DiagnosticsResponse>(
    `/api/v1/system/diagnostics?index=${encodeURIComponent(index)}`,
  );
}

export interface ValidationSummaryResponse {
  status?: string;
  data?: Record<string, unknown>;
  message?: string;
  [k: string]: unknown;
}

/** 10s timeout preserved from the pre-Phase-3 AbortController in ValidationDashboard. */
export function getValidationSummary(index: string) {
  return getJson<ValidationSummaryResponse>(
    `/api/v1/strategy/validation-summary?index=${encodeURIComponent(index)}`,
    { timeoutMs: 10000 },
  );
}
