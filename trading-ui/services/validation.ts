/** Validation domain API surface (UI_ARCHITECTURE §2/§4). Reads are called only by
 * ValidationProvider; the reconciliation actions below are operator mutations
 * raised by SystemHealthPanel (component produces intent, service performs it). */
import { getJson, postJson } from "./http";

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

/**
 * Operator "Reconcile & Recover" — the ONLY on-demand recovery action. Calls the
 * backend convergence endpoint; the frontend NEVER computes reconciliation. The
 * block can only lift because broker truth converged server-side.
 * Returns the raw Response — the caller owns verdict parsing (unchanged from the
 * pre-service call site in SystemHealthPanel).
 */
export function resolveReconciliation(index: string): Promise<Response> {
  return postJson(
    `/api/v1/live/reconciliation/resolve?recover=true&index=${encodeURIComponent(index)}`,
  );
}

/** Stage 3B — operator-gated adoption of one unknown manual broker order. */
export function adoptReconciliationOrder(
  brokerOrderId: string,
  index: string,
): Promise<Response> {
  return postJson(
    `/api/v1/live/reconciliation/adopt-order?brokerOrderId=${encodeURIComponent(brokerOrderId)}` +
      `&index=${encodeURIComponent(index)}`,
  );
}

/**
 * Operator confirmation of ONE manual broker round-trip surfaced as a
 * `manualProposals` entry by Reconcile & Recover — a complete position the operator
 * opened and closed themselves at the broker, outside TradeKit.
 *
 * Records it in the MANUAL book only (never the strategy book). The server re-verifies
 * every order id against fresh broker truth and refuses anything that does not net
 * exactly flat, so this call cannot record a naked leg away.
 */
export function adoptManualRoundTrip(
  brokerSymbol: string,
  brokerOrderIds: string[],
  label: string | null,
  index: string,
): Promise<Response> {
  return postJson(
    `/api/v1/live/reconciliation/adopt-manual-trade?index=${encodeURIComponent(index)}`,
    { brokerSymbol, brokerOrderIds, label },
  );
}
