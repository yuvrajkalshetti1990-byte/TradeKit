/**
 * Broker + Auth domain API surface (UI_ARCHITECTURE §2/§4).
 * Called only by AuthProvider / StrategyProvider.
 *
 * `connected` / `broker` come only from /auth/status — never from a
 * broker-specific endpoint (backend rule, carried into the frontend).
 */
import { del, getJson, getRaw, postJson, putJson } from "./http";

export interface AuthStatusResponse {
  connected?: boolean;
  broker?: string | null;
  brokerCapabilities?: unknown;
  /** Per-broker connectivity. Already returned by /auth/status (auth_routes.py)
   *  — previously discarded by the provider, so the UI could say "a broker is
   *  disconnected" but never WHICH one. Additive: `connected` is unchanged and
   *  remains the single source for the aggregate.
   *
   *  NOT symmetric — do not render these with one shared label:
   *    fyersConnected  = access token present.
   *    zerodhaConnected = liveReady from the Broker Capability Authority, i.e.
   *      login AND the protected trading endpoints. LIVE-17: Zerodha's profile
   *      endpoint can return 200 while orders/trades/positions return 403. */
  fyersConnected?: boolean;
  zerodhaConnected?: boolean;
  /** Diagnostic: Zerodha login/profile session exists. NEVER sufficient for LIVE —
   *  it must not gate `connected`. Retained by the backend precisely so the UI can
   *  distinguish "logged in but trading not authorized" from "not logged in",
   *  which are different problems with different fixes. */
  zerodhaLoginSessionValid?: boolean;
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

/* ── Raw operations (Phase 4) — see services/strategy.ts note ── */

export const getAuthStatusRaw = () => getRaw("/auth/status");
export const saveAuthCredentials = (body: unknown) => postJson("/auth/credentials", body);
export const getFyersTokenStatusRaw = () => getRaw("/auth/fyers/token-status");
export const getFyersAuthUrlRaw = () => getRaw("/auth/fyers/auth-url");
export const setFyersToken = (body: unknown) => postJson("/auth/fyers/set-token", body);

export const getBrokerAccountsRaw = () => getRaw("/api/v1/broker/accounts");
/** Create (POST /accounts) or update (PUT /accounts/{id}) a broker account. */
export const saveBrokerAccount = (body: unknown, id?: string) =>
  id ? putJson(`/api/v1/broker/accounts/${id}`, body) : postJson("/api/v1/broker/accounts", body);
export const deleteBrokerAccount = (id: string) => del(`/api/v1/broker/accounts/${id}`);
export const validateBrokerAccount = (id: string) => postJson(`/api/v1/broker/accounts/${id}/validate`);
export const getZerodhaLoginUrlRaw = (id: string) => getRaw(`/api/v1/broker/accounts/${id}/zerodha/login-url`);
export const zerodhaExchangeToken = (id: string, body: unknown) =>
  postJson(`/api/v1/broker/accounts/${id}/zerodha/exchange-token`, body);

export const getBrokerRoutingRaw = () => getRaw("/api/v1/broker/routing");
export const saveBrokerRouting = (body: unknown) => putJson("/api/v1/broker/routing", body);
export const getRoutingReadinessRaw = () => getRaw("/api/v1/broker/routing/readiness");

export const getExecutionModeRaw = () => getRaw("/api/v1/live/execution-mode");
export const setExecutionMode = (body: unknown) => postJson("/api/v1/live/execution-mode", body);
export const setEmergencyStop = (body: unknown) => postJson("/api/v1/live/emergency-stop", body);
export const setExecutionArm = (body: unknown) => postJson("/api/v1/live/execution-arm", body);
export const getExecutionArmRaw = () => getRaw("/api/v1/live/execution-arm");
export const getLiveReadinessRaw = () => getRaw("/api/v1/live/readiness");
export const getLiveCapabilityRaw = () => getRaw("/api/v1/live/capability");
export const getSystemInfoRaw = () => getRaw("/api/v1/system/info");

export const getRiskConfigRaw = () => getRaw("/api/v1/live/risk-config");
export const saveRiskConfig = (body: unknown) => putJson("/api/v1/live/risk-config", body);
